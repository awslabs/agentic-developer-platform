"""Expired original inspection has no write, provider or cleanup ports."""

from copy import deepcopy
from datetime import timedelta
from hashlib import sha256
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest

from l5_services.adapters.transform.pod_isolation import pod_manifest
from l5_services.adapters.transform.qualification_candidate import digest
from l5_services.adapters.transform.qualification_recovery import CandidateRecoveryReader, original_intent
from l5_services.workers.execution import AuthorityRevoked
import test_qualification_proposal

example = test_qualification_proposal.example


@pytest.fixture
def recovery(example):
    operation = example.operation
    selected = operation["selection"]
    selected["admitted_at"] = (example.now - timedelta(minutes=5)).isoformat()
    selected["deadline_at"] = (example.now - timedelta(minutes=1)).isoformat()
    operation["state"] = "outcome_unknown"
    name = "tf-" + digest([operation["operation_id"], selected])[:40]
    operation["readback_ref"] = {"schema": "transform-candidate-send/v1", "qualified": False,
        "intent_sha256": "f" * 64, "manifest_sha256": "a" * 64, "executor_name": name}
    intent = original_intent(operation)
    owner = sha256((":".join(intent[field] for field in ("tenant_id", "product_id", "project_id"))
                   + f":{intent['run_id']}:{intent['attempt_token']}").encode()).hexdigest()[:40]
    pins = selected["pins"]
    pod = pod_manifest(name=name, namespace="provider", labels={"adp.dev/transform-work": owner},
        node_name=pins["node_name"], image=pins["provider_image"], container="provider",
        command=["python", "-m", "l5_services.adapters.transform.provider_runner"],
        sources=[{"configMap": {"name": name + "-part-0000"}}], deadline=240)
    pod["metadata"]["uid"] = "original-pod"
    pod["status"] = {"containerStatuses": [{"name": "provider", "imageID": pins["provider_image"],
        "state": {"terminated": {"exitCode": 0,
            "startedAt": selected["admitted_at"], "finishedAt": selected["deadline_at"]}}}]}
    node = {"metadata": {"name": pins["node_name"], "uid": pins["node_uid"],
                         "labels": {"adp.dev/transform-isolation": "v1"}}}
    receipt = {"kind": "transform-provider-observation-v1", **intent, "readback": None,
               "capability_trace": {"schema": "transform-provider-trace/v1", "frames": [], "continuations": []}}
    installation = {"namespace": "provider", "provider_environment": [], "original_executor_uid": "original-pod"}
    calls, reads = [], []

    class Evidence:
        async def installation(self, current):
            assert current == selected
            calls.append("installation")
            return deepcopy(installation)

        async def read(self, path, *, raw, maximum):
            reads.append(path)
            if path.endswith("/log"):
                assert raw
                return json.dumps(receipt).encode()
            assert raw is False
            return deepcopy(node if path.startswith("/api/v1/nodes/") else pod)

    def request(value):
        assert value.method == "GET"
        calls.append(value.url.path)
        return httpx.Response(200, json=example.configuration if value.url.path.endswith("/configuration") else operation)

    async def read():
        async with httpx.AsyncClient(base_url="https://example.invalid", transport=httpx.MockTransport(request)) as client:
            return await CandidateRecoveryReader(client, evidence, example.scope, operation["operation_id"],
                                                  clock=lambda: example.now).read()

    evidence = Evidence()
    return SimpleNamespace(example=example, operation=operation, selected=selected, receipt=receipt, pod=pod,
        node=node, installation=installation, evidence=evidence, calls=calls, reads=reads, read=read)


async def test_expired_original_local_exit_zero_never_proves_remote_no_effect(recovery):
    before = deepcopy((recovery.operation, recovery.pod))
    result = await recovery.read()
    assert result["native_outcome"] == result["state"] == "outcome_unknown"
    assert result["original_deadline_at"] == recovery.selected["deadline_at"]
    assert result["replacement_submit_allowed"] is result["qualified"] is result["normal_run_admitted"] is False
    assert result["state_changed"] is result["cleanup_performed"] is False
    assert result["evidence"]["local_termination"]["exit_code"] == 0
    assert result["evidence"]["retained_native_readbacks"] == []
    assert digest(result["evidence"]) == result["evidence_sha256"]
    assert len(recovery.reads) == 5 and recovery.calls.count("installation") == 2
    assert (recovery.operation, recovery.pod) == before


@pytest.mark.parametrize("state", ["running", "failed", "stopped", "completed", "unknown"])
async def test_retained_native_identity_is_observation_without_settlement_or_replacement(recovery, state):
    recovery.receipt["readback"] = {"native_id": "native-a", "attempt_token": recovery.receipt["attempt_token"],
                                    "input_hash": recovery.receipt["input_hash"], "state": state}
    result = await recovery.read()
    assert result["evidence"]["retained_native_readbacks"] == [recovery.receipt["readback"]]
    assert result["native_outcome"] == "outcome_unknown"
    assert result["state_changed"] is result["replacement_submit_allowed"] is False


@pytest.mark.parametrize("fault", ["uid", "node", "image", "command", "environment", "labels", "native_scope",
    "native_token", "null_patch", "deadline", "configuration", "source_hash"])
