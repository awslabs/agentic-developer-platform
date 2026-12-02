"""Read the original resolved AWS bootstrap failure; never create provider effects."""

import json

from harness_jobs.execution import CallOutcome, read_call
from harness_jobs.execution_plan import PlanProgress, confirmed_plan_progress
from harness_jobs.identity import OperationRefused, decode_payload, payload_digest

from .aws_hybrid_backend import COLLECTIONS, AWSHybridBackend
from .plan import Plan

KINDS = {
    "instance_ids": "instance",
    "disk_ids": "volume",
    "network_interface_ids": "network-interface",
    "spot_request_ids": "spot-instances-request",
}


def selected(parameters):
    return (
        parameters.get("registered_execution_mode") == "issue-agent"
        and parameters.get("provider") == "aws"
        and parameters.get("registered_bootstrap") == "skypilot-hybrid"
    )


async def selected_uncancelled(operation, connect):
    if not selected(operation.request.parameters):
        return False
    async with connect() as connection:
        return (
            await connection.fetchval(
                "SELECT cancel_requested_at IS NULL FROM harness_operations WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3",
                operation.grant.lease.operation_id,
                operation.grant.lease.org_id,
                operation.grant.lease.workspace_id,
            )
            is True
        )


def require(value):
    if not value:
        raise OperationRefused("original resolved AWS prejoin recovery unavailable")


def document(value):
    return json.loads(value) if isinstance(value, str) else value


async def read(
    *, operation_id, org_id, workspace_id, operation_connect, domain_connect
):
    """Re-read exact native calls and immutable membership for every authority gate.

    This is only a selector/validator. Its caller must authenticate the owner or
    a fresh RecoveryGrant and retain the normal registration and fencing checks.
    """
    async with operation_connect() as connection:
        original = await connection.fetchrow(
            "SELECT o.*,a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros "
            "FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
            "AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest "
            "AND a.reservation_state IN ('confirmed','retained')",
            operation_id,
            org_id,
            workspace_id,
        )
        require(original is not None and original["state"] == "running")
        request = decode_payload(original["request_payload"])
        require(
            selected(request.parameters)
            and request.action == "provision"
            and original["cancel_requested_at"] is None
            and payload_digest(request) == original["plan_digest"]
            and await confirmed_plan_progress(connection, operation_id)
            is PlanProgress.RESOLVED_FAILURE
        )
        rows = await connection.fetch(
            "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1 ORDER BY created_at,idempotency_key",
            operation_id,
        )
        require(
            [r["operation_kind"] for r in rows]
            == ["launch", "wireguard-node-0", "delete_cluster"]
        )
        calls = [
            await read_call(connection, idempotency_key=r["idempotency_key"])
            for r in rows
        ]
        require(
            [c.outcome for c in calls]
            == [CallOutcome.SUCCEEDED, CallOutcome.ABSENT, CallOutcome.ABSENT]
        )
        allocation = request.parameters["allocation_id"]
        resources = await connection.fetch(
            "SELECT * FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3",
            org_id,
            workspace_id,
            allocation,
        )
        seal = await connection.fetchval(
            "SELECT sealed_revision FROM harness_allocation_seal WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3",
            org_id,
            workspace_id,
            allocation,
        )
        require(bool(seal) and len(resources) == 4)
    async with domain_connect() as connection:
        target = await connection.fetchrow(
            "SELECT w.id::text AS workspace_id,w.org_id::text AS domain_org_id,w.namespace_name AS namespace,"
            "c.id::text AS cluster_id,c.eks_cluster_arn AS cluster_arn,c.endpoint "
            "FROM workspaces w JOIN clusters c ON c.id=w.cluster_id AND c.org_id=w.org_id "
            "WHERE w.id::text=$1 AND w.org_id::text=$2 AND w.shared_cluster_id IS NULL",
            workspace_id,
            org_id,
        )
        journal = await connection.fetch(
            "SELECT * FROM controller_provider_requests WHERE operation_id=$1",
            operation_id,
        )
        accounting = document(
            await connection.fetchval(
                "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
                operation_id,
                org_id,
                workspace_id,
            )
        )
    require(target is not None and isinstance(accounting, dict))
    plan = Plan.validate_request(
        request,
        dict(target),
        org_id=org_id,
        workspace_id=workspace_id,
        **{
            key: original[key]
            for key in ("max_resource_units", "max_runtime_seconds", "max_cost_micros")
        },
    )
    meta = accounting.get("aws_hybrid_execution")
    require(
        isinstance(meta, dict) and not meta.get("nodes") and not meta.get("activations")
    )
    require(set(meta.get("steps", {})) == {"wireguard-node-0"})
    scope = {
        "operation_id": operation_id,
        "org_id": org_id,
        "workspace_id": workspace_id,
        "allocation_id": allocation,
        "cluster_name": plan.cluster_name,
    }
    # Reuse the backend's exact binding/account/region/retained-ID parser offline.
    backend = AWSHybridBackend.from_plan(None, plan, lambda: None)
    retention = meta.get("retention")
    require(isinstance(retention, dict))
    backend._retention(retention, scope)
    require(all(len(retention[key]) == 1 for key in KINDS))
    require(
        all(not retention[key] for key, _ in COLLECTIONS.values() if key not in KINDS)
    )
    require(meta.get("allocated_instance_ids") == retention["instance_ids"])
    expected = {
        plan.resource_reference(
            kind, retention[key][0], plan.region_bindings[0]["region"]
        ): kind
        for key, kind in KINDS.items()
    }
    require({r["resource_id"]: r["kind"] for r in resources} == expected)
    for resource in resources:
        require(
            resource["provider_reference"] == resource["resource_id"]
            and resource["provider"] == "aws"
            and resource["operation_id"] == operation_id
            and resource["operation_keys"] == [calls[0].idempotency_key]
        )
    bykey = {r["idempotency_key"]: r for r in journal}
    require(len(journal) == len(bykey) == 3)
    for row in rows:
        item = bykey.get(row["idempotency_key"])
        require(item is not None and bool(item["request_id"]))
        require(
            all(
                item[k] == row[k]
                for k in ("operation_id", "org_id", "workspace_id", "operation_kind")
            )
        )
        require(item["cluster_name"] == row["target"] == plan.cluster_name)
    node = meta["steps"]["wireguard-node-0"]
    require(node.get("request_id") == bykey[calls[1].idempotency_key]["request_id"])
    require(isinstance(node.get("handle"), dict) and not node.get("result"))
    backend._handle(node["handle"])
    require(all(node["handle"].get(k) == v for k, v in scope.items()))
    require(
        node["handle"]["request_id"] == node["request_id"]
        and node["handle"]["instance_id"] == retention["instance_ids"][0]
        and node["handle"]["script"] == "hybrid_wireguard"
        and node["handle"]["action"] == "add"
    )
    return {
        "operation": dict(original),
        "target": dict(target),
        "plan": plan,
        "scope": scope,
        "metadata": meta,
        "resources": [dict(r) for r in resources],
        "journal": [dict(bykey[c.idempotency_key]) for c in calls],
        "sealed_revision": seal,
    }
