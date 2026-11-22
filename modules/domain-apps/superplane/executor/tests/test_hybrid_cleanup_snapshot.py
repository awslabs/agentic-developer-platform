"""Cleanup binds hybrid Node UIDs to original EC2 command receipts."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.cleanup_snapshot import document
from superplane_executor.node_inventory import read, reference


@pytest.fixture
def snapshot():
    cluster = "12345678-1234-1234-1234-123456789abc"
    instance = "i-" + "a" * 17
    managed = "mi-" + "b" * 17
    region = "us-west-2"
    compute = f"arn:aws:ec2:{region}:123456789012:instance/{instance}"
    node = reference(
        cluster,
        managed,
        "original-node",
        "eks-hybrid:///us-east-1/original/" + managed,
        region,
        region + "a",
    )
    command = {
        "operation_id": "source",
        "plan_digest": "approved-plan",
        "purpose": "hybrid-bootstrap",
        "state": "succeeded",
        "region": region,
        "step_key": "bootstrap",
        "instance_id": instance,
        "contract_sha256": "a" * 64,
        "result": json.dumps(
            {
                "node_uid": "original-node",
                "managed_instance_id": managed,
                "contract_sha256": "a" * 64,
            }
        ),
    }
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                operation_id="source", org_id="org", workspace_id="workspace"
            )
        ),
        plan_digest="approved-plan",
        request=SimpleNamespace(
            parameters={
                "allocation_id": "allocation",
                "controller_deployment_id": "deployment",
            }
        ),
    )
    resources = [
        {
            "resource_id": identity,
            "provider_reference": identity,
            "provider": "aws",
            "operation_id": "source",
            "operation_keys": [key],
            "kind": kind,
        }
        for identity, kind, key in (
            (compute, "instance", "launch"),
            (node, "kubernetes_node", "bootstrap"),
        )
    ]
    plan = SimpleNamespace(
        data={"cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/original"},
        network=None,
        cluster_name="original",
        resource_reference=lambda kind,
        identity,
        selected: f"arn:aws:ec2:{selected}:123456789012:{kind}/{identity}",
    )
    arguments = (
        operation,
        {"cluster_id": cluster},
        plan,
        resources,
        [
            {"idempotency_key": "launch", "operation_kind": "launch"},
            {"idempotency_key": "bootstrap", "operation_kind": "run-node-bootstrap"},
        ],
        [],
        "sealed",
    )
    return arguments, command, compute, node


def test_snapshot_keeps_original_compute_and_managed_node(snapshot):
    arguments, command, compute, node = snapshot
    result = document(*arguments, [command])
    assert result["compute"] == [compute]
    assert result["nodes"] == [node]


@pytest.mark.parametrize("target", ["us-west-2/original", "us-east-1/other"])
def test_snapshot_refuses_wrong_hybrid_target(snapshot, target):
    arguments, command, _, _ = snapshot
    for resource in arguments[3]:
        if resource["kind"] == "kubernetes_node":
            resource["provider_reference"] = resource["provider_reference"].replace(
                "us-east-1/original", target
            )
    with pytest.raises(OperationRefused, match="hybrid Node target differs"):
        document(*arguments, [command])


@pytest.mark.parametrize("target", ["us-west-2/original", "us-east-1/other"])
async def test_absent_hybrid_node_cannot_validate_a_foreign_target(snapshot, target):
    arguments, _, _, node = snapshot
    operation, binding, plan = arguments[:3]
    workspace = SimpleNamespace(
        require_dedicated_node_authority=Mock(),
        request=AsyncMock(return_value=httpx.Response(404)),
    )
    resource = SimpleNamespace(
        provider_reference=node.replace("us-east-1/original", target)
    )
    with pytest.raises(OperationRefused, match="Node cluster differs"):
        await read(
            SimpleNamespace(workspace=workspace), operation, binding, plan, resource
        )
    workspace.request.assert_not_awaited()


@pytest.mark.parametrize(
    "field,value",
    [
        ("operation_id", "foreign"),
        ("plan_digest", "changed"),
        ("state", "pending"),
        ("region", "us-east-1"),
        ("step_key", "launch"),
        ("instance_id", "i-" + "c" * 17),
        ("contract_sha256", "c" * 64),
    ],
)
def test_snapshot_refuses_changed_original_command(snapshot, field, value):
    arguments, command, _, _ = snapshot
    with pytest.raises(OperationRefused):
        document(*arguments, [{**command, field: value}])


@pytest.mark.parametrize(
    "field,value",
    [
        ("node_uid", "replacement"),
        ("managed_instance_id", "mi-" + "c" * 17),
    ],
)
def test_snapshot_refuses_replacement_node_receipt(snapshot, field, value):
    arguments, command, _, _ = snapshot
    receipt = {**json.loads(command["result"]), field: value}
    with pytest.raises(OperationRefused):
        document(*arguments, [{**command, "result": json.dumps(receipt)}])


@pytest.mark.parametrize("count", [0, 2])
def test_snapshot_refuses_missing_or_ambiguous_command(snapshot, count):
    arguments, command, _, _ = snapshot
    with pytest.raises(OperationRefused, match="source is not unique"):
        document(*arguments, [command] * count)
