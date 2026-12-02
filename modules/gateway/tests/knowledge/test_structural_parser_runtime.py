import base64
import json
from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src.knowledge import structural_parser_runtime as runtime

IMAGE = "registry.example/parser@sha256:" + "a" * 64


def selected():
    authority = SimpleNamespace(asset_id="asset", attempt_id="attempt", product_id="product", asset_type="repo")
    plan = {
        "attempt_id": "attempt",
        "source_revision": "b" * 40,
        "configuration_revision": 2,
        "binding_generation": 1,
        "configuration": {
            "engines": {"structure": "scip-v1"},
            "capabilities": {"structure": True, "impact": False},
            "limits": {"compute_seconds": 300},
        },
    }
    args = {
        "source_digest": "c" * 64,
        "archive_sha256": "d" * 64,
        "archive_bytes": 10240,
        "languages": ["python", "typescript"],
        "deadline_seconds": 300,
    }
    return authority, plan, args


def test_job_is_offline_credential_free_and_parser_cannot_write_input():
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    job = runtime.job_manifest(authority, value)
    assert job["spec"]["backoffLimit"] == 0
    assert job["spec"]["activeDeadlineSeconds"] == 300
    spec = job["spec"]["template"]["spec"]
    assert spec["automountServiceAccountToken"] is False
    assert spec["serviceAccountName"] == "isolated-parser"
    assert spec["nodeSelector"] == {"adp.io/product-parser": "isolated-v1"}
    assert not spec["hostNetwork"] and not spec["hostPID"] and not spec["hostIPC"]
    assert all(set(volume) == {"name", "emptyDir"} for volume in spec["volumes"])
    stage, parser = spec["initContainers"]
    assert stage["name"] == "stage" and parser["name"] == "parser"
    assert {mount["name"] for mount in parser["volumeMounts"] if mount["readOnly"]} == {"source", "input"}
    assert not {"stage", "export"}.intersection(mount["name"] for mount in parser["volumeMounts"])
    for container in [stage, parser, *spec["containers"]]:
        assert container["image"] == IMAGE
        assert not container.get("envFrom")
        assert container["securityContext"]["allowPrivilegeEscalation"] is False
        assert container["securityContext"]["capabilities"] == {"drop": ["ALL"]}


def test_parser_status_accepts_descriptor_after_database_key_reordering(monkeypatch):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    job = runtime.job_manifest(authority, value)
    job["metadata"]["uid"] = "job-uid"
    pod = {
        "metadata": {"ownerReferences": [{"uid": "job-uid", "kind": "Job", "controller": True}]},
        "spec": deepcopy(job["spec"]["template"]["spec"]),
        "status": {},
    }
    persisted = json.loads(json.dumps(value, sort_keys=True))
    kube = object.__new__(runtime.KubernetesParser)
    monkeypatch.setattr(kube, "request", lambda *a, **kw: (200, {"items": [pod]}))
    assert kube.pod(authority, persisted, job) == pod
    persisted["archive_bytes"] += 1
    with pytest.raises(HTTPException, match="container changed"):
        kube.pod(authority, persisted, job)


@pytest.mark.parametrize(
    "key,value",
    [
        ("deadline_seconds", 301),
        ("deadline_seconds", True),
        ("archive_bytes", 0),
        ("archive_bytes", runtime.MAX_BYTES + 1),
        ("languages", ["ruby"]),
        ("languages", ["python", "python"]),
        ("source_digest", "main"),
        ("command", "arbitrary"),
    ],
)
def test_request_cannot_select_authority_or_exceed_budget(key, value):
    authority, plan, args = selected()
    args[key] = value
    with pytest.raises(HTTPException):
        runtime.descriptor(authority, plan, args, IMAGE)


def test_unpinned_image_and_disabled_product_refused():
    authority, plan, args = selected()
    with pytest.raises(HTTPException):
        runtime.descriptor(authority, plan, args, "parser:latest")
    plan["configuration"]["capabilities"]["structure"] = False
    with pytest.raises(HTTPException):
        runtime.descriptor(authority, plan, args, IMAGE)


class FakeRuntime:
    def __init__(self, pod):
        self.value = pod
        self.calls = []

    def job(self, *args):
        return {"metadata": {"uid": "job-uid"}}

    def pod(self, *args):
        return self.value

    def execute(self, pod, container, command, payload=b""):
        self.calls.append((container, command, payload))
        return {"ok": True}


