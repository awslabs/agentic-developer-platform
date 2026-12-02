"""Current runtime evidence must come from complete, stable provider observations."""

import copy
import hashlib
import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from tests.e2e.tools import gateway_runtime_observation as observer

SOURCE = "a" * 40
DIGEST = "sha256:" + "b" * 64
ACCOUNT = "123456789012"
IMAGE = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-gateway@{DIGEST}"
EXPECTED = {"migration_head": "002", "cli_manifest_sha256": "c" * 64}


def runtime():
    deployment = {
        "metadata": {"name": "bedrockgateway", "namespace": "adp-gateway", "uid": "deployment", "generation": 7},
        "spec": {"replicas": 2, "selector": {"matchLabels": {"app": "bedrockgateway"}},
                 "template": {"spec": {"containers": [{"name": "bedrockgateway", "image": IMAGE}]}}},
        "status": {"observedGeneration": 7, "updatedReplicas": 2, "availableReplicas": 2, "readyReplicas": 2},
    }
    replicas = {"items": [{"metadata": {"uid": "replicaset", "ownerReferences": [{"uid": "deployment", "controller": True}]}}]}
    pods = {"items": [{
        "metadata": {"name": f"pod-{i}", "namespace": "adp-gateway", "uid": f"pod-{i}",
                     "ownerReferences": [{"uid": "replicaset", "controller": True}]},
        "status": {"conditions": [{"type": "Ready", "status": "True"}], "containerStatuses": [{
            "name": "bedrockgateway", "ready": True, "state": {"running": {}}, "imageID": IMAGE, "containerID": f"containerd://{i}"}]},
    } for i in range(2)]}
    return deployment, replicas, pods


def proof():
    return {"database_heads": ["002"], "image_heads": ["002"], "cli_manifest_sha256": EXPECTED["cli_manifest_sha256"],
            "product_profile_enabled": "true", "product_onboarding_enabled": "true", "health": "healthy"}


@pytest.mark.parametrize("fault", ["old_image", "not_ready", "foreign_owner", "replica_missing", "unobserved_generation", "unknown_process"])
def test_partial_or_foreign_rollouts_cannot_qualify(fault):
    deployment, replicas, pods = runtime()
    if fault == "old_image":
        pods["items"][1]["status"]["containerStatuses"][0]["imageID"] = IMAGE.replace("b", "d")
    elif fault == "not_ready":
        pods["items"][1]["status"]["containerStatuses"][0]["ready"] = False
    elif fault == "foreign_owner":
        pods["items"][1]["metadata"]["ownerReferences"][0]["uid"] = "foreign"
    elif fault == "replica_missing":
        pods["items"].pop()
    elif fault == "unobserved_generation":
        deployment["metadata"]["generation"] += 1
    else:
        del pods["items"][1]["status"]["containerStatuses"][0]["containerID"]
    with pytest.raises(observer.ObservationFailed):
        observer.serving_snapshot(deployment, replicas, pods, IMAGE)


@pytest.mark.parametrize("field,value", [
    ("database_heads", ["001"]), ("image_heads", ["001"]), ("cli_manifest_sha256", "d" * 64),
    ("product_profile_enabled", "false"), ("product_onboarding_enabled", "false"), ("health", "unhealthy"),
])
def test_schema_cli_admission_or_health_disagreement_refuses_evidence(field, value):
    observation = {**proof(), field: value}
    with pytest.raises(observer.ObservationFailed):
        observer.verify_schema(observation, EXPECTED, "true", "true")


def test_source_hashes_come_from_an_unchanged_selected_checkout(tmp_path):
    gateway = tmp_path / "modules/gateway"
    versions = gateway / "alembic/versions"
    versions.mkdir(parents=True)
    (gateway / "cli").mkdir()
    (versions / "001.py").write_text("revision = '001'\ndown_revision = None\n")
    (versions / "002.py").write_text("revision = '002'\ndown_revision = '001'\n")
    manifest = gateway / "cli/command-manifest.json"
    manifest.write_text('{"commands": []}\n')
    def git(*args):
        return subprocess.check_output(["git", "-C", str(tmp_path), *args], text=True, stderr=subprocess.PIPE).strip()
    git("init")
    git("add", ".")
    git("-c", "user.name=Fixture", "-c", "user.email=fixture@example.invalid", "commit", "-m", "fixture")
    revision = git("rev-parse", "HEAD")
    assert observer.expected_source(gateway, revision) == {
        "migration_head": "002", "cli_manifest_sha256": hashlib.sha256(manifest.read_bytes()).hexdigest()}
    with pytest.raises(observer.ObservationFailed, match="source_checkout_changed"):
        observer.expected_source(gateway, "f" * 40)
    manifest.write_text("changed")
    with pytest.raises(observer.ObservationFailed, match="source_checkout_dirty"):
        observer.expected_source(gateway, revision)


