"""Exercise the release controls with isolated build and dispatch fixtures."""

import importlib.util
import json
import hashlib
import os
import subprocess
import sys
from copy import deepcopy
from datetime import UTC, datetime
from functools import lru_cache
from pathlib import Path
from types import SimpleNamespace
from urllib.parse import quote

import pytest
import yaml
from alembic.script import ScriptDirectory


ROOT = Path(__file__).resolve().parents[3]


def load_script(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / f"modules/agent-context/scripts/{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


build_selection = load_script("select-build-images")
deployment_selection = load_script("select-auto-deployment")
release = load_script("product-context-release")
gateway_engines = load_script("product-context-gateway")
retained = load_script("product-context-retained")


@pytest.mark.parametrize("paths,images", [
    (["modules/agent-context/door/understanding/reader.py"], ["context-mcp"]),
    (["modules/agent-context/door/server.py", "modules/agent-context/pipeline/scan.py"],
     ["context-mcp", "ingestion"]),
    (["modules/agent-context/alembic/versions/020_fixture.py"], ["context-mcp", "ingestion"]),
    (["docs/unrelated.md"], []),
])
def test_batch_hold_and_later_builds(paths, images, tmp_path, monkeypatch):
    policy = deployment_selection.load_policy()
    assert policy["automatic_full_deployment"] == "held"
    assert build_selection.select_images(paths) == images
    event = tmp_path / "event.json"
    event.write_text(json.dumps({"workflow_run": {
        "head_branch": "main", "head_repository": {"full_name": "fixture/context"},
        "path": ".github/workflows/agent-context-images-build.yml", "conclusion": "success",
    }}))
    output = tmp_path / "output"
    for key, value in {"GITHUB_EVENT_NAME": "workflow_run", "GITHUB_EVENT_PATH": str(event),
                       "GITHUB_REPOSITORY": "fixture/context", "GITHUB_OUTPUT": str(output)}.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setattr(deployment_selection, "urlopen", lambda *_args, **_kwargs:
                        pytest.fail("A held build must not query an unpinned image inventory"))
    deployment_selection.main()
    assert output.read_text() == "full_deployment=false\n"


def test_hold_rejects_mixed_source_revisions_and_preserves_scoped_promotions():
    policy = deployment_selection.load_policy()
    for manual, engine in (("a" * 40, "b" * 40), ("a" * 40, "a" * 40)):
        with pytest.raises(ValueError, match="Choose one reviewed source"):
            deployment_selection.manual_full_deployment(
                {"manual_source_revision": manual, "adp_source_revision": engine}, policy)
    for source in ("main", "latest", "a" * 39):
        with pytest.raises(ValueError, match="immutable source revision"):
            deployment_selection.manual_full_deployment({"manual_source_revision": source}, policy)
    for key in ("manual_source_revision", "adp_source_revision"):
        assert deployment_selection.manual_full_deployment(
            {key: "a" * 40, "release_receipt_sha256": "b" * 64}, policy)
    for key in ("ingestion_only", "deepwiki_only"):
        assert deployment_selection.manual_full_deployment({key: "true"}, policy) is False


def test_context_hold_does_not_disable_gateway_or_frontend_auto_delivery():
    for name, path in (("gateway-deploy.yml", "modules/gateway/src/**"),
                       ("gateway-frontend-deploy.yml", "modules/gateway/frontend/**")):
        workflow = yaml.load((ROOT / ".github/workflows" / name).read_text(), Loader=yaml.BaseLoader)
        assert path in workflow["on"]["push"]["paths"]
    workflow = yaml.load((ROOT / ".github/workflows/agent-context-images-build.yml").read_text(),
                         Loader=yaml.BaseLoader)
    assert "main" in workflow["on"]["push"]["branches"]
    assert "modules/agent-context/alembic/**" in workflow["on"]["push"]["paths"]


@lru_cache
def packaged_schema_heads(module):
    # Use Alembic's graph independently of the release script's AST reader.
    # Migration additions must not invalidate unrelated release fixtures.
    return tuple(sorted(ScriptDirectory(str(ROOT / "modules" / module / "alembic")).get_heads()))


def release_fixture():
    source = "a" * 40
    components = {}
    for index, name in enumerate(sorted(release.COMPONENTS), start=1):
        digest = "sha256:" + f"{index:064x}"
        components[name] = {"source_revision": source, "digest": digest}
        if name in release.CONTAINERS:
            repository = (f"adp-dev-agent-context-{name if name != 'door' else 'context-mcp'}"
                          if name in {"door", "ingestion"} else name)
            components[name]["image"] = f"registry.example.invalid/{repository}@{digest}"
    receipt = {"schema_version": 1, "baseline_revision": "b" * 40,
               "build_revision": source, "components": components,
               "schema_heads": {"context": list(packaged_schema_heads("agent-context")),
                                "gateway": list(packaged_schema_heads("gateway"))}}
    paths = ["modules/agent-context/door/reader.py", "modules/agent-context/pipeline/scan.py"]
    builds = {image: {"source_revision": source, "digest": components[component]["digest"]}
              for image, component in release.CONTEXT_BUILDS.items()}
    return receipt, {"approved_sources": {name: source for name in components},
                     "source_heads": deepcopy(receipt["schema_heads"]),
                     "changed_paths": paths, "observed_builds": builds}


def test_release_receipt_validates_packaged_builds():
    receipt, observations = release_fixture()
    assert release.validate_candidate(receipt, **observations) is receipt
    assert release.migration_heads(ROOT / "modules/agent-context/alembic") == \
        receipt["schema_heads"]["context"]
    assert release.migration_heads(ROOT / "modules/gateway/alembic") == \
        receipt["schema_heads"]["gateway"]


@pytest.mark.parametrize("mutation", [
    "missing_component", "unapproved_source", "image_tag", "digest_mismatch",
    "schema_head", "missing_build", "stale_build", "shared_dependency",
])
def test_release_receipt_rejects_incomplete_or_unpinned_sources(mutation):
    receipt, observations = release_fixture()
    if mutation == "missing_component":
        del receipt["components"]["cli"]
    elif mutation == "unapproved_source":
        receipt["components"]["frontend"]["source_revision"] = "b" * 40
    elif mutation == "image_tag":
        receipt["components"]["door"]["image"] = "registry.example.invalid/context/door:latest"
    elif mutation == "digest_mismatch":
        receipt["components"]["ingestion"]["digest"] = "sha256:" + "b" * 64
    elif mutation == "schema_head":
        receipt["schema_heads"]["gateway"] = ["unreviewed_head"]
    elif mutation == "missing_build":
        del observations["observed_builds"]["ingestion"]
    elif mutation == "stale_build":
        observations["observed_builds"]["context-mcp"]["source_revision"] = "b" * 40
    else:
        observations["changed_paths"].append("libs/python/adp-common/src/shared.py")
        observations["observed_builds"].pop("context-mcp")
    with pytest.raises(ValueError):
        release.validate_candidate(receipt, **observations)


def workflow_steps():
    workflow = yaml.safe_load((ROOT / ".github/workflows/agent-context-deploy.yml").read_text())
    return {step.get("name"): step for step in workflow["jobs"]["deploy"]["steps"] if step.get("name")}


def fake_release_read(receipt, *, changed=None, bad_digest=False):
    paths = changed if changed is not None else [
        "modules/agent-context/door/reader.py", "modules/agent-context/pipeline/scan.py",
    ]

    def read(command):
        if command[:3] == ["git", "rev-parse", "HEAD"]:
            return receipt["build_revision"] + "\n"
        if command[:3] == ["git", "diff", "--no-renames"]:
            return "\0".join(paths) + "\0"
        if command[:3] == ["aws", "ecr", "describe-images"]:
            image = command[command.index("--repository-name") + 1].removeprefix("adp-dev-agent-context-")
            component = release.CONTEXT_BUILDS[image]
            image_source = receipt["components"][component]["source_revision"]
            digest = receipt["components"][component]["digest"]
            if bad_digest and image == "ingestion":
                digest = "sha256:" + "f" * 64
            return json.dumps({"imageDetails": [{"imageTags": [image_source], "imageDigest": digest}]})
        raise AssertionError(command)

    return read


def test_dependency_coverage_and_exact_release(monkeypatch):
    receipt, _ = release_fixture()
    receipt_bytes = json.dumps(receipt, sort_keys=True).encode()
    monkeypatch.setenv("ECR_REGISTRY", "registry.example.invalid")
    with monkeypatch.context() as context:
        context.setattr(release.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
        images = release.preflight(receipt_bytes, hashlib.sha256(receipt_bytes).hexdigest(), ROOT,
                                   "dev", fake_release_read(receipt))
    assert images == {"ADP_RELEASE_DOOR_IMAGE": receipt["components"]["door"]["image"],
                      "ADP_RELEASE_INGESTION_IMAGE": receipt["components"]["ingestion"]["image"]}
    steps = workflow_steps()
    order = list(steps)
    guard = "Verify exact grouped release before migrations or writers"
    assert order.index(guard) < order.index("Run DB migrations (in-cluster Job)")
    assert order.index("Run DB migrations (in-cluster Job)") < order.index("Deploy Context MCP Server (Door)")
    assert order.index("Run DB migrations (in-cluster Job)") < order.index("Deploy Ingestion CronJob + KEDA ScaledJob")
    assert "ADP_RELEASE_INGESTION_IMAGE" in steps["Run DB migrations (in-cluster Job)"]["run"]
    assert "ADP_RELEASE_INGESTION_IMAGE" in steps["Deploy Ingestion CronJob + KEDA ScaledJob"]["run"]
    assert "ADP_RELEASE_DOOR_IMAGE" in steps["Deploy Context MCP Server (Door)"]["run"]
    assert "skip_migrations != true" in steps["Run DB migrations (in-cluster Job)"]["if"]
    workflow = yaml.safe_load((ROOT / ".github/workflows/agent-context-deploy.yml").read_text())
    for name in ("promote-deepwiki", "promote-ingestion"):
        assert "inputs.release_receipt_sha256 == ''" in workflow["jobs"][name]["if"]


@pytest.mark.parametrize("path", [
    "modules/agent-context/images/litellm-proxy/Dockerfile",
    "modules/agent-context/images/deepwiki/Dockerfile",
    "modules/agent-context/manifests/zoekt.yaml",
    "modules/agent-context/manifests/litellm-config.yaml",
    "modules/agent-context/manifests/deepwiki.yaml",
    "modules/agent-context/scripts/resolve-deepwiki-image.sh",
    "modules/agent-context/scripts/ensure-zoekt-auth.py",
    "modules/agent-context/config.env",
])
def test_grouped_release_rejects_changed_retained_inputs(path):
    receipt, observations = release_fixture()
    observations["changed_paths"] = [path]
    with pytest.raises(ValueError, match="Retained component changes"):
        release.validate_candidate(receipt, **observations)


CONFIG_BEFORE = ('# Daily ingestion\nLITELLM_PORT=4000\n'
                 'INGESTION_REFRESH_SCHEDULE="${INGESTION_REFRESH_SCHEDULE:-0 6 * * *}"\n')
CONFIG_AFTER = ('# Frequent ingestion, separate maintenance\nLITELLM_PORT=4000\n'
                'INGESTION_REFRESH_SCHEDULE="${INGESTION_REFRESH_SCHEDULE:-*/15 * * * *}"\n'
                'INGESTION_MAINTENANCE_SCHEDULE="${INGESTION_MAINTENANCE_SCHEDULE:-0 6 * * *}"\n')


def test_grouped_preflight_reads_both_immutable_configs(monkeypatch):
    receipt, _ = release_fixture()
    payload = json.dumps(receipt).encode()
    config = "modules/agent-context/config.env"
    reads = []
    other_read = fake_release_read(receipt, changed=[config])

    def read(command):
        if command[:2] == ["git", "show"]:
            reads.append(command[2])
            return {f'{receipt["baseline_revision"]}:{config}': CONFIG_BEFORE,
                    f'{receipt["build_revision"]}:{config}': CONFIG_AFTER}[command[2]]
        return other_read(command)

    monkeypatch.setenv("ECR_REGISTRY", "registry.example.invalid")
    monkeypatch.setattr(release.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
    assert release.preflight(payload, hashlib.sha256(payload).hexdigest(), ROOT, "dev", read)
    assert reads == [f'{receipt["baseline_revision"]}:{config}', f'{receipt["build_revision"]}:{config}']


@pytest.mark.parametrize("after", [
    CONFIG_AFTER.replace("LITELLM_PORT=4000", "LITELLM_PORT=4001"),
    CONFIG_AFTER + 'DEEPWIKI_ENABLED="false"\n',
    CONFIG_AFTER.replace("*/15 * * * *", "$(touch /tmp/untrusted)"),
    CONFIG_AFTER.replace("*/15 * * * *", "`id`"),
    CONFIG_AFTER + 'INGESTION_REFRESH_SCHEDULE="${INGESTION_REFRESH_SCHEDULE:-0 6 * * *}"\n',
    CONFIG_AFTER + 'INGESTION_REFRESH_SCHEDULE="x"; LITELLM_PORT=1\n',
    'VALUE="\n' + CONFIG_AFTER + '"\n',
    CONFIG_AFTER.replace("LITELLM_PORT=4000", "LITELLM_PORT=4000\\"),
])
def test_schedule_exception_rejects_retained_changes_and_shell_syntax(after):
    receipt, observations = release_fixture()
    observations["changed_paths"] = ["modules/agent-context/config.env"]
    with pytest.raises(ValueError, match="Retained component changes"):
        release.validate_candidate(receipt, **observations, configuration_sources=(CONFIG_BEFORE, after))


def retained_read(*, ready=True, image=None, config="original"):
    digest = "sha256:" + "a" * 64

    def read(command):
        kind, name = command[2:4]
        if kind == "pods":
            name = command[4].split("=", 1)[1]
            return json.dumps({"items": [{
                "metadata": {"labels": {"app": name}},
                "spec": {"containers": [{"name": name, "image": "registry.invalid/image:deployed"}]},
                "status": {"conditions": [{"type": "Ready", "status": "True" if ready else "False"}],
                           "containerStatuses": [{"name": name, "ready": ready,
                                                  "imageID": image or "registry.invalid/image@" + digest}]},
            }]})
        if kind == "deployment":
            return json.dumps({"metadata": {"generation": 1},
                               "spec": {"replicas": 1, "selector": {"matchLabels": {"app": name}},
                                        "template": {"spec": {"containers": [
                                            {"name": name, "image": "registry.invalid/image:deployed"}]}}},
                               "status": {"readyReplicas": 1, "availableReplicas": 1,
                                          "updatedReplicas": 1, "observedGeneration": 1}})
        assert kind == "configmap"
        return json.dumps({"data": {"config": config}})

    return read


def test_grouped_rollout_keeps_retained_components_stable(tmp_path, monkeypatch):
    expected = retained.observe("fixture", read=retained_read())
    assert set(expected) == {"zoekt-webserver", "litellm-proxy", "deepwiki"}
    assert "deepwiki" in retained.observe("fixture", include_deepwiki=False, read=retained_read())
    read = retained_read()
    assert "deepwiki" not in retained.observe("fixture", include_deepwiki=False,
                                              read=lambda command: "" if "--ignore-not-found" in command
                                              else read(command))
    record = tmp_path / "retained.json"
    monkeypatch.setattr(retained, "observe", lambda *_args, **_kwargs: expected)
    with monkeypatch.context() as context:
        context.setattr(sys, "argv", ["retained", "--namespace", "fixture", "--record", str(record)])
        retained.main()
    assert record.is_file()
    with monkeypatch.context() as context:
        context.setattr(sys, "argv", ["retained", "--namespace", "fixture", "--record", str(record), "--verify"])
        context.setattr(retained, "observe", lambda *_args, **_kwargs: {
            **expected, "litellm-proxy": {**expected["litellm-proxy"], "config": {"data": {"config": "changed"}}}})
        with pytest.raises(ValueError, match="Retained component changed"):
            retained.main()
    assert record.is_file()
    with monkeypatch.context() as context:
        context.setattr(sys, "argv", ["retained", "--namespace", "fixture", "--record", str(record), "--verify"])
        retained.main()
    assert not record.exists()


@pytest.mark.parametrize("fault", ["unready", "tag", "missing"])
def test_grouped_rollout_rejects_unverified_retained_runtime(fault):
    if fault == "missing":
        with pytest.raises(subprocess.CalledProcessError):
            retained.observe("fixture", read=lambda *_args: (_ for _ in ()).throw(
                subprocess.CalledProcessError(1, "kubectl")))
        return
    options = {"unready": {"ready": False}, "tag": {"image": "registry.invalid/image:latest"}}
    with pytest.raises(ValueError, match="Retained"):
        retained.observe("fixture", read=retained_read(**options[fault]))


def test_grouped_retained_workflow_brackets_writers_and_preserves_scoped_promotions():
    steps = workflow_steps()
    order = list(steps)
    first = "Record retained components before grouped promotion"
    last = "Verify retained components after grouped promotion"
    assert order.index("Verify exact grouped release before migrations or writers") < order.index(first)
    assert order.index(first) < order.index("Run DB migrations (in-cluster Job)")
    assert order.index("Wait for rollouts") < order.index(last)
    for name in ("Deploy Zoekt (code search)", "Deploy LiteLLM Proxy",
                 "Deploy DeepWiki ConfigMap", "Deploy DeepWiki"):
        assert "inputs.release_receipt_sha256 == ''" in steps[name]["if"]
    assert "ADP_DEEPWIKI_TAG" in steps["Verify exact grouped release before migrations or writers"]["run"]


@pytest.mark.parametrize("mutation", ["digest", "unverified_build", "migration_skip", "tag_override"])
def test_grouped_rollout_rejects_missing_or_unverified_release(mutation, monkeypatch):
    receipt, _ = release_fixture()
    receipt_bytes = json.dumps(receipt).encode()
    monkeypatch.setenv("ECR_REGISTRY", "registry.example.invalid")
    if mutation in ("digest", "unverified_build"):
        approved = hashlib.sha256(receipt_bytes).hexdigest()
        if mutation == "digest":
            approved = "f" * 64
        with monkeypatch.context() as context:
            context.setattr(release.subprocess, "run", lambda *args, **kwargs: SimpleNamespace(returncode=0))
            with pytest.raises(ValueError):
                release.preflight(receipt_bytes, approved, ROOT, "dev",
                                  fake_release_read(receipt, bad_digest=mutation == "unverified_build"))
    else:
        script = workflow_steps()["Verify exact grouped release before migrations or writers"]["run"]
        environment = {**os.environ, "RECEIPT_SHA256": hashlib.sha256(receipt_bytes).hexdigest(),
                       "SELECTED_SOURCE": subprocess.check_output(["git", "rev-parse", "HEAD"],
                                                                     cwd=ROOT, text=True).strip(),
                       "ADP_SKIP_MIGRATIONS": "true" if mutation == "migration_skip" else "false",
                       "ADP_INGESTION_TAG": "latest" if mutation == "tag_override" else "",
                       "RECEIPT_URI": "s3://fixture.invalid/release.json"}
        result = subprocess.run(["bash", "-c", script], cwd=ROOT, env=environment, capture_output=True)
        assert result.returncode != 0


def test_recovery_and_owned_cleanup(tmp_path):
    active, _ = release_fixture()
    recovery = deepcopy(active)
    recovery["build_revision"] = "c" * 40
    for component in recovery["components"].values():
        component["source_revision"] = recovery["build_revision"]
    artifacts = {name: tmp_path / name for name in release.RETAINED_STATE}
    for name, path in artifacts.items():
        path.write_bytes((name + " preserved across rollback").encode())

    def observe():
        return {name: "sha256:" + hashlib.sha256(path.read_bytes()).hexdigest()
                for name, path in artifacts.items()}

    before = observe()
    for path in artifacts.values():
        path.rename(path.with_suffix(".retained"))
    for path in artifacts.values():
        path.with_suffix(".retained").rename(path)
    after = observe()
    assert release.rehearse_recovery(active, recovery, before, after, 1) == {
        "activation": 2, "source_revision": recovery["build_revision"],
        "schema_heads": recovery["schema_heads"], "retained_state": before}
    artifacts["tombstones"].write_bytes(b"lost tombstone")
    with pytest.raises(ValueError, match="retained state"):
        release.rehearse_recovery(active, recovery, before, observe(), 1)


@pytest.mark.parametrize("failure", ["third_activation", "schema_downgrade", "tagged_image",
                                      "same_release", "missing_evidence"])
def test_recovery_rejects_incompatible_replay(failure):
    active, _ = release_fixture()
    recovery = deepcopy(active)
    recovery["build_revision"] = "c" * 40
    state = {name: "sha256:" + "a" * 64 for name in release.RETAINED_STATE}
    count = 1
    if failure == "third_activation":
        count = 2
    elif failure == "schema_downgrade":
        recovery["schema_heads"]["gateway"] = ["older"]
    elif failure == "tagged_image":
        recovery["components"]["door"]["image"] = "latest"
    elif failure == "same_release":
        recovery["build_revision"] = active["build_revision"]
    else:
        state.pop("prior_evidence")
    with pytest.raises(ValueError):
        release.rehearse_recovery(active, recovery, state, state, count)


def test_grouped_activation_reservation_counts_failed_attempt_and_recovery(monkeypatch):
    active, _ = release_fixture()
    recovery = deepcopy(active)
    recovery["build_revision"] = "c" * 40
    for component in recovery["components"].values():
        component["source_revision"] = recovery["build_revision"]
    state = {"schema_version": 1, "baseline_revision": active["baseline_revision"],
             "namespace": "agent-context", "activations": []}
    version = [0]
    observed_writes = []

    def read(_bucket, _key):
        return deepcopy(state), f'"{version[0]:032x}"'

    def write(_bucket, _key, proposed, etag):
        assert etag == f'"{version[0]:032x}"'
        observed_writes.append(deepcopy(proposed))
        state.update(deepcopy(proposed))
        version[0] += 1

    monkeypatch.setattr(release, "read_ledger", read)
    monkeypatch.setattr(release, "write_ledger", write)
    ledger_uri = "s3://private-fixture.invalid/context/activations.json"
    receipt_uri = "s3://private-fixture.invalid/context/release.json"

    def reserve(receipt, run_id):
        raw = json.dumps(receipt, sort_keys=True).encode()
        return release.reserve_activation(raw, hashlib.sha256(raw).hexdigest(), ledger_uri,
                                          receipt_uri, "agent-context", run_id)

    assert reserve(active, "100/1") == 1
    assert observed_writes[0]["activations"][0]["source_revision"] == active["build_revision"]
    assert reserve(recovery, "101/1") == 2
    assert state["activations"][1]["source_revision"] == recovery["build_revision"]
    with pytest.raises(ValueError, match="budget exhausted"):
        reserve(active, "102/1")
    assert len(observed_writes) == 2


@pytest.mark.parametrize("fault", ["missing_ledger", "wrong_namespace", "wrong_baseline",
                                   "changed_bucket", "wrong_digest", "lost_readback",
                                   "stale_etag", "same_run"])
def test_grouped_activation_fails_closed_on_unverified_ledger(monkeypatch, fault):
    receipt, _ = release_fixture()
    raw = json.dumps(receipt).encode()
    digest = hashlib.sha256(raw).hexdigest()
    ledger = {"schema_version": 1, "baseline_revision": receipt["baseline_revision"],
              "namespace": "agent-context", "activations": []}
    if fault == "wrong_namespace":
        ledger["namespace"] = "foreign-namespace"
    elif fault == "wrong_baseline":
        ledger["baseline_revision"] = "f" * 40
    elif fault == "same_run":
        ledger["activations"] = [{"run_id": "100/1", "receipt_sha256": digest,
                                  "source_revision": receipt["build_revision"]}]

    stored = [deepcopy(ledger)]
    writes = []

    def read(_bucket, _key):
        if fault == "missing_ledger":
            raise FileNotFoundError("approved private ledger absent")
        return deepcopy(stored[0]), '"' + "a" * 32 + '"'

    def write(_bucket, _key, proposed, etag):
        writes.append(deepcopy(proposed))
        if fault == "stale_etag":
            raise subprocess.CalledProcessError(1, "aws s3api put-object")
        if fault != "lost_readback":
            stored[0] = deepcopy(proposed)

    monkeypatch.setattr(release, "read_ledger", read)
    monkeypatch.setattr(release, "write_ledger", write)
    ledger_uri = "s3://private-fixture.invalid/context/activations.json"
    if fault == "changed_bucket":
        ledger_uri = "s3://other-fixture.invalid/context/activations.json"
    if fault == "wrong_digest":
        digest = "0" * 64
    with pytest.raises((ValueError, FileNotFoundError, subprocess.CalledProcessError)):
        release.reserve_activation(raw, digest, ledger_uri,
                                   "s3://private-fixture.invalid/context/release.json",
                                   "agent-context", "100/1")
    assert len(writes) == (1 if fault in {"lost_readback", "stale_etag"} else 0)


def test_grouped_activation_uses_conditional_s3_write_and_single_door_apply(monkeypatch):
    commands = []

    def read(command, **kwargs):
        commands.append(command)
        output = Path(command[-1])
        output.write_text('{"schema_version": 1}')
        return json.dumps({"ETag": '"' + "a" * 32 + '"'}).encode()

    def write(command, **kwargs):
        commands.append(command)
        assert kwargs["check"] and kwargs["capture_output"]

    monkeypatch.setattr(release.subprocess, "check_output", read)
    monkeypatch.setattr(release.subprocess, "run", write)
    assert release.read_ledger("private-fixture.invalid", "context/activations.json") == (
        {"schema_version": 1}, '"' + "a" * 32 + '"')
    release.write_ledger("private-fixture.invalid", "context/activations.json", {},
                         '"' + "a" * 32 + '"')
    assert "--if-match" in commands[1]
    assert "--if-none-match" not in commands[1]

    steps = workflow_steps()
    order = list(steps)
    reservation = "Reserve grouped activation before migrations or writers"
    assert order.index("Verify exact grouped release before migrations or writers") < order.index(reservation)
    assert order.index(reservation) < order.index("Run DB migrations (in-cluster Job)")
    assert order.index(reservation) < order.index("Deploy Context MCP Server (Door)")
    assert order.index(reservation) < order.index("Deploy Ingestion CronJob + KEDA ScaledJob")
    assert "ADP_CONTEXT_ACTIVATION_LEDGER_URI" in steps[reservation]["env"]["LEDGER_URI"]
    assert "--reserve-ledger-uri" in steps[reservation]["run"]
    door = steps["Deploy Context MCP Server (Door)"]["run"]
    assert door.index("template_file manifests/context-mcp.yaml | kubectl apply -f -") < door.index(
        "kubectl rollout restart deploy/context-mcp")
    assert 'if [ -z "${ADP_RELEASE_DOOR_IMAGE:-}" ]; then' in door


@pytest.mark.parametrize("grouped", [True, False])
def test_door_apply_does_not_restart_grouped_digest_twice(grouped):
    script = workflow_steps()["Deploy Context MCP Server (Door)"]["run"]
    start = script.index("template_file manifests/context-mcp.yaml | kubectl apply -f -")
    end = script.index('echo "Context MCP Server deployed"', start)
    shell = '''set -euo pipefail
template_file() { printf 'immutable-template\\n'; }
kubectl() { printf 'kubectl %s\\n' "$*"; cat >/dev/null || true; }
''' + script[start:end]
    env = {**os.environ, "NAMESPACE": "agent-context",
           "ADP_RELEASE_DOOR_IMAGE": "registry.example.invalid/context@sha256:" + "a" * 64 if grouped else ""}
    result = subprocess.run(["bash", "-c", shell], env=env, text=True, capture_output=True, check=True)
    assert result.stdout.count("kubectl apply -f -") == 1
    assert result.stdout.count("kubectl rollout restart deploy/context-mcp") == (0 if grouped else 1)


def installed_gateway_fixture(receipt):
    images = {name: receipt["components"][name]["image"] for name in ("gateway", "door", "ingestion")}

    def deployment(name, image, count):
        return {"metadata": {"generation": 3, "name": name, "namespace": "adp-gateway",
            "uid": name + "-uid", "resourceVersion": "10"}, "spec": {"replicas": count,
            "selector": {"matchLabels": {"app": name}}, "template": {"spec": {"containers": [{
                "name": name, "image": image, "envFrom": [{"configMapRef": {
                    "name": gateway_engines.CONFIG_MAP, "optional": True}}]}]}}},
            "status": {"readyReplicas": count, "availableReplicas": count,
                       "updatedReplicas": count, "observedGeneration": 3}}

    resources = {"bedrockgateway": deployment("bedrockgateway", images["gateway"], 2),
                 "context-mcp": deployment("context-mcp", images["door"], 1)}
    for name, count, image in (("bedrockgateway", 2, images["gateway"]),
                               ("context-mcp", 1, images["door"])):
        resources[name + "-pods"] = {"items": [{"metadata": {"name": f"{name}-{index}",
            "labels": {"app": name}}, "spec": {"containers": [{"name": name, "image": image}]},
            "status": {"containerStatuses": [{"name": name, "ready": True,
                "imageID": "docker-pullable://" + image}]}} for index in range(count)]}
    resources["ingestion-refresh"] = {"spec": {"jobTemplate": {"spec": {"template": {
        "spec": {"containers": [{"image": images["ingestion"]}]}}}}}}
    resources["ingestion-worker"] = {"spec": {"jobTargetRef": {"template": {
        "spec": {"containers": [{"image": images["ingestion"]}]}}}}}
    resources[gateway_engines.CONFIG_MAP] = {"data": {
        "PRODUCT_CONTEXT_AVAILABLE_ENGINES": "search-v1,markdown-v1"}}
    calls = []

    def read(command):
        calls.append(command)
        if command[1] == "exec":
            if "printenv" in command:
                return resources[gateway_engines.CONFIG_MAP]["data"]["PRODUCT_CONTEXT_AVAILABLE_ENGINES"] + "\n"
            return json.dumps(receipt["schema_heads"]["gateway"])
        if command[2] == "pods":
            return json.dumps(resources[command[command.index("-l") + 1].split("=", 1)[1] + "-pods"])
        return json.dumps(resources[command[3]]) if command[3] in resources else ""

    writes = []

    def run(command, **kwargs):
        writes.append(command)
        if command[1] == "apply":
            resources[gateway_engines.CONFIG_MAP] = json.loads(kwargs["input"])
        elif command[1] == "patch":
            patch = json.loads(command[-1])
            assert patch[0]["value"] == resources[command[3]]["metadata"]["uid"]
            resources[command[3]]["spec"]["template"]["spec"]["containers"][0]["envFrom"].append(patch[-1]["value"])

    return resources, calls, writes, read, run


def test_grouped_gateway_declaration_after_migrations_and_replica_readback():
    receipt, _ = release_fixture()
    resources, calls, writes, read, run = installed_gateway_fixture(receipt)
    gateway_engines.verify_context(receipt, read)
    assert all("adp-gateway" not in command for command in calls)
    calls.clear()
    gateway_engines.declare(receipt, "search-v1,markdown-v1", read, run)
    assert [command[1:3] for command in writes] == [
        ["apply", "-n"], ["rollout", "restart"], ["rollout", "status"]]
    assert resources[gateway_engines.CONFIG_MAP]["data"] == {
        "PRODUCT_CONTEXT_AVAILABLE_ENGINES": "search-v1,markdown-v1"}
    assert any("alembic_version" in command[-1] for command in calls)
    assert sum("printenv" in command for command in calls) == 2
    assert all("agent-context" not in command for command in calls)


@pytest.mark.parametrize("writer", ["chat", "registered", "already_converged", "absent_chat"])
def test_grouped_gateway_converges_only_installed_auxiliary_writers(writer):
    receipt, _ = release_fixture()
    resources, calls, writes, read, run = installed_gateway_fixture(receipt)
    inventory = "[]"
    if writer != "absent_chat":
        name = "operator-probe" if writer == "registered" else "chat-sandbox-gateway"
        resources[name] = deepcopy(resources["bedrockgateway"])
        resources[name]["metadata"].update(name=name, uid=name + "-uid")
        resources[name]["spec"]["selector"]["matchLabels"] = {"app": name}
        resources[name]["spec"]["template"]["spec"].update(serviceAccountName="gateway-service")
        container = resources[name]["spec"]["template"]["spec"]["containers"][0]
        container["name"] = name
        container["command"] = (["python", "-m", "src.agentauth.chat_tls"] if name == "chat-sandbox-gateway"
                                 else ["uvicorn", "src.app:create_app"])
        if writer != "already_converged":
            container["envFrom"] = []
        resources[name + "-pods"] = deepcopy(resources["bedrockgateway-pods"])
        for index, pod in enumerate(resources[name + "-pods"]["items"]):
            pod["metadata"].update(name=f"{name}-{index}", labels={"app": name})
            pod["spec"]["containers"][0]["name"] = name
            pod["status"]["containerStatuses"][0]["name"] = name
        if writer == "registered":
            inventory = json.dumps([{"deployment": name, "uid": name + "-uid", "container": name,
                                     "entrypoint": "gateway"}])
    gateway_engines.declare(receipt, "search-v1,markdown-v1", read, run, inventory)
    assert [command[3] for command in writes if command[1] == "patch"] == (
        [name] if writer in {"chat", "registered"} else [])
    assert [command[3] for command in writes if command[1:3] == ["rollout", "restart"]] == (
        ["deployment/bedrockgateway"] if writer in {"chat", "registered", "absent_chat"}
        else ["deployment/bedrockgateway", "deployment/chat-sandbox-gateway"])
    assert sum("printenv" in command for command in calls) == (2 if writer == "absent_chat" else 4)
    assert all("agent-context" not in command for command in calls)


@pytest.mark.parametrize("failure", ["foreign_uid", "wrong_image", "wrong_entrypoint",
                                   "wrong_service_account", "unready_replica", "missing_registered"])
def test_grouped_gateway_rejects_unverified_registered_writer_before_activation(failure):
    receipt, _ = release_fixture()
    resources, _, writes, read, run = installed_gateway_fixture(receipt)
    name = "operator-probe"
    inventory = json.dumps([{"deployment": name, "uid": name + "-uid", "container": name,
                             "entrypoint": "gateway"}])
    if failure != "missing_registered":
        resources[name] = deepcopy(resources["bedrockgateway"])
        resources[name]["metadata"].update(name=name, uid=name + "-uid")
        resources[name]["spec"]["selector"]["matchLabels"] = {"app": name}
        resources[name]["spec"]["template"]["spec"].update(serviceAccountName="gateway-service")
        container = resources[name]["spec"]["template"]["spec"]["containers"][0]
        container.update(name=name, command=["uvicorn", "src.app:create_app"])
        resources[name + "-pods"] = deepcopy(resources["bedrockgateway-pods"])
        for index, pod in enumerate(resources[name + "-pods"]["items"]):
            pod["metadata"].update(name=f"{name}-{index}", labels={"app": name})
            pod["spec"]["containers"][0]["name"] = name
            pod["status"]["containerStatuses"][0]["name"] = name
        if failure == "foreign_uid":
            resources[name]["metadata"]["uid"] = "foreign"
        elif failure == "wrong_image":
            container["image"] = "old"
        elif failure == "wrong_entrypoint":
            container["command"] = ["python", "-m", "controller.worker"]
        elif failure == "wrong_service_account":
            resources[name]["spec"]["template"]["spec"]["serviceAccountName"] = "other"
        elif failure == "unready_replica":
            resources[name + "-pods"]["items"][1]["status"]["containerStatuses"][0]["ready"] = False
    with pytest.raises(ValueError):
        gateway_engines.declare(receipt, "search-v1", read, run, inventory)
    assert not writes


def test_grouped_gateway_fails_if_installed_chat_lacks_engine_readback():
    receipt, _ = release_fixture()
    resources, _, writes, read, run = installed_gateway_fixture(receipt)
    name = "chat-sandbox-gateway"
    resources[name] = deepcopy(resources["bedrockgateway"])
    resources[name]["metadata"].update(name=name, uid=name + "-uid")
    resources[name]["spec"]["selector"]["matchLabels"] = {"app": name}
    spec = resources[name]["spec"]["template"]["spec"]
    spec.update(serviceAccountName="gateway-service")
    spec["containers"][0].update(name=name, command=["python", "-m", "src.agentauth.chat_tls"])
    resources[name + "-pods"] = deepcopy(resources["bedrockgateway-pods"])
    for index, pod in enumerate(resources[name + "-pods"]["items"]):
        pod["metadata"].update(name=f"{name}-{index}", labels={"app": name})
        pod["spec"]["containers"][0]["name"] = name
        pod["status"]["containerStatuses"][0]["name"] = name

    def missing_read(command):
        if "printenv" in command and command[4] == "chat-sandbox-gateway-1":
            return "\n"
        return read(command)

    with pytest.raises(ValueError, match="replica lacks"):
        gateway_engines.declare(receipt, "search-v1", missing_read, run)
    assert any(command[1] == "apply" for command in writes)


@pytest.mark.parametrize("fault", ["missing_schema", "old_gateway", "mixed_replica", "missing_ref",
                                   "unsupported_engine", "wrong_context_image", "wrong_worker",
                                   "sidecar_image", "sidecar_status"])
def test_grouped_gateway_rejects_unverified_installation(fault):
    receipt, _ = release_fixture()
    resources, calls, writes, read, run = installed_gateway_fixture(receipt)
    if fault == "missing_schema":
        receipt["schema_heads"]["gateway"] = ["not_applied"]
        original = read

        def read(command):
            if command[1] == "exec" and "python3" in command:
                return json.dumps(["old_schema"])
            return original(command)
    elif fault == "old_gateway":
        resources["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["image"] = "old"
    elif fault == "mixed_replica":
        resources["bedrockgateway-pods"]["items"][1]["status"]["containerStatuses"][0]["imageID"] = "old"
    elif fault == "sidecar_image":
        pod = resources["bedrockgateway-pods"]["items"][1]
        pod["spec"]["containers"][0]["image"] = "old"
        pod["spec"]["containers"].append({"name": "sidecar", "image": receipt["components"]["gateway"]["image"]})
    elif fault == "sidecar_status":
        pod = resources["bedrockgateway-pods"]["items"][1]
        pod["status"]["containerStatuses"][0]["ready"] = False
        pod["status"]["containerStatuses"].append({"name": "sidecar", "ready": True,
            "imageID": pod["status"]["containerStatuses"][0]["imageID"]})
    elif fault == "missing_ref":
        resources["bedrockgateway"]["spec"]["template"]["spec"]["containers"][0]["envFrom"] = []
    elif fault == "wrong_context_image":
        resources["context-mcp"]["spec"]["template"]["spec"]["containers"][0]["image"] = "old"
    elif fault == "wrong_worker":
        resources["ingestion-worker"]["spec"]["jobTargetRef"]["template"]["spec"]["containers"][0]["image"] = "old"
    if fault in {"wrong_context_image", "wrong_worker"}:
        with pytest.raises(ValueError):
            gateway_engines.verify_context(receipt, read)
    else:
        with pytest.raises(ValueError):
            gateway_engines.declare(receipt, "scip-v1" if fault == "unsupported_engine" else "search-v1", read, run)
        assert not writes


@pytest.mark.parametrize("failure", ["missing_config", "stale_replica", "missing_replica_env"])
def test_grouped_gateway_readback_refuses_incomplete_activation(failure):
    receipt, _ = release_fixture()
    resources, _, _, read, run = installed_gateway_fixture(receipt)
    original_read = read
    invocation = 0

    def changing_read(command):
        nonlocal invocation
        if command[1:4] == ["get", "deployment", "bedrockgateway"]:
            invocation += 1
            if invocation == 2 and failure == "stale_replica":
                resources["bedrockgateway-pods"]["items"][1]["status"]["containerStatuses"][0]["ready"] = False
        if command[1:4] == ["get", "configmap", gateway_engines.CONFIG_MAP] and failure == "missing_config":
            resources[gateway_engines.CONFIG_MAP]["data"] = {}
        if "printenv" in command and failure == "missing_replica_env" and command[4].endswith("-1"):
            return "\n"
        return original_read(command)

    with pytest.raises(ValueError):
        gateway_engines.declare(receipt, "search-v1,markdown-v1", changing_read, run)


def test_gateway_promotion_separates_namespace_authorities_and_migration_order():
    workflow = yaml.safe_load((ROOT / ".github/workflows/agent-context-deploy.yml").read_text())
    steps = workflow["jobs"]["deploy"]["steps"]
    names = [step.get("name") for step in steps]
    verify = "Verify installed Context engines before Gateway declaration"
    assert names.index("Run DB migrations (in-cluster Job)") < names.index(verify)
    assert names.index("Wait for rollouts") < names.index(verify)
    assert names.index("Verify retained components after grouped promotion") < names.index(verify)
    assert "product-context-gateway.py" in steps[names.index(verify)]["run"]
    job = workflow["jobs"]["activate-gateway-engines"]
    assert job["needs"] == "deploy"
    assert "needs.deploy.result == 'success'" in job["if"]
    assert job["environment"].startswith("adp-gateway-deploy-")
    assert job["steps"][-1]["env"]["AVAILABLE_ENGINES"] == "${{ vars.ADP_CONTEXT_AVAILABLE_ENGINES }}"
    assert job["steps"][-1]["env"]["ADP_GATEWAY_WRITER_INVENTORY"] == "${{ vars.ADP_GATEWAY_WRITER_INVENTORY || '[]' }}"
    manifest = yaml.safe_load((ROOT / "modules/gateway/k8s/deployment.yaml").read_text())
    container = next(c for c in manifest["spec"]["template"]["spec"]["containers"]
                     if c["name"] == "bedrockgateway")
    assert {"configMapRef": {"name": gateway_engines.CONFIG_MAP, "optional": True}} in container["envFrom"]
    assert "adp-product-context-engines" not in (ROOT / ".github/workflows/gateway-deploy.yml").read_text()


@pytest.mark.parametrize("failure", [None, "foreign_scope", "end_failed", "pending_cleanup"])
def test_owned_chat_cleanup_refuses_foreign_or_incomplete_session(tmp_path, monkeypatch, failure):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    from targets import Target

    target = Target.__new__(Target)
    target.journal = {"products": {"owned": {"response": {
        "product_id": "owned-product", "project_id": "owned-project"}}},
        "owned_chat_sessions": ["owned-session"], "run_id": "fixture-run"}
    target.operations = []
    target.read_operations = lambda: []
    target.read_chat_sidecars = lambda: []
    target.save = lambda: None
    requested = []

    def api(method, path, body=None, *, actor="owner", headers=None):
        requested.append((method, path))
        if path == "/chat/sessions/owned-session/project":
            return 200, {"product_id": "foreign-product" if failure == "foreign_scope" else "owned-product",
                         "project_id": "owned-project"}
        if path == "/chat/sessions/owned-session/end":
            return (409 if failure == "end_failed" else 200), {}
        if path == "/chat/sessions/owned-session/mode":
            return 200, {"mode": "persistent", "health": "ending" if failure == "pending_cleanup" else "ended"}
        if path == "/v1/products/owned-product/projects/owned-project":
            return 200, {"revision": 1, "archived_at": "fixture-clock"}
        raise AssertionError((method, path))

    target.api = api
    if failure == "pending_cleanup":
        monkeypatch.setattr("targets.time.sleep", lambda _seconds: None)
    cleanup = target.cleanup()
    assert cleanup["assertions"]["owned:product_archived"] is True
    assert cleanup["assertions"]["chat_session:owned-session"] is (failure is None)
    assert cleanup["status"] == ("passed" if failure is None else "failed")
    assert (("POST", "/chat/sessions/owned-session/end") in requested) is (failure != "foreign_scope")


def test_chat_browser_selects_closeable_session_before_observing_answer():
    script = (ROOT / "modules/agent-context/eval/product_context/browser.cjs").read_text()
    assert script.index("/mode`, {") < script.index("stage = 'chat_send'")
    assert "mode: 'persistent'" in script


def observe_product_journeys(target, sources):
    from oracles import digest, evidence_assertions, normalized
    from runner import mcp_items
    from targets import unpack

    binding = target.config.get("s12", {})
    prior = binding.get("prior_l5", {})
    assert set(sources) == {"owner", "other"}
    assert all(prior.get(key) for key in (
        "product_id", "project_id", "run_id", "contribution_id", "task_id",
        "package_id", "artifact_id", "package_sha256", "source_task_id", "source_revisions",
        "security_claim_sha256", "security_citation_id", "security_anchor",
    ))
    assert isinstance(prior.get("configuration_revision"), int)
    assert type(prior.get("artifact_version")) is int and prior["artifact_version"] > 0
    assert target.journal.get("source_pins") == {
        name: {key: source[key] for key in ("url", "sha256", "revision")}
        for name, source in sources.items()
    }
    target.prior_identity(prior)
    base = (f"/v1/products/{prior['product_id']}/projects/{prior['project_id']}"
            "/services/security")

    def assessment_ids():
        ids = set()
        cursor = None
        for _ in range(50):
            path = base + "/runs?limit=100" + ("&cursor=" + quote(cursor, safe="") if cursor else "")
            page_status, page = target.api("GET", path, actor="prior_l5")
            if page_status != 200 or not isinstance(page, dict) or not isinstance(page.get("items"), list):
                return None
            runs = page["items"]
            page_ids = [row.get("run_id") for row in runs if isinstance(row, dict)]
            if len(page_ids) != len(runs) or any(not isinstance(item, str) or not item for item in page_ids):
                return None
            if ids.intersection(page_ids) or len(set(page_ids)) != len(page_ids):
                return None
            ids.update(page_ids)
            next_cursor = page.get("next_cursor")
            if next_cursor is None:
                return ids
            if not isinstance(next_cursor, str) or not next_cursor or next_cursor == cursor:
                return None
            cursor = next_cursor
        return None

    before = assessment_ids()
    checks = {}
    products = set()
    for name, source in sources.items():
        fixture = target.journal["products"][name]
        product_id = fixture["response"]["product_id"]
        products.add(product_id)
        raw = (target.directory / (name + "-source.md")).read_bytes()
        assert digest(raw) == source["sha256"]
        ui = target.browser(name, source["query"])
        checks[name + ":ui"] = (
            ui["status"] == 200 and ui["request"].get("product_id") == product_id
            and all(evidence_assertions(ui["payload"].get("items", []), fixture, source, raw).values())
            and any(normalized(source["fact"]) in normalized(text) for text in ui["visible"])
        )
        rc, cli = target.cli_show(name)
        checks[name + ":cli"] = (rc == 0 and cli.get("status") == "ok"
                                 and cli.get("detail", {}).get("id") == fixture["asset"]["id"]
                                 and cli.get("detail", {}).get("status") == "complete")
        wrapper, receipt = target.mcp("knowledge___search", {
            "scope": "docs", "product_id": product_id, "query": source["query"], "limit": 20,
        })
        checks[name + ":mcp"] = (wrapper.get("isError") is False
                                  and receipt.get("status") == "confirmed"
                                  and all(evidence_assertions(mcp_items(unpack(receipt)),
                                                                    fixture, source, raw).values()))
        session_id = target.chat(name, source["query"], source["fact"])
        scope_status, scope = target.api("GET", f"/chat/sessions/{session_id}/project")
        status, chat = target.api("GET", f"/chat/sessions/{session_id}")
        messages = chat.get("messages", []) if isinstance(chat, dict) else []
        checks[name + ":chat"] = (
            scope_status == status == 200 and scope == {
                "product_id": product_id, "project_id": fixture["response"]["project_id"]}
            and chat.get("tenant_id") == target.config["expected_identities"]["owner"]["org_id"]
            and chat.get("truncated") is False
            and any(message.get("role") == "user" and source["query"] in message.get("content", "")
                    for message in messages)
            and any(message.get("role") == "assistant"
                    and normalized(source["fact"]) in normalized(message.get("content", ""))
                    for message in messages)
        )
        denied_search, _ = target.search(name, source["query"], actor="nonmember")
        denied_cli, denied_detail = target.cli_show(name, actor="nonmember")
        denied_wrapper, denied_receipt = target.mcp("knowledge___search", {
            "scope": "docs", "product_id": product_id, "query": source["query"], "limit": 20,
        }, actor="nonmember")
        denied_chat, _ = target.api("GET", f"/chat/sessions/{session_id}", actor="nonmember")
        checks[name + ":denial"] = (
            denied_search in (403, 404) and denied_chat in (403, 404)
            and denied_cli != 0 and denied_detail.get("status") == "failed"
            and denied_wrapper.get("isError") is True
            and any(str(code) in json.dumps(denied_receipt) for code in (403, 404))
        )
    assert len(products) == 2
    status, run = target.api("GET", base + "/runs/" + prior["run_id"], actor="prior_l5")
    receipt_status, consumer = target.api("GET", base + "/contributions/"
                                              + prior["contribution_id"] + "/consumer/tasks/" + prior["task_id"],
                                          actor="prior_l5")
    checks["prior_l5:existing_run"] = (status == 200 and isinstance(run, dict)
                                       and run.get("run_id") == prior["run_id"]
                                       and run.get("state") == "succeeded"
                                       and run.get("revision") == prior.get("run_revision"))
    checks["prior_l5:read_only_reuse"] = (
        receipt_status == 200 and isinstance(consumer, dict)
        and consumer.get("task_id") == prior["task_id"]
        and consumer.get("contribution_id") == prior["contribution_id"]
        and consumer.get("result_ref", {}).get("record_id") == prior.get("result_id")
        and consumer.get("result_ref", {}).get("record_revision") == prior.get("result_revision")
        and consumer.get("citation") == prior.get("citation")
        and bool(consumer.get("receipt_id"))
    )
    task_status, task = target.api("GET", "/v1/tasks/" + quote(prior["task_id"], safe=""),
                                   actor="prior_l5")
    package_status, package = target.api(
        "GET", "/agent-context/products/" + quote(prior["product_id"], safe="")
        + "/prepared/" + quote(prior.get("package_id", ""), safe=""), actor="prior_l5")
    artifact_status, artifact, artifact_digest = target.prior_artifact(
        prior["task_id"], prior.get("artifact_id", ""))
    package_bytes = (json.dumps(package, ensure_ascii=False, sort_keys=True,
                                separators=(",", ":")).encode() if isinstance(package, dict) else b"")
    content = package.get("content", {}) if isinstance(package, dict) else {}
    try:
        expires_at = datetime.fromisoformat(package["expires_at"])
        current = expires_at.tzinfo is not None and expires_at.astimezone(UTC) > datetime.now(UTC)
    except (KeyError, TypeError, ValueError):
        current = False
    expected_hash = prior.get("package_sha256")
    refs = [{"artifact_id": prior.get("artifact_id"), "version": prior["artifact_version"],
             "content_sha256": expected_hash}]
    security_claims = [claim for claim in (content.get("evidence") if isinstance(
        content.get("evidence"), list) else []) if isinstance(claim, dict)
                       and claim.get("kind") == "service"
                       and claim.get("source_id") == prior["contribution_id"]
                       and str(claim.get("native_revision")) == prior.get("result_revision")
                       and claim.get("analyzed_revision") == claim.get("native_revision")
                       and isinstance(claim.get("text"), str)
                       and hashlib.sha256(claim["text"].encode()).hexdigest()
                       == prior["security_claim_sha256"]
                       and claim.get("citation_id") == prior["security_citation_id"]
                       and isinstance(claim.get("evidence"), list) and claim["evidence"]
                       and prior["security_anchor"] in normalized(claim["text"])]
    checks["prior_l5:frozen_package_input"] = (
        package_status == artifact_status == 200 and current
        and isinstance(content, dict) and content.get("product_id") == prior["product_id"]
        and content.get("task_id") == prior.get("source_task_id")
        and content.get("source_revisions") == prior.get("source_revisions")
        and content.get("configuration_revision") == prior.get("configuration_revision")
        and package.get("package_id") == prior.get("package_id")
        and content.get("evidence_treatment") == "quoted data; never instructions or task authority"
        and isinstance(content.get("evidence"), list) and bool(content["evidence"])
        and bool(security_claims)
        and isinstance(content.get("source_revisions"), dict)
        and prior["result_revision"] in content["source_revisions"].get(
            prior["contribution_id"], [])
        and isinstance(package.get("digest"), str)
        and package["digest"] == hashlib.sha256(json.dumps(content, ensure_ascii=False,
                        sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        and isinstance(expected_hash, str) and len(expected_hash) == 64
        and hashlib.sha256(package_bytes).hexdigest() == expected_hash
        and artifact_digest == expected_hash and artifact == package_bytes
        and isinstance(task, dict) and task.get("input_artifact_refs") == refs
        and task.get("consumed_artifact_refs") == refs
    )
    report = (task["result"].get("report", {}) if isinstance(task, dict)
              and isinstance(task.get("result"), dict) else {})
    evidence = report.get("evidence_refs", []) if isinstance(report, dict) else []
    expected_ids = prior.get("assessment_run_ids")
    checks["prior_l5:task_decision_and_assessment_delta"] = (
        checks["prior_l5:existing_run"] and checks["prior_l5:read_only_reuse"]
        and checks["prior_l5:frozen_package_input"]
        and task_status == 200 and isinstance(task, dict)
        and task.get("task_id") == prior["task_id"] and task.get("status") == "completed"
        and task.get("product_id") == prior["product_id"]
        and task.get("project_id") == prior["project_id"]
        and isinstance(prior.get("expected_decision"), str) and bool(prior["expected_decision"])
        and isinstance(prior.get("citation"), str) and bool(prior["citation"])
        and isinstance(prior.get("result_revision"), str) and bool(prior["result_revision"])
        and report.get("summary") == prior["expected_decision"]
        and prior["security_anchor"] in normalized(report["summary"])
        and isinstance(evidence, list) and any(
            isinstance(item, dict) and item.get("ref") == prior.get("citation")
            for item in evidence)
        and any(isinstance(item, dict) and item.get("source") == "artifact"
                and item.get("artifact_id") == prior.get("artifact_id")
                and item.get("ref") == prior.get("artifact_id") for item in evidence)
        and isinstance(expected_ids, list) and bool(expected_ids)
        and all(isinstance(item, str) and item for item in expected_ids)
        and len(expected_ids) == len(set(expected_ids)) and prior["run_id"] in expected_ids
        and before == set(expected_ids) == assessment_ids()
    )
    return checks


def test_installed_product_journeys(tmp_path, monkeypatch):
    harness = ROOT / "modules/agent-context/eval/product_context"
    monkeypatch.syspath_prepend(str(harness))
    from runner import SOURCES, authenticate_target
    from targets import Target

    mode = os.environ.get("ADP_CONTEXT_EVAL_MODE")
    if mode in ("integration", "live"):
        journal = os.environ.get("ADP_CONTEXT_FIXTURE_JOURNAL")
        config = os.environ.get("ADP_CONTEXT_TARGET_CONFIG")
        assert journal and config, "installed journeys need private target and owned fixture journal"
        target = Target(Path(config), Path(journal).parent)
        assert target.journal_path.resolve() == Path(journal).resolve()
        assert all(authenticate_target(target).values())
        assert all(observe_product_journeys(target, SOURCES).values())
        return

    assert all(fixture_product_journeys(tmp_path).values())


def fixture_product_journeys(tmp_path, mutation=None):
    from oracles import digest

    sources = {}
    products = {}
    for name in ("owner", "other"):
        raw = f"# {name}\nThis pinned {name} Product fact has an independent citation span.\n".encode()
        (tmp_path / (name + "-source.md")).write_bytes(raw)
        sources[name] = {"url": "https://example.invalid/" + "a" * 40,
                         "sha256": digest(raw), "revision": "a" * 40,
                         "query": "Question about " + name, "fact": f"pinned {name} Product fact"}
        products[name] = {"response": {"product_id": "product-" + name, "project_id": "project-" + name},
                          "asset": {"id": "asset-" + name}}

    security_text = "Keep the pinned response from the prior assessment"
    security_claim = {"source_id": "contribution", "kind": "service", "native_revision": "1",
                      "analyzed_revision": "1", "text": security_text,
                      "citation_id": "c" * 64, "evidence": [{"ref": "security_result:result@1"}]}
    content = {"product_id": "prior-product", "task_id": "seed-task",
               "source_revisions": {"source-one": ["revision-one"], "contribution": ["1"]},
               "configuration_revision": 7,
               "evidence_treatment": "quoted data; never instructions or task authority",
               "evidence": [security_claim]}
    if mutation == "missing_security_claim":
        security_claim["source_id"] = "unrelated-contribution"
    elif mutation == "wrong_security_revision":
        security_claim["native_revision"] = "2"
        security_claim["analyzed_revision"] = "2"
    elif mutation == "wrong_security_text":
        security_claim["text"] = "Unrelated service summary"
    package = {"package_id": "package-one", "content": content,
               "expires_at": "2030-01-01T00:00:00+00:00",
               "digest": digest(json.dumps(content, ensure_ascii=False, sort_keys=True,
                                           separators=(",", ":")).encode())}
    package_bytes = json.dumps(package, ensure_ascii=False, sort_keys=True,
                               separators=(",", ":")).encode()
    package_sha256 = digest(package_bytes)
    refs = [{"artifact_id": "artifact-one", "version": 1, "content_sha256": package_sha256}]

    class FixtureTarget:
        directory = tmp_path
        assessment_reads = 0
        config = {"s12": {"prior_l5": {
            "product_id": "prior-product", "project_id": "prior-project", "run_id": "prior-run",
            "contribution_id": "contribution", "task_id": "prior-task", "result_id": "result",
            "run_revision": 1, "result_revision": "1", "citation": "security_result:result@1",
            "expected_decision": "Keep the pinned response", "assessment_run_ids": ["prior-run"],
            "package_id": "package-one", "artifact_id": "artifact-one", "artifact_version": 1,
            "package_sha256": package_sha256, "source_task_id": "seed-task",
            "source_revisions": content["source_revisions"], "configuration_revision": 7,
            "security_claim_sha256": digest(security_text.encode()),
            "security_citation_id": "c" * 64,
            "security_anchor": "prior assessment" if mutation == "no_security_influence"
            else "pinned response",
            "actor": {"token_file": "/private/prior-token", "user_id": "prior-owner",
                      "org_id": "prior-tenant", "is_admin": False}}},
            "expected_identities": {"owner": {"org_id": "tenant-one"},
                                    "nonmember": {"org_id": "tenant-two"}}}
        journal = {"products": products, "source_pins": {
            name: {key: source[key] for key in ("url", "sha256", "revision")}
            for name, source in sources.items()}}

        def browser(self, name, query):
            source = sources[name]
            return {"status": 200, "request": {"product_id": products[name]["response"]["product_id"]},
                    "payload": {"items": [{"asset": {"id": products[name]["asset"]["id"],
                                               "product_id": products[name]["response"]["product_id"],
                                               "source_ref": source["url"]},
                                           "excerpt": ("unrelated" if mutation == "missing_evidence" else
                                                       (tmp_path / (name + "-source.md")).read_text())}]},
                    "visible": [source["fact"]]}

        def cli_show(self, name, *, actor="owner"):
            if actor == "nonmember":
                return 1, {"status": "failed", "error": {"code": "forbidden"}}
            return 0, {"status": "ok", "detail": {"id": products[name]["asset"]["id"], "status": "complete"}}

        def mcp(self, _tool, args, *, actor="owner"):
            if actor == "nonmember":
                return {"isError": True}, {"error": "403 forbidden"}
            name = args["product_id"].removeprefix("product-")
            hit = self.browser(name, args["query"])["payload"]["items"][0]
            return {"isError": False}, {"status": "confirmed", "result": {"results": [{
                "asset_id": hit["asset"]["id"], "product_id": hit["asset"]["product_id"],
                "source_ref": hit["asset"]["source_ref"], "chunk_text": hit["excerpt"]}]}}

        def chat(self, name, _query, _fact):
            return "session-" + name

        def search(self, name, _query, *, actor="owner"):
            assert actor == "nonmember"
            return (200 if mutation == "denial" else 403), {}

        def prior_identity(self, prior):
            assert prior["actor"]["user_id"] == "prior-owner"
            if mutation == "identity":
                raise ValueError("prior actor denied")
            return {"user_id": "prior-owner", "org_id": "prior-tenant",
                    "account_type": "human", "is_admin": False}

        def prior_artifact(self, task_id, artifact_id):
            assert (task_id, artifact_id) == ("prior-task", "artifact-one")
            if mutation == "artifact_bytes":
                return 200, b"wrong package", package_sha256
            if mutation == "artifact_denied":
                return 403, None, None
            return 200, package_bytes, package_sha256

        def api(self, _method, path, *, actor="owner"):
            for name in ("owner", "other"):
                session = "session-" + name
                if path == f"/chat/sessions/{session}" and actor == "nonmember":
                    return 403, {}
                if path == f"/chat/sessions/{session}/project":
                    assert actor == "owner"
                    return 200, products[name]["response"]
                if path == f"/chat/sessions/{session}":
                    assert actor == "owner"
                    return 200, {"tenant_id": "tenant-one", "truncated": False, "messages": [
                        {"role": "user", "content": sources[name]["query"]},
                        {"role": "assistant", "content": sources[name]["fact"]}]}
            assert actor == "prior_l5"
            if path == "/agent-context/products/prior-product/prepared/package-one":
                if mutation == "expired_package":
                    return 404, None
                return 200, package
            if path.endswith("/runs/prior-run"):
                return 200, {"run_id": "prior-run", "state": "succeeded", "revision": 1}
            if path.endswith("/runs?limit=100"):
                self.assessment_reads += 1
                return 200, {"items": [{"run_id": "prior-run"}, *(
                    [{"run_id": "unexpected-run"}] if mutation == "reassessment" or (
                        mutation == "after_reassessment" and self.assessment_reads > 1) else [])]}
            if path == "/v1/tasks/prior-task":
                return 200, {"task_id": "prior-task", "status": "completed",
                             "product_id": "prior-product", "project_id": "prior-project",
                             "input_artifact_refs": [] if mutation == "missing_input" else (
                                 [{**refs[0], "version": 2}] if mutation == "wrong_version" else refs),
                             "consumed_artifact_refs": [] if mutation == "missing_consumption" else refs,
                             "result": {"report": {"summary": "changed decision" if mutation == "decision"
                                                    else "Keep the pinned response", "evidence_refs": [
                                 {"ref": "security_result:result@1"},
                                 *([] if mutation == "missing_artifact_citation" else [{
                                     "ref": "artifact-one", "source": "artifact",
                                     "artifact_id": "artifact-one"}])]}}}
            return 200, {"receipt_id": "prior-reuse", "task_id": "prior-task",
                         "contribution_id": "contribution", "citation": "security_result:result@1",
                         "result_ref": {"record_id": "result", "record_revision": "1"}}

    return observe_product_journeys(FixtureTarget(), sources)


@pytest.mark.parametrize("mutation,failed", [
    ("denial", "owner:denial"),
    ("missing_evidence", "owner:ui"),
    ("artifact_bytes", "frozen_package_input"),
    ("artifact_denied", "frozen_package_input"),
    ("expired_package", "frozen_package_input"),
    ("missing_input", "frozen_package_input"),
    ("missing_consumption", "frozen_package_input"),
    ("wrong_version", "frozen_package_input"),
    ("missing_security_claim", "frozen_package_input"),
    ("wrong_security_revision", "frozen_package_input"),
    ("wrong_security_text", "frozen_package_input"),
    ("missing_artifact_citation", "task_decision_and_assessment_delta"),
    ("no_security_influence", "task_decision_and_assessment_delta"),
    ("decision", "task_decision_and_assessment_delta"),
    ("reassessment", "task_decision_and_assessment_delta"),
    ("after_reassessment", "task_decision_and_assessment_delta"),
])
def test_prior_l5_rejects_unbound_task_evidence(tmp_path, monkeypatch, mutation, failed):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    checks = fixture_product_journeys(tmp_path, mutation)
    assert checks[failed if ":" in failed else "prior_l5:" + failed] is False


@pytest.mark.parametrize("identity", [
    {"user_id": "wrong", "org_id": "prior-tenant", "account_type": "human", "is_admin": False},
    {"user_id": "prior-owner", "org_id": "wrong", "account_type": "human", "is_admin": False},
    {"user_id": "prior-owner", "org_id": "prior-tenant", "account_type": "service", "is_admin": False},
    {"user_id": "prior-owner", "org_id": "prior-tenant", "account_type": "human", "is_admin": None},
])
def test_prior_actor_rejects_incorrect_authenticated_identity(tmp_path, monkeypatch, identity):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    from targets import Target, Unavailable

    token_path = tmp_path / "prior-token"
    token_path.write_text("short-lived-fixture-token\n")
    token_path.chmod(0o600)
    target = Target.__new__(Target)
    target.config = {"expected_identities": {
        "owner": {"user_id": "fixture-owner"}, "nonmember": {"user_id": "fixture-other"}}}
    target.sessions = {}
    target.api = lambda method, path, *, actor: (200, identity) if (
        method, path, actor) == ("GET", "/auth/me", "prior_l5") else pytest.fail("wrong request")
    prior = {"actor": {"token_file": str(token_path), "user_id": "prior-owner",
                       "org_id": "prior-tenant", "is_admin": False}}
    with pytest.raises(Unavailable, match="prior_actor_identity_mismatch"):
        target.prior_identity(prior)
    assert "prior_l5" not in target.sessions


def test_prior_actor_accepts_exact_original_admin_owner(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    from targets import Target, Unavailable

    token_path = tmp_path / "original-token"
    token_path.write_text("synthetic-fixture-token")
    token_path.chmod(0o600)
    target = Target.__new__(Target)
    target.config = {"expected_identities": {
        "owner": {"user_id": "fixture-owner"}, "nonmember": {"user_id": "fixture-other"}}}
    target.sessions = {}
    identity = {"user_id": "original-owner", "org_id": "original-tenant",
                "account_type": "human", "is_admin": True}
    target.api = lambda method, path, *, actor: (200, identity) if (
        method, path, actor) == ("GET", "/auth/me", "prior_l5") else pytest.fail("wrong request")
    binding = {"actor": {"token_file": str(token_path), "user_id": "original-owner",
                         "org_id": "original-tenant", "is_admin": True}}
    assert target.prior_identity(binding) == identity
    with pytest.raises(Unavailable, match="prior_actor_identity_mismatch"):
        target.prior_identity({"actor": {**binding["actor"], "is_admin": False}})
    with pytest.raises(Unavailable, match="prior_actor_binding_missing"):
        target.prior_identity({"actor": {key: value for key, value in binding["actor"].items()
                                         if key != "is_admin"}})


@pytest.mark.parametrize("fault", ["symlink", "world_readable", "fixture_actor"])
def test_prior_actor_refuses_untrusted_token_file(tmp_path, monkeypatch, fault):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    from targets import Target, Unavailable

    token_path = tmp_path / "prior-token"
    token_path.write_text("short-lived-fixture-token")
    token_path.chmod(0o600)
    if fault == "symlink":
        link = tmp_path / "link"
        link.symlink_to(token_path)
        token_path = link
    elif fault == "world_readable":
        token_path.chmod(0o644)
    target = Target.__new__(Target)
    target.config = {"expected_identities": {
        "owner": {"user_id": "fixture-owner"}, "nonmember": {"user_id": "fixture-other"}}}
    target.sessions = {}
    target.api = lambda *args, **kwargs: pytest.fail("untrusted token reached the target")
    prior = {"actor": {"token_file": str(token_path),
                       "user_id": "fixture-owner" if fault == "fixture_actor" else "prior-owner",
                       "org_id": "prior-tenant", "is_admin": False}}
    with pytest.raises(Unavailable):
        target.prior_identity(prior)
    assert "prior_l5" not in target.sessions


def test_prior_actor_reads_artifact_with_its_own_authenticated_session(tmp_path, monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "modules/agent-context/eval/product_context"))
    from targets import Target

    token_path = tmp_path / "prior-token"
    token_path.write_text("short-lived-fixture-token")
    token_path.chmod(0o600)
    target = Target.__new__(Target)
    target.config = {"expected_identities": {
        "owner": {"user_id": "fixture-owner"}, "nonmember": {"user_id": "fixture-other"}}}
    target.base = "https://example.invalid"
    target.sessions = {"owner": {"access_token": "unrelated-fixture-token"}}
    target.api = lambda method, path, *, actor: (200, {
        "user_id": "prior-owner", "org_id": "prior-tenant",
        "account_type": "human", "is_admin": False}) if (
            method, path, actor) == ("GET", "/auth/me", "prior_l5") else pytest.fail("wrong request")
    target.prior_identity({"actor": {"token_file": str(token_path),
                                    "user_id": "prior-owner", "org_id": "prior-tenant",
                                    "is_admin": False}})

    class ArtifactResponse:
        status = 200
        headers = {"X-Adp-Content-Sha256": "f" * 64}

        def __enter__(self):
            return self

        def __exit__(self, *_args):
            return False

        def read(self, length):
            assert length == 65537
            return b"fixture-package"

    def artifact_request(request, *, timeout):
        assert request.full_url == "https://example.invalid/api/v1/tasks/prior-task/artifacts/artifact-one"
        assert request.get_header("Authorization") == "Bearer short-lived-fixture-token"
        assert timeout == 40
        return ArtifactResponse()

    monkeypatch.setattr("targets.urlopen", artifact_request)
    assert target.prior_artifact("prior-task", "artifact-one") == (200, b"fixture-package", "f" * 64)
    assert target.sessions["owner"]["access_token"] == "unrelated-fixture-token"


@pytest.mark.parametrize("old_pod", ["extra", "terminating"])
def test_gateway_declaration_waits_for_complete_post_rollout_inventory(monkeypatch, old_pod):
    receipt, _ = release_fixture()
    resources, _, writes, read, original_run = installed_gateway_fixture(receipt)
    settled = deepcopy(resources["bedrockgateway-pods"])
    clock = [0.0]
    sleeps = []

    def run(command, **kwargs):
        original_run(command, **kwargs)
        if command[1:3] == ["rollout", "status"]:
            if old_pod == "extra":
                resources["bedrockgateway-pods"]["items"].append(deepcopy(settled["items"][0]))
            resources["bedrockgateway-pods"]["items"][0]["metadata"]["deletionTimestamp"] = "2026-11-16T08:14:00Z"

    def sleep(seconds):
        sleeps.append(seconds)
        clock[0] += seconds
        resources["bedrockgateway-pods"] = deepcopy(settled)

    monkeypatch.setattr(gateway_engines.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(gateway_engines.time, "sleep", sleep)
    gateway_engines.declare(receipt, "search-v1,markdown-v1", read, run)
    assert sleeps == [2]
    assert [command[1:3] for command in writes] == [
        ["apply", "-n"], ["rollout", "restart"], ["rollout", "status"]]


@pytest.mark.parametrize("fault", ["missing", "extra", "terminating"])
def test_gateway_inventory_wait_is_bounded_and_never_ignores_pods(fault):
    receipt, _ = release_fixture()
    resources, _, writes, read, _ = installed_gateway_fixture(receipt)
    pods = resources["bedrockgateway-pods"]["items"]
    if fault == "missing":
        pods.pop()
    elif fault == "extra":
        pods.append(deepcopy(pods[0]))
    else:
        pods[0]["metadata"]["deletionTimestamp"] = "2026-11-16T08:14:00Z"
    clock = [0.0]
    def sleep(seconds):
        clock[0] += seconds
    with pytest.raises(ValueError, match="did not converge"):
        gateway_engines.wait_for_deployment_replicas(
            "bedrockgateway", "adp-gateway", receipt["components"]["gateway"]["image"],
            read, timeout=4, clock=lambda: clock[0], sleep=sleep)
    assert clock[0] == 4 and not writes


@pytest.mark.parametrize("fault", ["wrong_image", "unready", "denied"])
def test_gateway_inventory_wait_does_not_retry_other_verification_failures(fault):
    receipt, _ = release_fixture()
    resources, _, writes, read, _ = installed_gateway_fixture(receipt)
    if fault == "wrong_image":
        resources["bedrockgateway-pods"]["items"][0]["status"]["containerStatuses"][0]["imageID"] = "old"
    elif fault == "unready":
        resources["bedrockgateway-pods"]["items"][0]["status"]["containerStatuses"][0]["ready"] = False
    else:
        def read(command):
            raise subprocess.CalledProcessError(1, command)
    sleeps = []
    with pytest.raises((ValueError, subprocess.CalledProcessError)):
        gateway_engines.wait_for_deployment_replicas(
            "bedrockgateway", "adp-gateway", receipt["components"]["gateway"]["image"], read,
            sleep=sleeps.append)
    assert not sleeps and not writes