async def test_drift_and_foreign_evidence_stop_inspection(recovery, fault):
    if fault == "uid":
        recovery.pod["metadata"]["uid"] = "replacement"
    elif fault == "node":
        recovery.node["metadata"]["uid"] = "b" * 36
    elif fault in {"image", "command", "environment"}:
        key = "env" if fault == "environment" else fault
        recovery.pod["spec"]["containers"][0][key] = "foreign"
    elif fault == "labels":
        recovery.pod["metadata"]["labels"]["tenant-tampering"] = "foreign"
    elif fault == "native_scope":
        recovery.receipt["tenant_id"] = "foreign"
    elif fault == "native_token":
        recovery.receipt["readback"] = {"native_id": "native-a", "attempt_token": "b" * 64,
                                       "input_hash": recovery.receipt["input_hash"], "state": "stopped"}
    elif fault == "null_patch":
        recovery.receipt["patch"] = "claimed"
    elif fault == "deadline":
        recovery.pod["spec"]["activeDeadlineSeconds"] = 241
    elif fault == "configuration":
        recovery.example.configuration["scope"]["owner_id"] = "foreign"
    else:
        recovery.receipt["input_hash"] = "b" * 64
    with pytest.raises((ValueError, AuthorityRevoked)):
        await recovery.read()


@pytest.mark.parametrize("change", ["pod_uid", "node_uid", "configuration", "installation", "read_denied"])
async def test_entire_inspection_requires_unchanged_authority_and_evidence(recovery, change):
    original = recovery.evidence.read

    async def read(path, **kwargs):
        value = await original(path, **kwargs)
        if path.endswith("/log"):
            if change == "pod_uid":
                recovery.pod["metadata"]["uid"] = "replacement"
            elif change == "node_uid":
                recovery.node["metadata"]["uid"] = "b" * 36
            elif change == "configuration":
                recovery.example.configuration["scope"]["relationship_revision"] = "2"
            elif change == "installation":
                recovery.installation["worker_revision"] = "new"
            else:
                response = httpx.Response(403, request=httpx.Request("GET", "https://example.invalid/log"))
                response.raise_for_status()
        return value

    recovery.evidence.read = read
    with pytest.raises((ValueError, AuthorityRevoked, httpx.HTTPStatusError)):
        await recovery.read()


async def test_script_transport_exposes_only_bounded_get_reads():
    path = Path(__file__).resolve().parents[2] / "scripts/inspect-transform-candidate.py"
    spec = importlib.util.spec_from_file_location("inspect_transform_candidate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    calls = []

    def request(*args, **kwargs):
        calls.append((args, kwargs))
        return b"original"

    evidence = module.RecoveryEvidence({}, None)
    evidence.api = SimpleNamespace(request=request)
    assert await evidence.read("/original/log", raw=True, maximum=1024) == b"original"
    assert calls == [(("GET", "/original/log"), {"raw": True, "maximum": 1024, "timeout_seconds": 2,
        "params": {"container": "provider", "limitBytes": 1024}})]


async def test_boto3_cluster_timestamp_does_not_break_canonical_recovery_receipt(recovery, monkeypatch):
    path = Path(__file__).resolve().parents[2] / "scripts/inspect-transform-candidate.py"
    spec = importlib.util.spec_from_file_location("inspect_transform_candidate", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    pins = recovery.selected["pins"]
    expected = {"account_id": "123456789012", "region": "us-east-1", "worker_name": "original-worker",
                "worker_arn": "arn:aws:lambda:us-east-1:123456789012:function:original-worker",
                "worker_role_arn": "arn:aws:iam::123456789012:role/original-worker",
                "worker_code_sha256": "original-code", "worker_revision": "original-revision",
                "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/original-cluster"}
    endpoint, certificate = "https://original.eks.amazonaws.com", "Y2E="
    environment = {"L5_WORKER_FACTORY": "l5_services.runtime_transform:factory", "L5_SERVICE_ID": "transform",
        **{"L5_TRANSFORM_" + field.upper(): pins[field] for field in ("provider_image", "check_image", "node_name", "node_uid")},
        "L5_TRANSFORM_CLUSTER_NAME": "original-cluster", "L5_TRANSFORM_CLUSTER_ENDPOINT": endpoint,
        "L5_TRANSFORM_CLUSTER_CA": certificate, "L5_TRANSFORM_PROVIDER_NAMESPACE": "provider"}
    worker = {"FunctionArn": expected["worker_arn"], "Role": expected["worker_role_arn"],
        "CodeSha256": expected["worker_code_sha256"], "RevisionId": expected["worker_revision"],
        "State": "Active", "LastUpdateStatus": "Successful", "Runtime": "python3.12", "Layers": [],
        "Handler": "l5_services.workers.execution.lambda_handler", "Environment": {"Variables": environment}}
    cluster = {"arn": expected["cluster_arn"], "name": "original-cluster", "status": "ACTIVE",
               "endpoint": endpoint, "certificateAuthority": {"data": certificate},
               "createdAt": recovery.example.now - timedelta(days=10)}
    services = {
        "sts": SimpleNamespace(get_caller_identity=lambda: {"Account": expected["account_id"]}),
        "lambda": SimpleNamespace(get_function_configuration=lambda **_: deepcopy(worker)),
        "eks": SimpleNamespace(describe_cluster=lambda **_: {"cluster": deepcopy(cluster)}),
    }
    monkeypatch.setattr(module, "TransformKubernetesAPI", lambda **_: SimpleNamespace())
    evidence = module.RecoveryEvidence({"installed": expected, "original_executor_uid": "original-pod"},
                                      SimpleNamespace(client=lambda service, **_: services[service]))
    recovery.evidence.installation = evidence.installation
    result = await recovery.read()
    installed = await evidence.installation(recovery.selected)
    assert installed["cluster"] == {"arn": cluster["arn"], "name": cluster["name"], "status": "ACTIVE",
                                    "endpoint": endpoint, "certificateAuthority": {"data": certificate}}
    assert result["evidence"]["installed_sha256"] == digest(installed)
    assert result["native_outcome"] == "outcome_unknown"
    assert result["state_changed"] is result["replacement_submit_allowed"] is False