def test_no_output_while_parser_or_export_is_running_unready():
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    pod = {
        "status": {
            "initContainerStatuses": [{"name": "parser", "state": {"running": {}}}],
            "containerStatuses": [{"name": "export", "ready": False, "state": {"running": {"startedAt": "now"}}}],
        }
    }
    fake = FakeRuntime(pod)
    with pytest.raises(HTTPException, match="not ready"):
        runtime.transfer(fake, authority, value, "receipt", {}, expected_uid="job-uid")
    pod["status"]["initContainerStatuses"][0]["state"] = {"terminated": {"exitCode": 0}}
    with pytest.raises(HTTPException, match="not ready"):
        runtime.transfer(fake, authority, value, "receipt", {}, expected_uid="job-uid")
    pod["status"]["containerStatuses"][0]["ready"] = True
    assert runtime.transfer(fake, authority, value, "receipt", {}, expected_uid="job-uid") == {"ok": True}
    assert fake.calls == [("export", ["receipt"], b"")]


def test_stage_bytes_are_stdin_not_command_or_paths():
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    fake = FakeRuntime({"status": {}})
    source = b"$(cat /secrets); ../source"
    runtime.transfer(fake, authority, value, "stage", {"offset": 0, "data": base64.b64encode(source).decode()}, expected_uid="job-uid")
    assert fake.calls == [("stage", ["receive", "0", str(len(source))], source)]


def test_transfer_refuses_replacement_before_reading_pod_or_executing():
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    fake = FakeRuntime({"status": {}})
    with pytest.raises(HTTPException, match="replaced"):
        runtime.transfer(fake, authority, value, "status", {}, expected_uid="original-uid")
    assert not fake.calls


def test_kubernetes_omitted_false_fields_preserve_isolation(monkeypatch):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    job = runtime.job_manifest(authority, value)
    job["metadata"]["uid"] = "job-uid"
    pod = {
        "metadata": {"ownerReferences": [{"uid": "job-uid", "kind": "Job", "controller": True}]},
        "spec": deepcopy(job["spec"]["template"]["spec"]),
        "status": {},
    }
    for key in ("hostNetwork", "hostPID", "hostIPC"):
        del pod["spec"][key]
    for container in pod["spec"]["initContainers"] + pod["spec"]["containers"]:
        container["securityContext"].pop("privileged", None)
        for mount in container["volumeMounts"]:
            if not mount["readOnly"]:
                del mount["readOnly"]
    kube = object.__new__(runtime.KubernetesParser)
    monkeypatch.setattr(kube, "request", lambda *a, **kw: (200, {"items": [pod]}))
    assert kube.pod(authority, value, job) == pod


def test_deleted_job_is_never_recreated_during_reconciliation(monkeypatch):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    kube = object.__new__(runtime.KubernetesParser)
    calls = []

    def request(method, *args, **kwargs):
        calls.append(method)
        return 404, {}

    monkeypatch.setattr(kube, "request", request)
    with pytest.raises(HTTPException, match="new native attempt"):
        kube.job(authority, value)
    assert calls == ["GET"]


@pytest.mark.parametrize(
    "mutation", ["token", "image", "host", "volume", "extra-container", "env", "resource", "digest", "args", "lifecycle", "mount", "node"]
)
def test_runtime_readback_refuses_changed_isolation(monkeypatch, mutation):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    job = runtime.job_manifest(authority, value)
    job["metadata"]["uid"] = "job-uid"
    pod = {
        "metadata": {"ownerReferences": [{"uid": "job-uid", "kind": "Job", "controller": True}]},
        "spec": deepcopy(job["spec"]["template"]["spec"]),
        "status": {},
    }
    spec = pod["spec"]
    if mutation == "token":
        spec["automountServiceAccountToken"] = True
    elif mutation == "image":
        spec["initContainers"][1]["image"] = "parser:latest"
    elif mutation == "host":
        spec["hostNetwork"] = True
    elif mutation == "volume":
        spec["volumes"][0] = {"name": "stage", "hostPath": {"path": "/"}}
    elif mutation == "extra-container":
        spec["containers"].append(deepcopy(spec["containers"][0]))
    elif mutation == "env":
        spec["initContainers"][1]["envFrom"] = [{"secretRef": {"name": "secret"}}]
    elif mutation == "resource":
        spec["initContainers"][1]["resources"]["limits"]["cpu"] = "20"
    elif mutation == "digest":
        pod["status"] = {"initContainerStatuses": [{"state": {"terminated": {"exitCode": 0}}, "imageID": "wrong"}]}
    elif mutation == "args":
        spec["initContainers"][0]["args"] = ["unreviewed"]
    elif mutation == "lifecycle":
        spec["containers"][0]["lifecycle"] = {"postStart": {"exec": {"command": ["unreviewed"]}}}
    elif mutation == "mount":
        spec["initContainers"][1]["volumeMounts"][0]["readOnly"] = False
    elif mutation == "node":
        spec["nodeSelector"] = {}
    kube = object.__new__(runtime.KubernetesParser)
    monkeypatch.setattr(kube, "request", lambda *a, **kw: (200, {"items": [pod]}))
    with pytest.raises(HTTPException):
        kube.pod(authority, value, job)


