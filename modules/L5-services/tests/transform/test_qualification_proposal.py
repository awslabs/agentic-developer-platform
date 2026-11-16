"""Offline evidence objects and real patch application; never live qualification."""

import base64
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from hashlib import sha256
import importlib.util
import io
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import zipfile

import httpx
import pytest

from l5_services.adapters.transform.ndjson import TransformConversation
from l5_services.adapters.transform.provenance import compare_source_trees
from l5_services.adapters.transform.qualification_candidate import ACTION, digest
from l5_services.adapters.transform.qualification_exercise import CANARY, exercise_receipt
from l5_services.adapters.transform.qualification_proposal import CandidateProposalReader
from test_qualification_candidate import case as candidate_case


@pytest.fixture
def example(tmp_path):
    intent, manifest, selected = candidate_case()
    now = datetime(2026, 11, 14, 12, tzinfo=UTC)
    def time(seconds):
        return (now + timedelta(seconds=seconds)).isoformat()
    target_scope = selected["scope"]
    scope = {**target_scope, "owner_id": "owner-a", "visibility": "product_team", "relationship_revision": "1"}
    selected["scope"] = manifest["scope"] = scope
    selected.update(action=ACTION, admitted_at=time(-200), deadline_at=time(40),
                    configuration_revision=2, configuration_hash="f" * 64,
                    capture_limits={"max_bytes": 1024 * 1024, "max_files": 10}, exclusions=[],
                    provider_identity={"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/provider",
                                       "region": "us-east-1"})
    policy = selected["transform_test_policy"] = {
        "test_policy_ref": selected["transform_settings"]["test_policy_ref"], "image_digest": "sha256:" + "c" * 64,
        "bundle_sha256": "b" * 64, "lock_sha256": "c" * 64, "oracle_version": "pytest-v1",
        "commands": [{"argv": ["pytest", "-q"], "cwd": ".", "environment": {},
                      "timeout_seconds": 30, "minimum_test_count": 1}]}
    files, candidate = {"src/app.py": b"value = 1\n"}, {"src/app.py": b"value = 2\n"}
    modes = {"src/app.py": "100644"}
    objects, checkpoints = {}, {}

    def artifact(raw, key):
        reference = {"artifact_id": key, "version": "version-1", "sha256": sha256(raw).hexdigest(), "bytes": len(raw)}
        objects[key] = raw
        return reference

    inventory = json.dumps({"source_ref": selected["selection"]["source_ref"], "exclusions": [], "files": [
        {"path": "src/app.py", "sha256": sha256(files["src/app.py"]).hexdigest(), "bytes": len(files["src/app.py"])}]}).encode()
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as zipped:
        info = zipfile.ZipInfo("src/app.py")
        info.external_attr = 0o100644 << 16
        zipped.writestr(info, files["src/app.py"])
    snapshot = {"snapshot_id": "snapshot-a", "source_ref": selected["selection"]["source_ref"], "exclusions": [],
                "file_count": 1, "file_manifest": artifact(inventory, "inventory"), "content": artifact(archive.getvalue(), "archive")}
    manifest.update(archive=snapshot["content"], exclusions=[], files=[
        {**json.loads(inventory)["files"][0], "source_ref": selected["selection"]["source_ref"], "mode": "100644"}])
    intent.update(executor_name="tf-" + digest(["operation-a", selected])[:40], input_hash=digest(manifest),
                  attempt_token=digest(["operation-a", "original-native-candidate"]))
    conversation = TransformConversation(intent, workspace=tmp_path, agent_minutes=1)

    def feed(**frame):
        conversation.feed((json.dumps(frame) + "\n").encode())

    feed(type="session_started", conversationId="native-a")
    feed(type="agent_minutes_update", used=0.2)
    feed(type="checkpoint", checkpointId="native-a#checkpoint-a")
    continuation = {"native_id": "native-a", "checkpoint_id": "native-a#checkpoint-a", "metadata_sha256": "d" * 64,
                    "minutes_used": 0.3, "agent_minutes_limit": 1}
    conversation.begin_continuation(continuation)
    feed(type="resume_status", conversationId="native-a", checkpointId="native-a#checkpoint-a")
    feed(type="agent_minutes_update", used=0.4)
    for name, path in (("shell", None), ("file_read", CANARY), ("file_write", CANARY),
                       ("file_read", "src/app.py"), ("file_write", "src/app.py")):
        feed(type="tool_permission_required", toolCallId=name + str(path), name=name,
             parameters={"path": path} if path else {"command": "true"})
    feed(type="complete", status="completed")
    patch = b"diff --git a/src/app.py b/src/app.py\n--- a/src/app.py\n+++ b/src/app.py\n@@ -1 +1 @@\n-value = 1\n+value = 2\n"
    native = {key: intent[key] for key in ("executor_name", "tenant_id", "product_id", "project_id", "run_id",
              "attempt_token", "input_hash", "executor_binding_ref", "image_digest", "binary_sha256", "definition_revision")}
    native.update(executor_uid="provider-pod", readback=conversation.readback(), patch=base64.b64encode(patch).decode(),
                  candidate_files={key: base64.b64encode(value).decode() for key, value in candidate.items()},
                  candidate_modes=modes, capability_trace=conversation.capability_trace(),
                  qualification_exercise=exercise_receipt(conversation, continuation))
    owner = sha256((":".join(scope[key] for key in ("tenant_id", "product_id", "project_id"))
                    + ":operation-a:" + intent["attempt_token"]).encode()).hexdigest()[:40]
    checkpoints[intent["executor_name"]] = {
        "observation": native, "termination": {"exitCode": 0, "startedAt": time(-150), "finishedAt": time(-50)},
        "cleanup": {"uid": "provider-pod", "name": intent["executor_name"], "labels": {"adp.dev/transform-work": owner}},
        "original_patch": artifact(patch, "patch")}
    trees = compare_source_trees(files, candidate, base_modes=modes, candidate_modes=modes)
    checks = {"source_trees": trees}
    check_owner = sha256(json.dumps([scope, "operation-a"], sort_keys=True).encode()).hexdigest()[:40]
    for stage, source, start, end, tree in (("before", files, -180, -160, trees["base_tree"]),
                                            ("after", candidate, -45, -10, trees["candidate_tree"])):
        command = policy["commands"][0]
        receipt = {"stage": stage, "argv": command["argv"], "cwd": ".", "environment": {}, "source_tree": tree,
                   **{key: policy[key] for key in ("image_digest", "bundle_sha256", "lock_sha256", "oracle_version")},
                   "started_at": time(start), "ended_at": time(end), "timed_out": False,
                   "exit_code": 0, "test_count": 2, "executor_uid": "check-" + stage,
                   "stdout": artifact(b"2 passed\n", stage + "-stdout"), "stderr": artifact(b"", stage + "-stderr")}
        checks["tests_" + stage] = [{"stage": stage, "status": "passed", "receipt": receipt}]
        payload = {"stage": stage, "source_tree": tree, "command": command, "file_modes": modes,
                   "files": {key: base64.b64encode(value).decode() for key, value in source.items()},
                   **{key: policy[key] for key in ("image_digest", "bundle_sha256", "oracle_version", "lock_sha256")}}
        identity = sha256((check_owner + json.dumps(payload, sort_keys=True, separators=(",", ":"))).encode()).hexdigest()
        name = "tf-check-" + identity[:40]
        checkpoints[name] = {"input_sha256": identity, "receipt": receipt,
                             "cleanup": {"uid": receipt["executor_uid"], "name": name,
                                         "labels": {"adp.dev/transform-check": check_owner}}}
    report = {"schema": "transform-native-candidate-observation/v1", "qualified": False, "normal_run_admitted": False,
              "scope": scope, "operation_id": "operation-a", "selection": selected, "manifest": manifest,
              "source_snapshot": snapshot, "source_files": {key: base64.b64encode(value).decode() for key, value in files.items()},
              "native_observation": native, "scope_verdict": {**trees, "scope_status": "passed"},
              "dependency_comparison": {"status": "not_applicable"}, "checks": checks,
              "baseline": {"tests_before": checks["tests_before"]}, "observed_at": time(-5)}
    operation = {"operation_id": "operation-a", "action": ACTION, "state": "succeeded", "qualified": False,
                 "installed_candidate_sha256": digest({"expires_at": time(3600)}),
                 "installed_candidate_ref_sha256": "c" * 64,
                 "normal_run_admitted": False, "selection": selected,
                 "readback_ref": {"terminal_observed": True, "qualified": False, "native_id": "native-a",
                                  "executor_uid": "provider-pod", "executor_name": intent["executor_name"]}}

    def refresh():
        operation["readback_ref"]["artifact"] = artifact(json.dumps(report).encode(), "report")

    refresh()

    class Evidence:
        receipts = []

        async def installed(self, **kwargs):
            return {"candidate": {"expires_at": time(3600)}, "candidate_reference_sha256": "c" * 64}

        async def artifact(self, reference, authority):
            raw = objects[reference["artifact_id"]]
            assert sha256(raw).hexdigest() == reference["sha256"] and len(raw) == reference["bytes"]
            return raw

        source_artifact = artifact

        async def checkpoint(self, name, authority):
            return deepcopy(checkpoints[name])

    configuration = {"scope": deepcopy(scope), "revision": 2, "hash": "f" * 64}
    return SimpleNamespace(scope=target_scope, authority_scope=scope, configuration=configuration,
                           operation=operation, report=report, native=native, checkpoints=checkpoints,
                           refresh=refresh, objects=objects, evidence=Evidence(), now=now)


