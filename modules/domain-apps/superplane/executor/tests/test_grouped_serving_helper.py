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


def status_fixture():
    api = Kubernetes()
    value = compose([child(1)])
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
