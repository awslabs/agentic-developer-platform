"""Exercise saved plans, Kubernetes compare-and-swap and the native S3 lock."""

import copy
import hashlib
import json
from types import SimpleNamespace

import pytest

from installation.config import LABEL, Refusal, digest, image
from installation.lifecycle_worker import expected_binding
from installation.runner import Installer
from installation.runtime_maintenance import (
    TARGETS,
    apply,
    observe,
    payload,
    plan,
    reviewed,
)


class Server:
    def __init__(self, installer, values):
        self.installer = installer
        self.values = {
            target: copy.deepcopy(v) for target, v in zip(TARGETS, values, strict=True)
        }
        self.lock = False
        self.patches = []
        self.worker_jobs = []
        self.worker_pods = []
        self.api_dispatch = "false"
        self.race = None
        self.lose_reply = False
        self.bad_image_id = False
        self.reported_digests = {}
        self.qualified_digests = {}
        self.unowned_pods = []

    def pods(self):
        deployment = self.values[TARGETS[0]]
        pod = copy.deepcopy(deployment["spec"]["template"])
        pod["metadata"]["ownerReferences"] = [
            {"kind": "ReplicaSet", "uid": "owned-replica", "controller": True}
        ]
        primary = pod["spec"]["containers"][0]
        for v in primary["env"]:
            if v["name"] == "SUPERPLANE_OPERATION_DISPATCH_ENABLED":
                v["value"] = self.api_dispatch
        pod["status"] = {
            "phase": "Running",
            "containerStatuses": [
                {
                    "name": c["name"],
                    "ready": True,
                    "imageID": self.reported_digests.get(c["image"], c["image"])
                    if not self.bad_image_id
                    else "wrong@sha256:" + "0" * 64,
                }
                for c in pod["spec"]["containers"]
            ],
        }
        return [pod, *self.unowned_pods]

    def call(self, args, *, data=None, **kwargs):
        if args[0] == "aws":
            if "put-object" in args:
                assert "--if-none-match" in args and not self.lock
                self.lock = True
                result = {"ETag": '"native-lock"'}
            elif "delete-object" in args:
                assert "--if-match" in args and self.lock
                self.lock = False
                result = {}
            else:
                raise AssertionError(args)
        else:
            command = args[4:]
            verb = command[0]
            if verb == "get":
                kind = command[1]
                if kind == "replicasets":
                    result = {
                        "items": [
                            {
                                "metadata": {
                                    "uid": "owned-replica",
                                    "ownerReferences": [
                                        {
                                            "kind": "Deployment",
                                            "uid": self.values[TARGETS[0]]["metadata"][
                                                "uid"
                                            ],
                                            "controller": True,
                                        }
                                    ],
                                }
                            }
                        ]
                    }
                elif kind in {"jobs", "pods"}:
                    selector = command[command.index("-l") + 1]
                    result = {
                        "items": self.pods()
                        if selector != "scaledjob.keda.sh/name=superplane-paid-worker"
                        else self.worker_jobs
                        if kind == "jobs"
                        else self.worker_pods
                    }
                else:
                    result = self.values[(kind, command[2])]
            elif verb == "patch":
                assert self.lock
                assert "--force-conflicts" not in command
                key = (command[1], command[2])
                value = self.values[key]
                if self.race:
                    if self.race == "uid":
                        value["metadata"]["uid"] = "replacement-object"
                    elif self.race == "owner":
                        value["metadata"]["labels"][LABEL] = "foreign"
                    else:
                        value["metadata"]["resourceVersion"] = "concurrent-update"
                    self.race = None
                updated = copy.deepcopy(value)
                for operation in json.loads(data):
                    parts = [
                        p.replace("~1", "/").replace("~0", "~")
                        for p in operation["path"].split("/")[1:]
                    ]
                    parent = updated
                    for part in parts[:-1]:
                        parent = (
                            parent[int(part)]
                            if isinstance(parent, list)
                            else parent[part]
                        )
                    keypart = int(parts[-1]) if isinstance(parent, list) else parts[-1]
                    if operation["op"] == "test":
                        if parent[keypart] != operation["value"]:
                            raise Refusal("Kubernetes JSON Patch test refused")
                    else:
                        assert operation["op"] == "replace"
                        parent[keypart] = operation["value"]
                updated["metadata"]["resourceVersion"] = str(
                    int(value["metadata"]["resourceVersion"]) + 1
                )
                self.values[key] = updated
                self.patches.append(json.loads(data))
                result = updated
                if self.lose_reply:
                    self.lose_reply = False
                    raise Refusal("Patch response lost")
            elif verb == "rollout":
                result = {}
            else:
                raise AssertionError(args)
        return SimpleNamespace(stdout=json.dumps(result), stderr="", returncode=0)


