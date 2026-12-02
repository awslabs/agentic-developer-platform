"""Resolve hybrid node identity from original command and activation journals."""

import json

from harness_jobs.identity import OperationRefused

from .hybrid_observation import observe, require_original_instance
from .node_command_inventory import rows
from .node_command_plan import digest


async def enrich(
    provider, operation, target, plan, instances, authorize, *, ready=True
):
    if "hybrid" not in (getattr(plan, "node_bootstrap", None) or {}):
        return instances
    if not any(
        plan.join_path(item["SuperplaneRegion"]) == "hybrid" for item in instances
    ):
        return instances
    commands = {
        row["instance_id"]: row
        for row in await rows(provider, operation)
        if row["purpose"] == "hybrid-bootstrap"
    }
    result = []
    for instance in instances:
        if plan.join_path(instance["SuperplaneRegion"]) != "hybrid":
            raise OperationRefused("mixed allocation regions are not supported")
        command = commands.get(instance["InstanceId"])
        if command is None:
            if ready:
                raise OperationRefused("original hybrid bootstrap is unavailable")
            result.append(instance)
            continue
        await require_original_instance(provider, operation, plan, instance, authorize)
        contract = json.loads(command["contract"])
        if (
            contract["region"] != instance["SuperplaneRegion"]
            or contract["image_id"] != instance["ImageId"]
            or contract["availability_zone"]
            != instance["Placement"]["AvailabilityZone"]
            or contract["cluster_arn"] != target["cluster_arn"]
            or contract["account_id"] != plan.data["provider_account_id"]
        ):
            raise OperationRefused("original hybrid bootstrap binding changed")
        observed = await observe(
            provider,
            operation,
            target,
            plan,
            instance,
            contract["activation_id"],
            authorize,
            require_ready=ready,
        )
        if observed is None:
            if ready:
                raise OperationRefused("original hybrid node is not ready")
            result.append(instance)
            continue
        managed_id, node_uid, address = observed
        receipt = {
            "contract_sha256": digest(contract),
            "activation_id": contract["activation_id"],
            "managed_instance_id": managed_id,
            "node_uid": node_uid,
            "address": address,
        }
        recorded = json.loads(command["result"]) if command["result"] else None
        if (recorded is not None and recorded != receipt) or (
            ready and (command["state"] != "succeeded" or recorded != receipt)
        ):
            raise OperationRefused("original hybrid node receipt changed")
        result.append({**instance, "SuperplaneHybridNode": receipt})
    await authorize()
    return result