async def read(example, respond=None, configuration_respond=None):
    calls = []
    configuration_calls = []

    def request(value):
        assert value.method == "GET"
        if value.url.path.endswith("/configuration"):
            configuration_calls.append(value)
            return (configuration_respond(len(configuration_calls)) if configuration_respond
                    else httpx.Response(200, json=example.configuration))
        assert value.url.path.endswith("/operator-qualification/operation-a")
        calls.append(value)
        return respond(len(calls)) if respond else httpx.Response(200, json=example.operation)

    async with httpx.AsyncClient(base_url="https://gateway.invalid", transport=httpx.MockTransport(request)) as client:
        result = await CandidateProposalReader(client, example.evidence, example.scope, "operation-a", clock=lambda: example.now).read()
    assert len(calls) >= 2
    assert len(configuration_calls) >= 2
    return result


async def test_original_candidate_produces_only_an_inert_proposal(example):
    value = await read(example)
    assert value["qualified"] is False and value["normal_run_admitted"] is False
    assert value["publication_required"] is True and value["review_required"] is True
    assert value["live_acceptance"] == "not_evaluated"
    assert value["catalog_record_proposal"]["transform_qualification"]["resume"]["status"] == "supported"
    assert value["evidence"]["capabilities"]["minutes_used"] == 0.4
    assert len(value["evidence"]["checks"]) == 2
    assert value["scope"] == value["catalog_record_proposal"]["scope"] == example.scope
    assert value["evidence"]["configuration"] == example.configuration
    assert digest(value["evidence"]) == value["evidence_sha256"]