@pytest.fixture
def maintenance(environment, release, tmp_path, monkeypatch):
    installer = Installer(environment, release, tmp_path)
    installer.verify_deployment_identity = lambda: {
        "Account": environment["account_id"]
    }
    installer.env["api_adapters"] = {
        "dispatcher": {"role_arn": "arn:aws:iam::879318057152:role/producer"}
    }
    installer.env["paid_worker"] = {
        "role_arn": "arn:aws:iam::879318057152:role/worker",
        "operation_schema": "superplane_jobs",
        "queue_arn": "arn:aws:sqs:us-east-1:879318057152:original-queue",
    }
    release["images"]["superplane-paid-worker"] = "sha256:" + "b" * 64
    release["image_sources"]["superplane-paid-worker"] = {
        **release["image_sources"]["superplane-api"],
        "repository": "adp-superplane-paid-worker",
    }
    installer.release = digest(release)
    installer.receipt["release_id"] = installer.release
    api = copy.deepcopy(
        next(
            d
            for d in installer.docs
            if d["kind"] == "Deployment" and d["metadata"]["name"] == "superplane-api"
        )
    )
    primary = api["spec"]["template"]["spec"]["containers"][0]
    primary["image"] = "example.test/api@sha256:" + "c" * 64
    primary["env"].append(
        {"name": "SUPERPLANE_OPERATION_DISPATCH_ENABLED", "value": "false"}
    )
    transport = {
        "name": "recovery-transport",
        "image": "example.test/transport@sha256:" + "d" * 64,
        "command": ["python", "-m", "uvicorn", "app.recovery_transport:app"],
        "volumeMounts": [
            {"name": "recovery-tls", "mountPath": "/recovery-tls", "readOnly": True}
        ],
    }
    api["spec"]["template"]["spec"]["containers"].append(transport)
    api["spec"]["template"]["spec"]["volumes"] = [
        {"name": "recovery-tls", "secret": {"secretName": "original-tls"}}
    ]
    worker = {
        "apiVersion": "keda.sh/v1alpha1",
        "kind": "ScaledJob",
        "metadata": {
            "name": "superplane-paid-worker",
            "annotations": {"autoscaling.keda.sh/paused": "true"},
        },
        "spec": {
            "maxReplicaCount": 1,
            "jobTargetRef": {
                "template": {
                    "spec": {
                        "containers": [
                            {
                                "name": "paid-worker",
                                "image": "example.test/worker@sha256:" + "e" * 64,
                            }
                        ],
                        "volumes": [
                            {
                                "name": "original-state",
                                "persistentVolumeClaim": {
                                    "claimName": "original-state"
                                },
                            }
                        ],
                    }
                }
            },
        },
    }
    binding = {
        "apiVersion": "v1",
        "kind": "ConfigMap",
        "metadata": {"name": "superplane-paid-worker-binding"},
        "data": {
            "binding.json": json.dumps(
                dict(
                    expected_binding(installer.env, release),
                    worker_image_digest="sha256:" + "e" * 64,
                )
            ),
            "unrelated": "preserve-exact-bytes",
        },
    }
    values = [api, worker, binding]
    for i, value in enumerate(values):
        value["metadata"].update(
            uid=f"original-{i}",
            resourceVersion="10",
            namespace=environment["namespace"],
        )
        value["metadata"].setdefault("labels", {})[LABEL] = installer.owner
    server = Server(installer, values)
    installer.commands = server
    monkeypatch.setattr(
        "installation.runtime_maintenance.runtime_digests",
        lambda i, ref: server.qualified_digests.get(ref, [ref.rsplit("@", 1)[1]]),
    )
    return installer, server, values


