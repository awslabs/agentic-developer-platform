"""Real grouped workload calls retain UIDs and fence cleanup against replacement."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
import importlib.util
from pathlib import Path

import pytest
from test_grouped_serving import child, compose as rendered

SOURCE = (
    Path(__file__).resolve().parents[2]
    / "agent/skills/skypilot/scripts/grouped_serving.py"
)
spec = importlib.util.spec_from_file_location("grouped_serving_helper", SOURCE)
helper = importlib.util.module_from_spec(spec)
spec.loader.exec_module(helper)


@pytest.mark.parametrize(
    "expected,actual",
    [
        ("4000m", "4"),
        ("1000m", "1"),
        ("500m", "0.5"),
        ("1Gi", "1024Mi"),
        ("1G", "1000000000"),
        ("1e3", "1k"),
    ],
)
def test_resource_quantities_allow_api_canonicalization(expected, actual):
    def pod(value):
        return {
            "containers": [
                {"resources": {"requests": {"cpu": value}, "limits": {"cpu": value}}}
            ]
        }

    assert helper.matches(pod(actual), pod(expected))


@pytest.mark.parametrize("actual", ["5", "4001m", "4Gi", "NaN", "Infinity", True, None])
def test_changed_or_invalid_resources_still_refused(actual):
    expected = {"resources": {"requests": {"cpu": "4000m"}}}
    assert not helper.matches({"resources": {"requests": {"cpu": actual}}}, expected)


def test_quantity_equivalence_does_not_relax_model_arguments():
    assert not helper.matches({"args": ["4"]}, {"args": ["4000m"]})
    assert not helper.matches(
        {"env": [{"name": "MODEL", "value": "4"}]},
        {"env": [{"name": "MODEL", "value": "4000m"}]},
    )


def compose(children):
    return {
        **rendered(children),
        "authorization_current": True,
        "deadline_utc": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
    }


@pytest.mark.parametrize("fault", ["expired", "unauthorized", "missing", "naive"])
def test_apply_requires_current_authorization_and_unexpired_deadline(fault):
    value = compose([child(1)])
    if fault == "expired":
        value["deadline_utc"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif fault == "unauthorized":
        value["authorization_current"] = False
    elif fault == "missing":
        value.pop("authorization_current")
    else:
        value["deadline_utc"] = "2099-01-01T00:00:00"
    api = Kubernetes()
    with pytest.raises(ValueError, match="authorized workload|deadline expired"):
        helper.apply(value, None, api, lambda r: None)
    assert not api.posts


class Kubernetes:
    def __init__(self):
        self.objects = {}
        self.deletes = []
        self.posts = 0

    def __call__(self, method, path, body=None):
        if method == "POST":
            name = path + "/" + body["metadata"]["name"]
            if name in self.objects:
                return 409, {}
            self.posts += 1
            result = deepcopy(body)
            result["metadata"]["uid"] = f"uid-{self.posts}"
            self.objects[name] = result
            return 201, deepcopy(result)
        if method == "DELETE":
            self.deletes.append((path, body))
            if self.objects[path]["metadata"]["uid"] != body["preconditions"]["uid"]:
                return 409, {}
            del self.objects[path]
            return 200, {}
        return (
            (200, deepcopy(self.objects[path])) if path in self.objects else (404, {})
        )


def test_add_child_preserves_original_resources_and_cleanup_uses_uid_preconditions():
    api, saved = Kubernetes(), []
    receipt = helper.apply(
        compose([child(1)]), None, api, lambda r: saved.append(deepcopy(r))
    )
    original = deepcopy(receipt["objects"])
    receipt = helper.apply(
        compose([child(1), child(2)]), receipt, api, lambda r: saved.append(deepcopy(r))
    )
    assert api.posts == 3
    assert receipt["objects"][:2] == original
    assert helper.cleanup(receipt, api, lambda r: None)["objects_absent"]
    assert "/services/" in api.deletes[0][0]
    assert all(
        body["preconditions"]["uid"] and body["propagationPolicy"] == "Foreground"
        for _, body in api.deletes
    )
    assert not api.objects


def test_same_name_replacement_is_not_deleted():
    api = Kubernetes()
    receipt = helper.apply(compose([child(1)]), None, api, lambda r: None)
    service = next(k for k in api.objects if "/services/" in k)
    api.objects[service]["metadata"]["uid"] = "replacement"
    with pytest.raises(ValueError, match="UID changed"):
        helper.cleanup(receipt, api, lambda r: None)
    assert not api.deletes


def test_lost_create_response_preserves_intent_and_does_not_adopt_or_duplicate():
    saved = []

    def uncertain(method, path, body=None):
        return 503, {}

    with pytest.raises(ValueError, match="not confirmed"):
        helper.apply(
            compose([child(1)]), None, uncertain, lambda r: saved.append(deepcopy(r))
        )
    assert saved[-1]["objects"][0]["uid"] is None
    api = Kubernetes()
    with pytest.raises(ValueError, match="uncertain"):
        helper.apply(compose([child(1)]), saved[-1], api, lambda r: None)
    assert api.posts == 0


def test_unreceipted_existing_service_is_not_adopted():
    api = Kubernetes()
    value = compose([child(1)])
    helper.apply(value, None, api, lambda r: None)
    with pytest.raises(ValueError, match="not confirmed"):
        helper.apply(value, None, api, lambda r: None)
    assert api.posts == 2


def test_confirmed_local_uid_is_republished_after_lost_parent_receipt_write():
    api = Kubernetes()
    value = compose([child(1)])
    receipt = helper.apply(value, None, api, lambda r: None)
    published = []
    helper.apply(value, receipt, api, lambda r: published.append(deepcopy(r)))
    assert api.posts == 2
    assert len(published) == 2
    assert all(e["uid"] for e in published[-1]["objects"])


def status_fixture(replicas=1):
    api = Kubernetes()
    allocation = child(1)
    allocation["workload"][0]["spec"]["replicas"] = replicas
    value = compose([allocation])
    receipt = helper.apply(value, None, api, lambda r: None)
    deployment = next(o for o in api.objects.values() if o["kind"] == "Deployment")
    owner = {
        "kind": "Deployment",
        "name": deployment["metadata"]["name"],
        "uid": deployment["metadata"]["uid"],
        "controller": True,
    }
    rs = {"metadata": {"uid": "rs-uid", "ownerReferences": [owner]}}
    pod = {
        "metadata": {
            "name": "pod",
            "uid": "pod-uid",
            "ownerReferences": [
                {
                    "kind": "ReplicaSet",
                    "name": "rs",
                    "uid": "rs-uid",
                    "controller": True,
                }
            ],
        },
        "spec": {
            **deepcopy(deployment["spec"]["template"]["spec"]),
            "nodeName": "node",
        },
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }
    node = {
        "metadata": {
            "uid": "node-uid",
            "labels": {"superplane.ai/capacity": child(1)["cluster_name"]},
        },
        "spec": {"providerID": "original-provider-id"},
        "status": {"conditions": [{"type": "Ready", "status": "True"}]},
    }

    def request(method, path, body=None):
        if "/pods?" in path:
            return 200, {"items": [pod]}
        if "/replicasets/" in path:
            return 200, rs
        if path == "/api/v1/nodes/node":
            return 200, node
        return api(method, path, body)

    return value, receipt, request, pod, node, rs


def test_status_counts_original_ready_nodes_and_rejects_changed_workloads():
    value, receipt, request, pod, node, rs = status_fixture()
    nodes = [{"name": "node", "uid": "node-uid", "provider_id": "original-provider-id"}]
    assert helper.observe(receipt, nodes, request, value)["distinct_ready_nodes"] == 1
    pod["spec"]["containers"][0]["args"] = ["--model", "foreign/model"]
    with pytest.raises(ValueError, match="approved child workload"):
        helper.observe(receipt, nodes, request, value)


@pytest.mark.parametrize(
    "fault", [None, "wildcard", "duration", "duplicate", "missing", "args"]
)
def test_status_handles_admission_tolerations_without_relaxing_workload(fault):
    value, receipt, request, pod, node, rs = status_fixture()
    nodes = [{"name": "node", "uid": "node-uid", "provider_id": "original-provider-id"}]
    pod["spec"].setdefault("tolerations", []).extend(
        [
            {
                "key": "node.kubernetes.io/not-ready",
                "operator": "Exists",
                "effect": "NoExecute",
                "tolerationSeconds": 300,
            },
            {
                "key": "node.kubernetes.io/unreachable",
                "operator": "Exists",
                "effect": "NoExecute",
                "tolerationSeconds": 300,
            },
            {"key": "nvidia.com/gpu", "operator": "Exists", "effect": "NoSchedule"},
        ]
    )
    if fault == "wildcard":
        pod["spec"]["tolerations"].append({"operator": "Exists"})
    elif fault == "duration":
        pod["spec"]["tolerations"][-3]["tolerationSeconds"] = 9999
    elif fault == "duplicate":
        pod["spec"]["tolerations"].append(deepcopy(pod["spec"]["tolerations"][-1]))
    elif fault == "missing":
        pod["spec"]["tolerations"].pop(0)
    elif fault == "args":
        pod["spec"]["containers"][0]["args"] = ["--model", "foreign/model"]
    if fault:
        with pytest.raises(ValueError, match="approved child workload"):
            helper.observe(receipt, nodes, request, value)
    else:
        assert helper.observe(receipt, nodes, request, value)["ready_replicas"] == 1


def test_status_accepts_multiple_approved_replicas_on_one_original_node():
    value, receipt, request, pod, node, rs = status_fixture(replicas=8)
    pods = []
    for i in range(8):
        item = deepcopy(pod)
        item["metadata"].update(name=f"pod-{i}", uid=f"pod-uid-{i}")
        pods.append(item)

    def packed(method, path, body=None):
        if "/pods?" in path:
            return 200, {"items": pods}
        return request(method, path, body)

    nodes = [{"name": "node", "uid": "node-uid", "provider_id": "original-provider-id"}]
    status = helper.observe(receipt, nodes, packed, value)
    assert status["ready_replicas"] == 8
    assert status["distinct_ready_nodes"] == 1
    node["metadata"]["uid"] = "replacement"
    with pytest.raises(ValueError, match="Original node UID/provider changed"):
        helper.observe(receipt, nodes, packed, value)


def test_management_status_reads_live_node_from_original_execution(monkeypatch):
    import json
    from types import SimpleNamespace

    value, receipt, request, pod, node, rs = status_fixture()
    node["metadata"]["name"] = "node"
    nodes = [{"name": "node", "uid": "node-uid", "provider_id": "original-provider-id"}]
    original = {
        "deployment_id": "child",
        "operation_id": "original",
        "cluster_name": "capacity",
        "management_namespace": True,
        "target": receipt["target"],
        "nodes": nodes,
    }
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(
            returncode=0, stdout=json.dumps({**original, "node_observations": [node]})
        )

    monkeypatch.setattr(helper.subprocess, "run", run)

    def namespace(method, path, body=None):
        assert not path.startswith("/api/v1/nodes")
        return request(method, path, body)

    shared = helper.management_node_request(namespace, [original], receipt)
    assert helper.observe(receipt, nodes, shared, value)["distinct_ready_nodes"] == 1
    assert calls and "execution" in calls[0] and "child" in calls[0]
    node["metadata"]["uid"] = "replacement"
    with pytest.raises(ValueError, match="Original node UID/provider changed"):
        helper.observe(receipt, nodes, shared, value)


def test_loading_pods_still_refresh_every_child_execution(monkeypatch):
    import json
    from types import SimpleNamespace

    value, receipt, request, pod, node, rs = status_fixture()
    pod["status"]["conditions"] = [{"type": "Ready", "status": "False"}]
    originals = [
        {
            "deployment_id": f"child-{i}",
            "operation_id": f"original-{i}",
            "cluster_name": f"capacity-{i}",
            "management_namespace": True,
            "target": receipt["target"],
            "nodes": [],
        }
        for i in range(2)
    ]
    calls = []

    def run(command, **kwargs):
        ident = command[command.index("--id") + 1]
        calls.append(ident)
        assert "--action" not in command
        original = next(v for v in originals if v["deployment_id"] == ident)
        return SimpleNamespace(returncode=0, stdout=json.dumps(original))

    monkeypatch.setattr(helper.subprocess, "run", run)
    shared = helper.management_node_request(request, originals, receipt, refresh=True)
    nodes = [{"name": "node", "uid": "node-uid", "provider_id": "original-provider-id"}]
    assert helper.observe(receipt, nodes, shared, value)["ready_replicas"] == 0
    assert calls == ["child-0", "child-1"]
    # Cleanup must remain possible after an execution expires; no heartbeat gate.
    calls.clear()
    shared = helper.management_node_request(request, originals, receipt)
    helper.cleanup(receipt, shared, lambda _: None)
    assert calls == []


def test_namespace_kubeconfig_export_is_private_and_does_not_overwrite(tmp_path):
    from types import SimpleNamespace

    export_spec = importlib.util.spec_from_file_location(
        "workspace_kubeconfig", SOURCE.with_name("workspace_kubeconfig.py")
    )
    module = importlib.util.module_from_spec(export_spec)
    export_spec.loader.exec_module(module)
    calls = []

    def request(method, path, body, **kwargs):
        calls.append((method, path, body))
        return {
            "kubeconfig": "private-bearer",
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }

    api = SimpleNamespace(run_id="original-run", request=request)
    path = tmp_path / "namespace.kubeconfig"
    result = module.export(api, "00000000-0000-4000-8000-000000000001", path)
    assert path.stat().st_mode & 0o777 == 0o600
    assert "private-bearer" not in str(result)
    assert calls[0][2] == {"product_run_id": "original-run"}
    with pytest.raises(FileExistsError):
        module.export(api, "00000000-0000-4000-8000-000000000001", path)


@pytest.mark.parametrize("changed", ["node_uid", "owner_uid"])
def test_status_does_not_count_same_name_replacement_or_foreign_pod(changed):
    value, receipt, request, pod, node, rs = status_fixture()
    if changed == "node_uid":
        node["metadata"]["uid"] = "replacement"
    else:
        rs["metadata"]["ownerReferences"][0]["uid"] = "other-deployment"
    with pytest.raises(ValueError):
        helper.observe(
            receipt,
            [
                {
                    "name": "node",
                    "uid": "node-uid",
                    "provider_id": "original-provider-id",
                }
            ],
            request,
            value,
        )


@pytest.mark.parametrize(
    "outcome", ["rotated", "expired", "forbidden", "other-503", "unknown-outcome"]
)
def test_namespace_export_retries_only_current_projection(
    outcome, tmp_path, monkeypatch
):
    from types import SimpleNamespace

    spec = importlib.util.spec_from_file_location(
        "workspace_kubeconfig_retry", SOURCE.with_name("workspace_kubeconfig.py")
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    clock = [0.0]
    monkeypatch.setattr(module.time, "monotonic", lambda: clock[0])
    monkeypatch.setattr(
        module.time, "sleep", lambda seconds: clock.__setitem__(0, clock[0] + seconds)
    )
    calls = []

    class ResponseError(Exception):
        pass

    error = ResponseError("Do not print provider detail or token")
    error.status_code = 403 if outcome == "forbidden" else 503
    error.code = {
        "other-503": "gateway_unavailable",
        "unknown-outcome": "unknown_mutation_outcome",
    }.get(outcome, "namespace_credential_unavailable")

    def request(method, path, body, *, timeout):
        calls.append((method, path, body, timeout))
        if outcome != "rotated" or len(calls) <= 2:
            raise error
        return {
            "kubeconfig": "private-bearer",
            "expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }

    api = SimpleNamespace(run_id="same-original-run", request=request)
    path = tmp_path / "private.kubeconfig"
    if outcome == "rotated":
        module.export(api, "00000000-0000-4000-8000-000000000001", path)
        assert len(calls) == 3 and clock[0] == 4
        assert path.stat().st_mode & 0o777 == 0o600
    else:
        with pytest.raises(ResponseError) as caught:
            module.export(api, "00000000-0000-4000-8000-000000000001", path)
        assert caught.value is error
        assert not path.exists()
        assert clock[0] == (60 if outcome == "expired" else 0)
        if outcome != "expired":
            assert len(calls) == 1
    assert all(call[2] == {"product_run_id": "same-original-run"} for call in calls)
    assert all(0 < call[3] <= 15 for call in calls)