@pytest.mark.parametrize("field", ["tenant_id", "product_id", "project_id", "owner_id", "visibility", "relationship_revision", "unexpected"])
async def test_full_original_authority_must_equal_current_configuration(example, field):
    example.configuration["scope"][field] = "different"
    with pytest.raises(ValueError, match="original candidate configuration differs"):
        await read(example)


@pytest.mark.parametrize("field", ["owner_id", "visibility", "relationship_revision"])
async def test_incomplete_authority_is_not_accepted_as_an_identity_only_scope(example, field):
    del example.configuration["scope"][field]
    del example.operation["selection"]["scope"][field]
    with pytest.raises(ValueError, match="original candidate configuration differs"):
        await read(example)


@pytest.mark.parametrize("field,value", [("revision", 3), ("hash", "e" * 64)])
async def test_original_configuration_revision_and_hash_remain_required(example, field, value):
    example.configuration[field] = value
    with pytest.raises(ValueError, match="original candidate configuration differs"):
        await read(example)


@pytest.mark.parametrize("field", ["owner_id", "visibility", "relationship_revision"])
async def test_live_authority_change_during_review_cannot_publish_a_proposal(example, field):
    changed = deepcopy(example.configuration)
    changed["scope"][field] = "different"

    def respond(count):
        return httpx.Response(200, json=example.configuration if count == 1 else changed)

    with pytest.raises(ValueError, match="original candidate configuration differs"):
        await read(example, configuration_respond=respond)