@pytest.mark.parametrize("mode", ["preserve", "matched-api"])
def test_bounded_maintenance_preserves_tls_state_and_native_history(maintenance, mode):
    installer, server, values = maintenance
    before = copy.deepcopy(values)
    value = plan(installer, values, mode, "f" * 64 if mode == "matched-api" else None)
    receipt = apply(installer, value, digest(value))
    assert not server.lock and "remote_lock" not in receipt
    assert receipt["completed"] == []  # No invented migration/bootstrap history.
    assert receipt["status"] == "runtime-maintenance-complete"
    assert len(server.patches) == 3
    assert [payload(server.values[t]) for t in TARGETS] == value["after"]
    assert values == before
    pod = value["after"][0]["spec"]["template"]["spec"]
    oldpod = value["before"][0]["spec"]["template"]["spec"]
    assert pod["volumes"] == oldpod["volumes"]
    sidecar = copy.deepcopy(pod["containers"][1])
    if mode == "matched-api":
        assert sidecar["image"] == image(installer.lock, "superplane-api")
        sidecar["image"] = oldpod["containers"][1]["image"]
    assert sidecar == oldpod["containers"][1]
    assert (
        value["after"][1]["spec"]["jobTargetRef"]["template"]["spec"]["volumes"]
        == before[1]["spec"]["jobTargetRef"]["template"]["spec"]["volumes"]
    )
    assert value["after"][2]["data"]["unrelated"] == "preserve-exact-bytes"
    apply(installer, value, digest(value))
    assert len(server.patches) == 3  # Already-observed desired state is not replayed.


@pytest.mark.parametrize(
    "fault",
    [
        "plan",
        "tamper",
        "owner",
        "uid",
        "spec",
        "binding",
        "dispatch",
        "keda",
        "job",
        "pod",
        "actual-dispatch",
    ],
)
def test_refuses_drift_and_nonquiescent_runtime_before_writes(maintenance, fault):
    installer, server, values = maintenance
    value = plan(installer, values)
    approved = digest(value)
    api, worker, binding = [server.values[t] for t in TARGETS]
    if fault == "plan":
        approved = "0" * 64
    elif fault == "tamper":
        value["after"][0]["spec"]["replicas"] = 8
        approved = digest(value)
    elif fault == "owner":
        worker["metadata"]["labels"][LABEL] = "foreign"
    elif fault == "uid":
        worker["metadata"]["uid"] = "replacement"
    elif fault == "spec":
        api["spec"]["template"]["spec"]["volumes"][0]["secret"]["secretName"] = (
            "different-tls"
        )
    elif fault == "binding":
        binding["data"]["unrelated"] = "changed"
    elif fault == "dispatch":
        api["spec"]["template"]["spec"]["containers"][0]["env"][-1]["value"] = "true"
    elif fault == "keda":
        worker["metadata"]["annotations"]["autoscaling.keda.sh/paused"] = "false"
    elif fault == "job":
        server.worker_jobs = [{"status": {}}]  # Pending, not merely active>0.
    elif fault == "pod":
        server.worker_pods = [{"status": {"phase": "Running"}}]
    else:
        server.api_dispatch = "true"
    with pytest.raises(Refusal):
        apply(installer, value, approved)
    assert server.patches == []


@pytest.mark.parametrize("race", ["uid", "resourceVersion", "owner"])
def test_atomic_patch_refuses_identity_race_and_retains_native_lock(maintenance, race):
    installer, server, values = maintenance
    value = plan(installer, values)
    server.race = race
    with pytest.raises(Refusal, match="JSON Patch test"):
        apply(installer, value, digest(value))
    assert not server.patches
    assert server.lock and installer.receipt["status"] == "recovery-required"
    assert (
        installer.receipt["runtime_maintenance"]["objects"]["superplane-paid-worker"][
            "state"
        ]
        == "write-pending"
    )


