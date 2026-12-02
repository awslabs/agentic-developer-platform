"""Workspace-authorized reads of retained serving inference and GPU placement."""

import hashlib
import json

from fastapi import HTTPException
from harness_jobs.identity import OperationRefused, decode_payload, payload_digest
from superplane_executor.node_inventory import hybrid_provider_id
from superplane_executor.node_inventory import reference as node_reference
from superplane_executor.node_command_plan import canonical, digest

from app.adapters.operation_authority_source import GrantBackedAuthority
from app.database import async_session_factory
from app.services.deployment_operations import composition, intent_for, stored_preview


async def hybrid_placement(connection, source, org_id, workspace_id, placement):
    command = await connection.fetchrow(
        "SELECT * FROM controller_node_commands WHERE operation_id=$1 AND org_id=$2 "
        "AND workspace_id=$3 AND allocation_id=$4 AND plan_digest=$5 "
        "AND instance_id=$6 AND region=$7 AND purpose='hybrid-bootstrap' AND state='succeeded'",
        source["operation_id"],
        str(org_id),
        str(workspace_id),
        source["allocation_id"],
        source["plan_digest"],
        placement["instance_id"],
        placement["region"],
    )
    if command is None:
        return False
    contract, receipt = json.loads(command["contract"]), json.loads(command["result"])
    expected = {
        "operation_id": source["operation_id"],
        "org_id": str(org_id),
        "workspace_id": str(workspace_id),
        "allocation_id": source["allocation_id"],
        "purpose": "hybrid-bootstrap",
        "instance_id": placement["instance_id"],
        "region": placement["region"],
        "account_id": placement["account_id"],
    }
    return (
        canonical(contract) == command["contract"]
        and digest(contract) == command["contract_sha256"]
        and all(
            contract.get(key) == command[key] == value
            for key, value in expected.items()
        )
        and contract["cluster_arn"] == placement["cluster_arn"]
        and contract["availability_zone"] == placement["zone"]
        and receipt["contract_sha256"] == command["contract_sha256"]
        and receipt["activation_id"] == contract["activation_id"]
        and receipt["node_uid"] == placement["node_uid"]
        and receipt["managed_instance_id"] == placement["node_name"]
        and placement["provider_id"]
        == hybrid_provider_id(contract["cluster_arn"], receipt["managed_instance_id"])
    )