async def test_configuration_read_access_must_survive_the_review(example):
    def respond(count):
        return httpx.Response(200, json=example.configuration) if count == 1 else httpx.Response(403)

    with pytest.raises(httpx.HTTPStatusError):
        await read(example, configuration_respond=respond)


async def test_generated_candidate_job_runs_and_retains_exercise_through_real_pod_reader(example, tmp_path, monkeypatch, capsys):
    """Only the vendor subprocess/API transport are synthetic; production glue is real."""
    from l5_services.adapters.transform import provider_runner
    from l5_services.adapters.transform.authority import TransformWorkAuthority
    from l5_services.adapters.transform.pod_control import TransformPodControl
    from l5_services.adapters.transform.pod_isolation import pod_manifest
    from l5_services.adapters.transform.qualification_candidate import candidate_job
    from test_qualification_exercise import CHILD

    selected, manifest = example.operation["selection"], example.report["manifest"]
    settings = selected["transform_settings"]
    intent = {key: example.native[key] for key in ("executor_name", "tenant_id", "product_id", "project_id", "run_id",
              "attempt_token", "input_hash", "executor_binding_ref", "image_digest", "binary_sha256", "definition_revision")}
    intent.update(goal=settings["goal_defaults"], **{key: settings[key] for key in (
        "definition_ref", "read_paths", "write_paths", "excluded_paths")})
    intent["provider_job"] = candidate_job(intent, manifest, selected, now=example.now)
    home, workspace = tmp_path / "home", tmp_path / "source"
    workspace.mkdir()
    (workspace / "src").mkdir()
    (workspace / "src/app.py").write_bytes(b"value = 1\n")
    metadata = home / ".aws/atx/custom/native-a/metadata.json"
    metadata.parent.mkdir(parents=True)
    metadata.write_text(json.dumps({"conversationId": "native-a", "latestCheckpointId": "native-a#checkpoint-a",
        "initialCommitId": "a" * 40, "codeRepositoryPath": str(workspace), "workingDirectory": str(workspace),
        "region": "us-east-1", "expectedResponse": "chatMessage", "expectedToolUseIds": [],
        "interactiveMode": True, "trustAllTools": False, "accumulatedAgentMinutes": 0.3, "agentMinutesLimit": 1}))
    executable = home / "synthetic-provider.py"
    executable.write_text(CHILD.replace("original-native", "native-a"))
    conversation = TransformConversation(intent, workspace=workspace, agent_minutes=1)
    monkeypatch.setattr(provider_runner, "restrict_provider", lambda *a: None)
    exercise = provider_runner.run_session(intent, conversation, interpreter=sys.executable, executable=str(executable),
        workspace=workspace, home=home, environment={"HOME": str(home), "FAULT": "", "AWS_REGION": "us-east-1"},
        allowed_writes=settings["write_paths"], baseline_commit="a" * 40)
    provider_runner.emit(intent, conversation.readback(), qualification_exercise=exercise,
                         capability_trace=conversation.capability_trace(), **{key: example.native[key]
                         for key in ("patch", "candidate_files", "candidate_modes")})
    logs = capsys.readouterr().out.encode()
    saved = example.checkpoints.pop(intent["executor_name"])
    labels = saved["cleanup"]["labels"]
    name = intent["executor_name"]
    node = {"metadata": {"name": "node-a", "uid": selected["pins"]["node_uid"],
                         "labels": {"adp.dev/transform-isolation": "v1"}}}
    pod = pod_manifest(name=name, namespace="provider", labels=labels, node_name="node-a",
        image=selected["pins"]["provider_image"], container="provider",
        command=["python", "-m", "l5_services.adapters.transform.provider_runner"],
        sources=[{"configMap": {"name": name + "-part-0000"}}], deadline=240)
    pod["metadata"]["uid"] = "provider-pod"
    pod["metadata"]["resourceVersion"] = "1"
    pod["status"] = {"containerStatuses": [{"name": "provider", "imageID": selected["pins"]["provider_image"],
                                            "state": {"terminated": saved["termination"]}}]}
    resources = {"pods/" + name: pod}
    for kind, resource in (("secrets", name), ("configmaps", name + "-part-0000")):
        resources[kind + "/" + resource] = {"metadata": {"uid": kind + "-uid", "labels": labels}}

    class API:
        def request(self, method, path, **kwargs):
            if path.startswith("/api/v1/nodes/"):
                assert method == "GET"
                return node
            if path.endswith("/log"):
                assert method == "GET"
                return logs
            key = path.removeprefix("/api/v1/namespaces/provider/")
            if method == "DELETE":
                resources.pop(key, None)
                return {"status": "Success"}
            if method == "PATCH":
                resources[key]["metadata"]["finalizers"] = []
            return resources.get(key)

    class Artifacts:
        async def read_checkpoint(self, *, name, **kwargs):
            return example.checkpoints.get(name)

        async def save_checkpoint(self, *, name, value, **kwargs):
            example.checkpoints[name] = deepcopy(value)

        async def put(self, *, contents, tenant_id, project_id, media_type, **kwargs):
            assert contents == example.objects["patch"]
            return {**saved["original_patch"], "tenant_id": tenant_id, "project_id": project_id, "media_type": media_type}

    authority = TransformWorkAuthority(scope=example.authority_scope, source_request={"operation_id": "operation-a",
        "attempt_id": "original-work", "lease_owner": "owner", "lease_fence": 1, "delegation_id": "grant"},
        capture_limits={}, credentials=None, identity=None, expires_at=example.now + timedelta(minutes=5),
        clock=lambda: example.now, provider_deadline_seconds=240)
    control = TransformPodControl(API(), namespace="provider", node_name="node-a", node_uid=selected["pins"]["node_uid"],
                                  artifacts=Artifacts(), provider_image=selected["pins"]["provider_image"])
    observed = await control.completed_observation(intent=intent, authority=authority)
    assert observed["qualification_exercise"] == exercise and observed["executor_uid"] == "provider-pod"
    assert observed["capability_trace"] == conversation.capability_trace()
    assert not resources  # Real UID-fenced cleanup against only the offline API fixture.
    example.report["native_observation"] = observed
    example.refresh()
    proposal = await read(example)
    assert proposal["evidence"]["capabilities"]["resume_observed"] is True
    assert proposal["evidence"]["provider_checkpoint_sha256"] == digest(example.checkpoints[name])