class Provider:
    def __init__(self, fault=None):
        self.deployment, self.replicas, self.pods = runtime()
        self.calls, self.probes, self.snapshots, self.fault = [], [], 0, fault

    def command(self, args, **kwargs):
        self.calls.append(args)
        if args[0] == "aws":
            if args[1:3] == ["sts", "get-caller-identity"]:
                return json.dumps({"Account": ACCOUNT})
            assert args[1:3] == ["ecr", "describe-images"]
            return json.dumps({"imageDetails": [{"imageDigest": DIGEST, "imageTags": [SOURCE]}]})
        if args[0] == "kubectl":
            if args[1] == "config":
                return f"arn:aws:eks:us-east-1:{ACCOUNT}:cluster/adp-dev-eks-cluster"
            assert args[1:3] == ["-n", "adp-gateway"]
            if args[3] == "exec":
                assert args[-1] == observer.PROBE
                assert "SET TRANSACTION READ ONLY" in args[-1]
                self.probes.append(args[4])
                result = proof()
                if self.fault == "one_bad_pod" and args[4] == "pod/pod-1":
                    result["database_heads"] = ["001"]
                return json.dumps(result)
            assert args[3] == "get"
            if args[4] == "deployment/bedrockgateway":
                self.snapshots += 1
                current = copy.deepcopy(self.deployment)
                if self.fault == "rollout_race" and self.snapshots > 1:
                    current["metadata"]["generation"] += 1
                    current["status"]["observedGeneration"] += 1
                return json.dumps(current)
            return json.dumps(self.replicas if args[4] == "replicasets" else self.pods)
        assert "--verify-only" in args
        if args[1].endswith("sync-gateway-writers.py"):
            if self.fault == "writer_failed":
                raise observer.ObservationFailed("gateway_writers_failed")
            Path(args[args.index("--report") + 1]).write_text(json.dumps({
                "status": "verified", "image": IMAGE, "source_revision": SOURCE, "worker_trust": {"status": "verified"},
                "deployments": [1, 2], "pods": [1, 2], "expected_source_hashes": {"src/app.py": "e" * 64},
            }))
            return "{}"
        assert args[1].endswith("sync-gateway-engine.py")
        return json.dumps({"status": "verified", "image": "wrong" if self.fault == "engine_changed" else IMAGE})


@pytest.mark.parametrize("fault", [None, "one_bad_pod", "rollout_race", "writer_failed", "engine_changed"])
def test_observation_requires_all_real_readback_stages_and_stable_runtime(monkeypatch, fault):
    provider = Provider(fault)
    monkeypatch.setattr(observer, "command", provider.command)
    monkeypatch.setattr(observer, "expected_source", lambda *_: EXPECTED)
    args = SimpleNamespace(account=ACCOUNT, region="us-east-1", environment="dev", cluster="adp-dev-eks-cluster",
                           namespace="adp-gateway", runtime_revision=SOURCE, image_digest=DIGEST,
                           gateway_root=Path("/selected/modules/gateway"), profile_enabled="true", onboarding_enabled="true")
    if fault:
        with pytest.raises(observer.ObservationFailed):
            observer.observe(args)
    else:
        result = observer.observe(args)
        assert result["runtime_revision"] == SOURCE and result["image_digest"] == DIGEST
        assert set(provider.probes) == {"pod/pod-0", "pod/pod-1"}
        assert result["checks"] == [{"id": name, "outcome": "passed"} for name in observer.CHECKS]
        assert result["live_acceptance"] is False and result["cleanup"] == "not_required"


def test_workflow_uses_reviewed_source_and_read_only_collector_without_deployment():
    document = yaml.safe_load((observer.ROOT / ".github/workflows/gateway-runtime-qualification.yml").read_text())
    assert set(document.get("on", document.get(True))) == {"workflow_dispatch"}
    job = document["jobs"]["observe"]
    assert job["if"] == "github.ref == 'refs/heads/main'"
    steps = job["steps"]
    assert steps[0]["with"]["ref"] == "${{ inputs.observer_revision }}"
    scripts = "\n".join(step.get("run", "") for step in steps)
    assert "gateway_runtime_observation.py" in scripts
    assert "git merge-base --is-ancestor" in scripts and "cmp -s" in scripts
    assert all(command not in scripts for command in ("kubectl apply", "terraform apply", "update-function-code", "deploy.sh"))
    upload = next(step for step in steps if step.get("uses", "").startswith("actions/upload-artifact@"))
    assert upload["with"]["if-no-files-found"] == "error"
    assert upload["with"]["name"] == "gateway-runtime-observation-${{ github.run_id }}-${{ github.run_attempt }}"
    assert steps[-1]["if"] == "always()"
