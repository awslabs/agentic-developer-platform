"""Independent admitted allocations retain isolation behind one private service."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.grouped_serving import (
    compose_serving_workload,
    workload_fingerprint,
)
from superplane_executor.workspace import Workspace

GROUP = "00000000-0000-4000-8000-000000000001"
WORKSPACE = "00000000-0000-4000-8000-000000000002"
TARGET = {
    "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/example",
    "namespace": "example",
}


def child(index):
    ids = {
        key: f"00000000-0000-4000-8000-{index * 10 + offset:012d}"
        for offset, key in enumerate(("deployment_id", "operation_id", "allocation_id"))
    }
    plan = SimpleNamespace(
        cluster_name="sp-" + str(index) * 32,
        data={
            "serving_replicas": 1,
            "workload": {
                "kind": "serving",
                "name": f"child-{index}",
                "image": "runtime@sha256:" + "a" * 64,
                "command": ["python3", "/opt/adp-serving/serve.py"],
                "args": ["--model", "org/model"],
                "cpu": "1",
                "memory": "4Gi",
                "gpu_count": 1,
                "auth_secret": "shared-auth",
                "port": 8000,
            },
        },
    )
    operation = SimpleNamespace(
        request=SimpleNamespace(
            parameters={"controller_deployment_id": ids["deployment_id"]}
        ),
        grant=SimpleNamespace(lease=SimpleNamespace(workspace_id=WORKSPACE)),
        plan_digest="b" * 64,
    )
    return {
        **ids,
        "cluster_name": plan.cluster_name,
        "workload": Workspace.objects(None, operation, TARGET, plan),
    }


def compose(children):
    return compose_serving_workload(
        group_id=GROUP,
        workspace_id=WORKSPACE,
        name="model",
        target=TARGET,
        children=children,
        workload_sha256=workload_fingerprint(TARGET, child(1)["workload"]),
    )


def test_same_readable_name_has_distinct_parent_owned_private_endpoints():
    first = compose([child(1)])
    other_id = "00000000-0000-4000-8000-000000000099"
    second = compose_serving_workload(
        group_id=other_id,
        workspace_id=WORKSPACE,
        name="model",
        target=TARGET,
        children=[child(2)],
        workload_sha256=first["workload_sha256"],
    )
    first_name = "model-" + GROUP.replace("-", "")
    second_name = "model-" + other_id.replace("-", "")
    assert first["workload"][-1]["metadata"]["name"] == first_name
    assert second["workload"][-1]["metadata"]["name"] == second_name
    assert first_name != second_name
    assert first["endpoint"] == f"http://{first_name}.example.svc.cluster.local:8000"
    assert second["endpoint"] == f"http://{second_name}.example.svc.cluster.local:8000"
    assert first["ownership"][-1]["name"] == first_name
    assert second["ownership"][-1]["name"] == second_name
    assert first["workload"][0]["metadata"]["name"] == "child-1"
    assert second["workload"][0]["metadata"]["name"] == "child-2"
    expanded = compose([child(1), child(2)])
    assert expanded["workload"][-1] == first["workload"][-1]
    assert expanded["endpoint"] == first["endpoint"]


def test_parent_endpoint_truncates_only_readable_prefix_and_keeps_full_uuid():
    result = compose_serving_workload(
        group_id=GROUP,
        workspace_id=WORKSPACE,
        name="a" * 63,
        target=TARGET,
        children=[child(1)],
        workload_sha256=workload_fingerprint(TARGET, child(1)["workload"]),
    )
    name = result["workload"][-1]["metadata"]["name"]
    assert name == "a" * 30 + "-" + GROUP.replace("-", "")
    assert len(name) == 63
    assert result["endpoint"].startswith(f"http://{name}.")


def test_partial_capacity_is_preserved_as_other_providers_join():
    first, second = child(1), child(2)
    original = deepcopy([first, second])
    partial = compose([first])
    full = compose([first, second])
    assert partial["workload"][0] == full["workload"][0]
    assert partial["workload"][-1] == full["workload"][-1]
    assert [first, second] == original
    assert [o["kind"] for o in full["workload"]] == [
        "Deployment",
        "Deployment",
        "Service",
    ]
    assert full["replicas"] == 2
    service = full["workload"][-1]
    assert service["spec"]["type"] == "ClusterIP"
    assert service["spec"]["selector"] == {
        "superplane.io/capacity-group": GROUP,
        "superplane.io/workspace": WORKSPACE,
    }
    for before, after in zip(original, full["workload"]):
        pod = after["spec"]["template"]["spec"]
        assert pod["nodeSelector"] == {"superplane.ai/capacity": before["cluster_name"]}
        assert (
            pod["tolerations"]
            == before["workload"][0]["spec"]["template"]["spec"]["tolerations"]
        )
        assert pod.get("affinity") == before["workload"][0]["spec"]["template"][
            "spec"
        ].get("affinity")


def test_mixed_node_sizes_preserve_gpu_requests_and_allow_replica_packing():
    small, large = child(1), child(2)
    large["workload"][0]["spec"]["replicas"] = 8
    result = compose([small, large])
    assert result["replicas"] == 9
    for original, deployment in zip((small, large), result["workload"]):
        pod = deployment["spec"]["template"]["spec"]
        # Group labels must not add a scheduling constraint that leaves seven
        # replicas Pending on an otherwise suitable eight-GPU allocation.
        assert pod == original["workload"][0]["spec"]["template"]["spec"]
        assert pod["containers"][0]["resources"]["requests"]["nvidia.com/gpu"] == "1"
        assert (
            deployment["spec"]["replicas"]
            == original["workload"][0]["spec"]["replicas"]
        )


@pytest.mark.parametrize(
    "change", ["model", "auth", "namespace", "port", "allocation", "batch", "duplicate"]
)
def test_group_never_combines_foreign_or_incompatible_capacity(change):
    children = [child(1), child(2)]
    candidate = children[1]
    pod = candidate["workload"][0]["spec"]["template"]["spec"]
    if change == "model":
        pod["containers"][0]["args"] = ["--model", "other/model"]
    elif change == "auth":
        pod["volumes"][0]["secret"]["secretName"] = "other-auth"
    elif change == "namespace":
        candidate["workload"][0]["metadata"]["namespace"] = "foreign"
    elif change == "port":
        candidate["workload"][1]["spec"]["ports"][0]["port"] = 9999
    elif change == "allocation":
        candidate["cluster_name"] = children[0]["cluster_name"]
    elif change == "batch":
        candidate["workload"][0]["kind"] = "Job"
    else:
        children[1] = deepcopy(children[0])
    with pytest.raises(OperationRefused):
        compose(children)


def test_hardware_sizing_does_not_change_compatible_model_fingerprint():
    a, b = child(1), child(2)
    b["workload"][0]["spec"]["template"]["spec"]["containers"][0]["resources"][
        "requests"
    ]["cpu"] = "2"
    assert workload_fingerprint(TARGET, a["workload"]) == workload_fingerprint(
        TARGET, b["workload"]
    )


def test_only_known_vllm_tensor_parallel_sizing_is_normalized():
    a, b = child(1), child(2)
    for item, tp in ((a, "1"), (b, "2")):
        item["workload"][0]["spec"]["template"]["spec"]["containers"][0]["args"] += [
            "--tensor-parallel-size",
            tp,
        ]
    assert workload_fingerprint(TARGET, a["workload"]) == workload_fingerprint(
        TARGET, b["workload"]
    )
    b["workload"][0]["spec"]["template"]["spec"]["containers"][0]["args"] += [
        "--trust-remote-code"
    ]
    assert workload_fingerprint(TARGET, a["workload"]) != workload_fingerprint(
        TARGET, b["workload"]
    )
    for item in (a, b):
        container = item["workload"][0]["spec"]["template"]["spec"]["containers"][0]
        container["command"] = ["custom-server"]
        container["args"] = container["args"][:4]
    assert workload_fingerprint(TARGET, a["workload"]) != workload_fingerprint(
        TARGET, b["workload"]
    )