def test_lost_reply_observes_actual_partial_state_without_replay_or_false_completion(
    maintenance,
):
    installer, server, values = maintenance
    value = plan(installer, values)
    server.lose_reply = True
    with pytest.raises(Refusal, match="response lost"):
        apply(installer, value, digest(value))
    assert len(server.patches) == 1 and server.lock
    _, states = observe(installer, value)
    assert states == ["previous", "desired", "previous"]
    assert installer.receipt["status"] == "recovery-required"
    with pytest.raises(Refusal, match="Recover the retained"):
        apply(installer, value, digest(value))
    # Simulate the separately confirmed native lock-recovery step. The next
    # maintenance run must observe the first write, never send it a second time.
    installer.release_lock(installer.receipt["remote_lock"])
    apply(installer, value, digest(value))
    assert len(server.patches) == 3 and not server.lock
    assert (
        installer.receipt["runtime_maintenance"]["objects"]["superplane-paid-worker"][
            "state"
        ]
        == "observed-desired"
    )


def test_wrong_actual_image_keeps_paused_runtime_and_failure_receipt(maintenance):
    installer, server, values = maintenance
    value = plan(installer, values)
    server.bad_image_id = True
    with pytest.raises(Refusal, match="Actual API or transport"):
        apply(installer, value, digest(value))
    assert server.lock and installer.receipt["status"] == "recovery-required"
    assert observe(installer, value)[1] == ["desired"] * 3


def test_binding_identity_and_transport_qualification_are_closed_inputs(maintenance):
    installer, _, values = maintenance
    with pytest.raises(Refusal, match="qualification"):
        plan(installer, values, "matched-api")
    value = plan(installer, values)
    installer.lock["source_revision"] = "9" * 40
    with pytest.raises(Refusal):
        reviewed(installer, value, digest(value))
    data = json.loads(values[2]["data"]["binding.json"])
    data["worker_registry_id"] = "another-worker"
    values[2]["data"]["binding.json"] = json.dumps(data)
    with pytest.raises(Refusal, match="binding differs"):
        plan(installer, values)


def test_qualified_index_platform_is_accepted_but_other_runtime_digest_refuses(
    maintenance,
):
    installer, server, values = maintenance
    reference = image(installer.lock, "superplane-api")
    platform = "sha256:" + "7" * 64
    server.qualified_digests[reference] = [reference.rsplit("@", 1)[1], platform]
    server.reported_digests[reference] = reference.split("@")[0] + "@" + platform
    value = plan(installer, values)
    apply(installer, value, digest(value))
    server.reported_digests[reference] = reference.split("@")[0] + "@sha256:" + "8" * 64
    with pytest.raises(Refusal, match="Actual API or transport"):
        apply(installer, value, digest(value))


@pytest.mark.parametrize("state", ["terminal", "unready", "ready", "unknown"])
def test_service_selector_pods_require_real_owner_or_proven_nonserving_state(
    maintenance, state
):
    installer, server, values = maintenance
    server.unowned_pods = [
        {
            "metadata": {
                "ownerReferences": [
                    {"kind": "ReplicaSet", "uid": "foreign", "controller": True}
                ]
            },
            "status": {
                "phase": "Succeeded" if state == "terminal" else "Running",
                "conditions": []
                if state == "unknown"
                else [
                    {
                        "type": "Ready",
                        "status": "False" if state == "unready" else "True",
                    }
                ],
            },
        }
    ]
    value = plan(installer, values)
    if state in {"ready", "unknown"}:
        with pytest.raises(Refusal, match="foreign owner"):
            apply(installer, value, digest(value))
        assert not server.patches
    else:
        apply(installer, value, digest(value))