@pytest.mark.parametrize("fault", ["unknown", "normal_run", "foreign_report", "changed_source", "source_claim",
    "native_identity", "native_terminal", "foreign_uid", "patch", "check_log", "check_uid", "check_failed",
    "check_order", "missing_resume", "missing_controls", "false_exercise", "runtime_claim", "scope_claim",
    "candidate_binding", "candidate_ref"])
async def test_missing_foreign_or_claim_only_evidence_cannot_propose(example, fault):
    report, native = example.report, example.native
    if fault == "unknown":
        example.operation["state"] = "outcome_unknown"
    elif fault == "candidate_binding":
        example.operation["installed_candidate_sha256"] = "a" * 64
    elif fault == "candidate_ref":
        example.operation["installed_candidate_ref_sha256"] = "a" * 64
    elif fault == "normal_run":
        report["normal_run_admitted"] = True
    elif fault == "foreign_report":
        report["operation_id"] = "other"
    elif fault == "changed_source":
        report["manifest"]["sources"] = []
    elif fault == "source_claim":
        report["source_files"]["src/app.py"] = base64.b64encode(b"false").decode()
    elif fault == "native_identity":
        native["readback"]["native_id"] = "other"
    elif fault == "native_terminal":
        native["readback"]["state"] = "unknown"
    elif fault == "foreign_uid":
        native["executor_uid"] = "other"
    elif fault == "patch":
        native["patch"] = base64.b64encode(b"invented").decode()
    elif fault == "check_log":
        example.objects["after-stdout"] = b"tampered"
    elif fault == "check_uid":
        report["checks"]["tests_after"][0]["receipt"]["executor_uid"] = "foreign"
    elif fault == "check_failed":
        report["checks"]["tests_after"][0]["receipt"]["exit_code"] = 1
    elif fault == "check_order":
        report["checks"]["tests_before"][0]["receipt"]["ended_at"] = example.now.isoformat()
    elif fault == "missing_resume":
        native["capability_trace"]["continuations"] = []
    elif fault == "missing_controls":
        native["capability_trace"]["frames"] = [frame for frame in native["capability_trace"]["frames"]
                                                  if frame.get("control") != "denied_shell"]
    elif fault == "false_exercise":
        native["qualification_exercise"]["qualified"] = True
    elif fault == "runtime_claim":
        report["dependency_comparison"] = {"status": "passed", "target": "invented"}
    elif fault == "scope_claim":
        report["scope_verdict"]["changed_files"] = []
    example.refresh()
    with pytest.raises((ValueError, AssertionError)):
        await read(example)