@pytest.mark.parametrize(
    "configured,requested,allowed",
    [(300, 900, False), (1200, 900, True), (3600, 3600, True), (3600, 3601, False), (7200, 7200, True), (7200, 7201, False), (9000, 7201, False)],
)
def test_long_parser_deadline_requires_product_budget(configured, requested, allowed):
    authority, plan, args = selected()
    plan["configuration"]["limits"]["compute_seconds"] = configured
    args["deadline_seconds"] = requested
    if allowed:
        descriptor = runtime.descriptor(authority, plan, args, IMAGE)
        assert runtime.job_manifest(authority, descriptor)["spec"]["activeDeadlineSeconds"] == requested
    else:
        with pytest.raises(HTTPException):
            runtime.descriptor(authority, plan, args, IMAGE)


@pytest.mark.parametrize("changed_uid,permanent", [(False, False), (True, False), (False, True)])
def test_uncertain_stage_retries_only_same_job_and_exact_bytes(changed_uid, permanent):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)
    source = b"immutable source bytes"

    class Transport(FakeRuntime):
        def job(self, *args):
            return {"metadata": {"uid": "replacement" if changed_uid and self.calls else "job-uid"}}

        def execute(self, pod, container, command, payload=b""):
            super().execute(pod, container, command, payload)
            if len(self.calls) == 1 or permanent:
                raise TimeoutError("lost handshake or reply")
            return {"offset": len(payload)}

    fake = Transport({"status": {}})
    arguments = {"offset": 0, "data": base64.b64encode(source).decode()}
    if changed_uid:
        with pytest.raises(HTTPException, match="replaced"):
            runtime.transfer(fake, authority, value, "stage", arguments, expected_uid="job-uid")
        assert len(fake.calls) == 1
    elif permanent:
        with pytest.raises(TimeoutError):
            runtime.transfer(fake, authority, value, "stage", arguments, expected_uid="job-uid")
        assert len(fake.calls) == 2
    else:
        assert runtime.transfer(fake, authority, value, "stage", arguments, expected_uid="job-uid") == {"offset": len(source)}
        assert fake.calls == [("stage", ["receive", "0", str(len(source))], source)] * 2


@pytest.mark.parametrize(
    "operation,error", [("finalize", TimeoutError()), ("stage", HTTPException(403, "refused")), ("stage", ValueError("malformed"))]
)
def test_finalization_and_refusals_are_never_replayed(operation, error):
    authority, plan, args = selected()
    value = runtime.descriptor(authority, plan, args, IMAGE)

    class Transport(FakeRuntime):
        def execute(self, *args):
            super().execute(*args)
            raise error

    fake = Transport({"status": {}})
    arguments = {"offset": 0, "data": base64.b64encode(b"source").decode()} if operation == "stage" else {}
    with pytest.raises(type(error)):
        runtime.transfer(fake, authority, value, operation, arguments, expected_uid="job-uid")
    assert len(fake.calls) == 1


def test_output_capacity_does_not_expand_source_admission():
    authority, plan, args = selected()
    args["archive_bytes"] = 512 * 1024 * 1024
    value = runtime.descriptor(authority, plan, args, IMAGE)
    assert value["manifest"]["resource_limits"]["output_bytes_max"] == 1024 * 1024 * 1024
    volumes = {v["name"]: v["emptyDir"]["sizeLimit"] for v in runtime.job_manifest(authority, value)["spec"]["template"]["spec"]["volumes"]}
    assert volumes["source"] == volumes["stage"] == "512Mi"
    assert volumes["output"] == "1Gi" and volumes["export"] == "1025Mi"
    args["archive_bytes"] += 1
    with pytest.raises(HTTPException):
        runtime.descriptor(authority, plan, args, IMAGE)