@pytest.mark.parametrize("fault", [None, "hash", "arm64", "duplicate", "child"])
def test_manifest_platform_mapping_is_bound_to_exact_registry_bytes(fault):
    from installation.runtime_maintenance import runtime_digests

    manifest = {
        "schemaVersion": 2,
        "mediaType": "application/vnd.oci.image.manifest.v1+json",
        "config": {"digest": "sha256:" + "0" * 64},
        "layers": [],
    }
    child = json.dumps(manifest)
    child_digest = "sha256:" + hashlib.sha256(child.encode()).hexdigest()
    descriptor = {
        "mediaType": manifest["mediaType"],
        "digest": child_digest,
        "platform": {
            "os": "linux",
            "architecture": "arm64" if fault == "arm64" else "amd64",
        },
    }
    index = json.dumps(
        {
            "schemaVersion": 2,
            "mediaType": "application/vnd.oci.image.index.v1+json",
            "manifests": [descriptor] * (2 if fault == "duplicate" else 1),
        }
    )
    index_digest = "sha256:" + hashlib.sha256(index.encode()).hexdigest()
    blobs = {index_digest: index, child_digest: child}
    if fault == "hash":
        blobs[index_digest] += " "
    if fault == "child":
        blobs[child_digest] += " "
    installer = SimpleNamespace(
        env={"account_id": "879318057152", "region": "us-east-1"},
        json=lambda value: value,
    )
    installer.aws = lambda *args: {
        "images": [{"imageManifest": blobs[args[-1].split("=", 1)[1]]}]
    }
    reference = (
        "879318057152.dkr.ecr.us-east-1.amazonaws.com/adp-superplane-api@"
        + index_digest
    )
    if fault:
        with pytest.raises(Refusal):
            runtime_digests(installer, reference)
    else:
        assert runtime_digests(installer, reference) == sorted(
            [index_digest, child_digest]
        )


def test_cli_plan_observe_and_apply_keep_the_saved_plan_and_truthful_receipt_separate(
    maintenance, monkeypatch, tmp_path
):
    from installation import runtime_maintenance as command

    installer, server, _ = maintenance
    env_path, lock_path = tmp_path / "environment.json", tmp_path / "release.json"
    env_path.write_text(json.dumps(installer.env))
    lock_path.write_text(json.dumps(installer.lock))
    monkeypatch.setattr(command, "Installer", lambda *args: installer)
    monkeypatch.setattr(command, "validate", lambda *args, **kwargs: None)
    installer.target = lambda **kwargs: None
    args = [
        "--environment",
        str(env_path),
        "--release-lock",
        str(lock_path),
        "--output",
        str(tmp_path),
    ]
    assert command.main([*args, "--plan"]) == 0
    path = tmp_path / "maintenance-plan.json"
    original = path.read_bytes()
    approved = digest(json.loads(original))
    assert not server.patches and not server.lock
    assert command.main([*args, "--plan"]) == 2
    assert path.read_bytes() == original
    assert command.main([*args, "--apply", "--approved-plan-sha256", "0" * 64]) == 2
    assert not server.patches
    assert command.main([*args, "--observe", "--approved-plan-sha256", approved]) == 0
    assert installer.receipt["status"] == "planned" and not server.lock
    assert command.main([*args, "--apply", "--approved-plan-sha256", approved]) == 0
    assert len(server.patches) == 3 and path.read_bytes() == original
    receipt = json.loads(installer.receipt_path.read_text())
    assert (
        receipt["status"] == "runtime-maintenance-complete"
        and receipt["completed"] == []
    )
    assert not receipt.get("remote_lock") and not receipt.get("lock_attempt")


def test_rollout_waits_for_owned_terminating_pod_without_reapplying(
    maintenance, monkeypatch
):
    from installation import runtime_maintenance as command

    installer, server, values = maintenance
    value = plan(installer, values)
    apply(installer, value, digest(value))
    current = server.pods()
    old = copy.deepcopy(current[0])
    old["metadata"]["deletionTimestamp"] = "2026-10-26T00:00:00Z"
    sequence = iter([[old, *current], current])
    monkeypatch.setattr(command, "api_pods", lambda *args: next(sequence))
    monkeypatch.setattr(command.time, "sleep", lambda _: None)
    command.verify_rollout(installer, value)
    assert len(server.patches) == 3