@pytest.mark.parametrize("revoked", [False, True])
async def test_current_product_authority_must_survive_the_entire_review(example, revoked):
    def respond(count):
        if count == 1:
            return httpx.Response(200, json=example.operation)
        return httpx.Response(403) if revoked else httpx.Response(200, json={**example.operation, "revision": 8})

    with pytest.raises((ValueError, httpx.HTTPStatusError)):
        await read(example, respond)


async def test_current_installed_pins_are_reread_before_any_proposal(example):
    calls = []

    async def installed(**kwargs):
        calls.append(1)
        return {"candidate": {"expires_at": (example.now + timedelta(hours=1)).isoformat()},
                "candidate_reference_sha256": "c" * 64, "worker_revision": len(calls)}

    example.evidence.installed = installed
    with pytest.raises(ValueError, match="installed target changed"):
        await read(example)
    assert len(calls) == 2


def script():
    path = Path(__file__).resolve().parents[2] / "scripts/propose-transform-candidate.py"
    spec = importlib.util.spec_from_file_location("propose_transform_candidate", path)
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(path.parent))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.pop(0)
    return module


@pytest.mark.parametrize("different", [None, "tenant_id", "product_id", "project_id", "extra_field"])
async def test_installed_candidate_keeps_exact_target_separate_from_product_authority(example, monkeypatch, different):
    module = script()
    selected = deepcopy(example.operation["selection"])
    pins = selected["pins"]
    isolation = {"node_name": pins["node_name"], "node_uid": pins["node_uid"],
                 "probes": [{"kind": "provider"}, {"kind": "check"}]}
    pins["isolation_sha256"] = digest(isolation)
    candidate = {"schema": "transform-operator-candidate/v1", "native_qualified": False,
                 "scope": deepcopy(example.scope), "pins": pins, "isolation": isolation,
                 "expires_at": (example.now + timedelta(hours=1)).isoformat(),
                 "transform_test_policy": selected["transform_test_policy"]}
    if different:
        candidate["scope"][different] = "foreign"
    expected = {"account_id": "123456789012", "region": "us-east-1", "worker_name": "worker-a",
                "worker_arn": "arn:aws:lambda:us-east-1:123456789012:function:worker-a",
                "worker_code_sha256": "worker-code", "worker_revision": "worker-revision",
                "worker_role_arn": "arn:aws:iam::123456789012:role/worker-a",
                "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/example"}
    environment = {"L5_WORKER_FACTORY": "l5_services.runtime_transform:factory", "L5_SERVICE_ID": "transform",
                   "L5_TRANSFORM_ARTIFACT_BUCKET": "private", "L5_TRANSFORM_CLUSTER_NAME": "example",
                   "L5_TRANSFORM_CLUSTER_ENDPOINT": "https://example.test", "L5_TRANSFORM_CLUSTER_CA": "certificate",
                   "L5_TRANSFORM_CHECK_NAMESPACE": "checks", "L5_TRANSFORM_PROVIDER_NAMESPACE": "provider",
                   **{"L5_TRANSFORM_" + field.upper(): pins[field]
                      for field in ("provider_image", "check_image", "node_name", "node_uid")}}
    current = {"FunctionArn": expected["worker_arn"], "CodeSha256": expected["worker_code_sha256"],
               "RevisionId": expected["worker_revision"], "Role": expected["worker_role_arn"],
               "State": "Active", "LastUpdateStatus": "Successful", "Runtime": "python3.12",
               "Handler": "l5_services.workers.execution.lambda_handler", "Environment": {"Variables": environment}}
    cluster = {"arn": expected["cluster_arn"], "status": "ACTIVE", "endpoint": "https://example.test",
               "certificateAuthority": {"data": "certificate"}}
    clients = {"s3": SimpleNamespace(), "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": expected["account_id"]}),
               "lambda": SimpleNamespace(get_function_configuration=lambda **kwargs: current),
               "eks": SimpleNamespace(describe_cluster=lambda **kwargs: {"cluster": cluster})}
    node = {"metadata": {"name": pins["node_name"], "uid": pins["node_uid"],
                         "labels": {"adp.dev/transform-isolation": "v1"}}, "spec": {},
            "status": {"conditions": [{"type": "Ready", "status": "True"}]}}
    policy = {"metadata": {"uid": "policy-a"},
              "spec": {"podSelector": {}, "policyTypes": ["Ingress", "Egress"]}}
    reads, probes = [], []

    class API:
        def __init__(self, **kwargs):
            self.client = SimpleNamespace(close=lambda: None)

        def request(self, method, path, **kwargs):
            assert method == "GET"
            reads.append(path)
            return node if path.startswith("/api/v1/nodes/") else policy

    async def exact(reference, **kwargs):
        return json.dumps(candidate if reference == "candidate-ref" else {}).encode()

    monkeypatch.setattr(module, "TransformKubernetesAPI", API)
    monkeypatch.setattr(module, "verify_isolation", lambda probe, *args: probes.append(probe["kind"]))
    evidence = module.CandidateEvidence({"artifact_bucket": "private", "scope": example.scope, "installed": expected,
        "candidate_reference": "candidate-ref", "isolation_outputs": {"provider": "provider-ref", "check": "check-ref"}},
        SimpleNamespace(client=lambda name, **kwargs: clients[name]), clock=lambda: example.now)
    monkeypatch.setattr(evidence, "exact", exact)
    if different:
        with pytest.raises(ValueError, match="protected candidate differs"):
            await evidence.installed(selected=selected)
        assert reads == probes == []
    else:
        installed = await evidence.installed(selected=selected)
        assert installed["candidate"] == candidate
        assert installed["candidate"]["scope"] == example.scope != selected["scope"]
        assert len(reads) == 2 and probes == ["provider", "check"]