async def read(request, db, org_id, workspace_id, deployment_id):
    authority = GrantBackedAuthority(async_session_factory)

    async def permitted():
        principal = await authority.resolve(
            org_id=str(org_id),
            workspace_id=str(workspace_id),
            permission="workspace:read",
        )
        if principal is None:
            raise HTTPException(403, "serving result access refused")

    await permitted()
    intent = await intent_for(db, org_id, workspace_id, deployment_id)
    original = stored_preview(intent)
    owner = composition(request)
    async with (
        owner.domain_connect() as connection,
        owner.operation_connect() as operations,
    ):
        snapshot = connection.transaction(isolation="repeatable_read", readonly=True)
        async with snapshot:
            source = await connection.fetchrow(
                "SELECT r.operation_id,r.allocation_id,r.plan_digest "
                "FROM controller_deployment_operations r "
                "WHERE r.deployment_id=$1 AND r.org_id=$2 "
                "AND r.workspace_id=$3 AND r.action='provision'",
                str(deployment_id),
                str(org_id),
                str(workspace_id),
            )
            if (
                source is None
                or source["plan_digest"] != payload_digest(original.request)
                or source["allocation_id"]
                != original.request.parameters["allocation_id"]
            ):
                raise HTTPException(
                    503, "original serving result operation unavailable"
                )
            payload = await operations.fetchval(
                "SELECT request_payload FROM harness_operations WHERE operation_id=$1 "
                "AND org_id=$2 AND workspace_id=$3 AND plan_digest=$4",
                source["operation_id"],
                str(org_id),
                str(workspace_id),
                source["plan_digest"],
            )
            if payload is None or decode_payload(payload) != original.request:
                raise HTTPException(
                    503, "original serving result operation unavailable"
                )
            row = await connection.fetchrow(
                "SELECT * FROM controller_serving_results WHERE operation_id=$1 "
                "AND org_id=$2::text::uuid AND workspace_id=$3::text::uuid "
                "AND deployment_id=$4::text::uuid",
                source["operation_id"],
                str(org_id),
                str(workspace_id),
                str(deployment_id),
            )
            result = None
            if row is not None:
                reference = f"kubernetes:Deployment:{intent.namespace}:{intent.name}:{row['deployment_uid']}"
                recorded = await operations.fetchval(
                    "SELECT count(*) FROM harness_allocation_resource WHERE operation_id=$1 "
                    "AND org_id=$2 AND workspace_id=$3 AND allocation_id=$4 AND provider='aws' "
                    "AND kind='workspace_object' AND provider_reference=$5",
                    source["operation_id"],
                    str(org_id),
                    str(workspace_id),
                    source["allocation_id"],
                    reference,
                )
                try:
                    placement = json.loads(row["placement_json"])
                    sizing = json.loads(row["sizing_json"])
                    plan = original.deployment_target["controller_plan"]
                    regions = (
                        [
                            binding["region"]
                            for binding in json.loads(
                                original.request.parameters["controller_regions"]
                            )
                        ]
                        if "controller_regions" in original.request.parameters
                        else [plan["region"]]
                    )
                    original_node = placement["provider_id"] == (
                        f"aws:///{placement['zone']}/{placement['instance_id']}"
                    )
                    if placement["provider_id"].startswith("eks-hybrid:///"):
                        reference = node_reference(
                            original.deployment_target["cluster_id"],
                            placement["node_name"],
                            placement["node_uid"],
                            placement["provider_id"],
                            placement["region"],
                            placement["zone"],
                        )
                        compute = (
                            f"arn:aws:ec2:{placement['region']}:{placement['account_id']}:"
                            f"instance/{placement['instance_id']}"
                        )
                        original_node = (
                            await operations.fetchval(
                                "SELECT count(*) FROM harness_allocation_resource WHERE operation_id=$1 "
                                "AND org_id=$2 AND workspace_id=$3 AND allocation_id=$4 AND provider='aws' "
                                "AND ((kind='kubernetes_node' AND provider_reference=$5) "
                                "OR (kind='instance' AND provider_reference=$6))",
                                source["operation_id"],
                                str(org_id),
                                str(workspace_id),
                                source["allocation_id"],
                                reference,
                                compute,
                            )
                            == 2
                        )
                        original_node = original_node and await hybrid_placement(
                            connection, source, org_id, workspace_id, placement
                        )
                    valid = (
                        recorded == 1
                        and row["allocation_id"] == source["allocation_id"]
                        and row["plan_digest"] == source["plan_digest"]
                        and row["model_name"]
                        == original.deployment_request["model_name"]
                        and set(placement)
                        == {
                            "cluster_arn",
                            "pod_uid",
                            "node_name",
                            "node_uid",
                            "provider_id",
                            "account_id",
                            "region",
                            "zone",
                            "instance_id",
                        }
                        and set(sizing)
                        == {
                            "requested_gpu_count",
                            "approved_node_count",
                            "approved_instance_type",
                            "approved_accelerator_choices",
                            "max_cost_micros",
                            "max_runtime_seconds",
                        }
                        and row["pod_uid"] == placement["pod_uid"]
                        and all(
                            isinstance(placement[key], str) and bool(placement[key])
                            for key in placement
                        )
                        and placement["cluster_arn"] == plan["cluster_arn"]
                        and placement["account_id"] == plan["provider_account_id"]
                        and placement["region"] in regions
                        and original_node
                        and sizing["requested_gpu_count"]
                        == plan["workload"]["gpu_count"]
                        and sizing["approved_node_count"] == plan["node_count"]
                        and sizing["approved_instance_type"]
                        == plan.get("instance_type")
                        and sizing["approved_accelerator_choices"]
                        == plan.get("accelerators", [])
                        and sizing["max_cost_micros"]
                        == int(original.request.parameters["max_cost_micros"])
                        and sizing["max_runtime_seconds"]
                        == int(original.request.parameters["max_runtime_seconds"])
                        and len(row["content"].encode()) <= 4096
                        and hashlib.sha256(row["content"].encode()).hexdigest()
                        == row["sha256"]
                    )
                except (
                    KeyError,
                    TypeError,
                    ValueError,
                    AttributeError,
                    OperationRefused,
                ):
                    valid = False
                if not valid:
                    raise HTTPException(503, "retained serving result binding changed")
                result = {
                    "model_name": row["model_name"],
                    "content": row["content"],
                    "sha256": row["sha256"],
                    "redacted": row["redacted"],
                    "placement": placement,
                    "sizing": sizing,
                    "captured_at": row["captured_at"],
                }
    await permitted()
    return {
        "workspace_id": str(workspace_id),
        "deployment_id": str(deployment_id),
        "operation_id": source["operation_id"],
        "result": result,
        "status": "retained" if result is not None else "not_captured",
        "cleanup_status": "independent",
    }