@pytest.mark.parametrize("fault", [None, "version", "hash", "oversize", "null"])
async def test_evidence_storage_reads_exact_immutable_version_and_never_writes(fault):
    module = script()
    calls = []

    class S3:
        def get_object(self, **kwargs):
            calls.append(kwargs)
            return {"Body": io.BytesIO(b"original"), "VersionId": "other" if fault == "version" else "version-1",
                    "ContentLength": 100 if fault == "oversize" else 8}

    evidence = module.CandidateEvidence({"artifact_bucket": "private"}, SimpleNamespace(client=lambda *a, **k: S3()))
    reference = {"bucket": "private", "key": "original", "version": "null" if fault == "null" else "version-1",
                 "sha256": sha256(b"false" if fault == "hash" else b"original").hexdigest()}
    if fault:
        with pytest.raises(ValueError):
            await evidence.exact(reference, maximum=16)
    else:
        assert await evidence.exact(reference, maximum=16) == b"original"
        assert evidence.receipts == [{**reference, "bytes": 8}]
    assert calls == ([] if fault == "null" else [{"Bucket": "private", "Key": "original", "VersionId": "version-1"}])


@pytest.mark.parametrize("fault", [None, "false_control", "numeric_control", "missing_control", "wrong_image",
                                   "wrong_uid", "wrong_node", "injected_env", "changed_command", "failed_pod", "false_hash"])
def test_raw_isolation_output_and_original_pod_are_required_together(fault):
    from l5_services.adapters.transform.pod_isolation import AdmittedNode
    from l5_services.adapters.transform.qualification_candidate import CONTROLS
    from l5_services.workers.execution import AuthorityRevoked

    module = script()
    pins = {"provider_image": "registry/provider@sha256:" + "b" * 64, "node_name": "node-a", "node_uid": "d" * 36}
    program = sha256(Path(module.isolation_probe.__file__).read_bytes()).hexdigest()
    selection = {"protocol": module.isolation_probe.PROTOCOL, "nonce": "e" * 64,
                 "program_sha256": program, "control_addresses": ["10.0.0.1"]}
    value = {**selection, "observations": dict.fromkeys(CONTROLS, True), "native_calls": False, "qualified": False,
             "live_acceptance": "not_evaluated", "source_sha256": sha256(b"original-source-v1\n").hexdigest(),
             "candidate_sha256": sha256(b"admitted-write-v1\n").hexdigest()}
    output = json.dumps(value)
    command = ["python", "-m", "l5_services.adapters.transform.isolation_probe"]
    pod = module.isolation_manifest({"namespace": "checks", "node_name": "node-a"}, pins["provider_image"],
                                    "isolation-a", "", selection, "f" * 64)
    pod["spec"]["containers"][0]["command"] = command + [json.dumps(selection, sort_keys=True)]
    pod["metadata"]["uid"] = "pod-a"
    pod["status"] = {"containerStatuses": [{"name": "isolation", "restartCount": 0,
        "imageID": pins["provider_image"], "state": {"terminated": {"exitCode": 0,
            "startedAt": "2026-11-14T11:00:00+00:00", "finishedAt": "2026-11-14T11:00:10+00:00"}}}]}
    probe = {"kind": "provider", "pod_uid": "pod-a", "program_sha256": program, "command": command,
             "observations": dict.fromkeys(CONTROLS, True), "image": pins["provider_image"],
             "output_sha256": sha256(output.encode()).hexdigest()}
    envelope = {"kind": "provider", "pod": pod, "output": output, "output_sha256": probe["output_sha256"]}
    if fault in {"false_control", "numeric_control", "missing_control"}:
        if fault == "missing_control":
            probe["observations"].pop("shell_denied")
        else:
            probe["observations"]["shell_denied"] = False if fault == "false_control" else 1
    elif fault == "wrong_image":
        pod["status"]["containerStatuses"][0]["imageID"] = "sha256:" + "a" * 64
    elif fault == "wrong_uid":
        pod["metadata"]["uid"] = "foreign"
    elif fault == "wrong_node":
        pod["spec"]["nodeName"] = "foreign"
    elif fault == "injected_env":
        pod["spec"]["containers"][0]["env"] = [{"name": "AWS_ACCESS_KEY_ID", "value": "fixture"}]
    elif fault == "changed_command":
        pod["spec"]["containers"][0]["command"] = ["python", "-c", "print('claimed')"]
    elif fault == "failed_pod":
        pod["status"]["containerStatuses"][0]["state"]["terminated"]["exitCode"] = 1
    elif fault == "false_hash":
        probe["output_sha256"] = "a" * 64
    node = AdmittedNode("node-a", pins["node_uid"], ())
    if fault:
        with pytest.raises((ValueError, AuthorityRevoked)):
            module.verify_isolation(probe, envelope, pins, "checks", node)
    else:
        module.verify_isolation(probe, envelope, pins, "checks", node)
