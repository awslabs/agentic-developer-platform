"""Owner-scoped infrastructure summaries without provider identifiers or credentials."""

from decimal import Decimal

from sqlalchemy import select

from src.shared.models.dev_box import DevBoxOperation, DevBoxPolicy, DevBoxResource, DevBoxUsage


async def infrastructure_status(db, box):
    identity = (box.user_id, box.org_id, box.deployment_id)
    resources = list(
        (
            await db.scalars(
                select(DevBoxResource).where(
                    DevBoxResource.box_id == box.id,
                    DevBoxResource.user_id == identity[0],
                    DevBoxResource.org_id == identity[1],
                    DevBoxResource.deployment_id == identity[2],
                )
            )
        ).all()
    )
    usage = list(
        (
            await db.scalars(
                select(DevBoxUsage).where(
                    DevBoxUsage.box_id == box.id,
                    DevBoxUsage.user_id == identity[0],
                    DevBoxUsage.org_id == identity[1],
                    DevBoxUsage.deployment_id == identity[2],
                )
            )
        ).all()
    )
    by_id = {resource.id: resource for resource in resources}
    estimates = sum((item.cost_usd for item in usage if not item.reconciled), Decimal(0))
    billed = [item for item in usage if item.reconciled]
    reconciled = sum((item.cost_usd for item in billed), Decimal(0))
    unknown = not resources or any(
        resource.coverage_gap_at is not None or (resource.deletion_state != "verified_deleted" and resource.last_observed_state in (None, "unknown"))
        for resource in resources
    )
    retained = [
        resource
        for resource in resources
        if resource.resource_kind in ("workspace_disk", "snapshot") and resource.deletion_state != "verified_deleted"
    ]
    operation = await db.scalar(
        select(DevBoxOperation)
        .where(
            DevBoxOperation.box_id == box.id,
            DevBoxOperation.user_id == identity[0],
            DevBoxOperation.org_id == identity[1],
            DevBoxOperation.deployment_id == identity[2],
        )
        .order_by(DevBoxOperation.created_at.desc(), DevBoxOperation.id.desc())
        .limit(1)
    )
    policy = await db.scalar(
        select(DevBoxPolicy).where(
            DevBoxPolicy.org_id == identity[1],
            DevBoxPolicy.deployment_id == identity[2],
        )
    )
    if any(resource.resource_kind == "snapshot" and resource.deletion_state != "verified_deleted" for resource in resources):
        unknown = unknown or (
            policy is None
            or policy.snapshot_gb_hour_rate_usd is None
            or any(resource.size_gb is None for resource in retained if resource.resource_kind == "snapshot")
        )
    pending = sum(
        resource.retention_state == "delete_requested"
        or resource.deletion_state == "deleting"
        or (box.desired_state == "released" and resource.deletion_state == "unknown")
        for resource in resources
        if resource.deletion_state != "verified_deleted"
    )
    if operation and operation.action == "release" and operation.status in ("pending", "unknown"):
        pending += 1
    breakdown = {}
    for kind in ("instance", "workspace_disk", "snapshot"):
        records = [item for item in usage if by_id.get(item.resource_id) is not None and by_id[item.resource_id].resource_kind == kind]
        breakdown[kind] = {
            "known_cost_usd": str(sum((item.cost_usd for item in records), Decimal(0))),
            "estimated_cost_usd": str(sum((item.cost_usd for item in records if not item.reconciled), Decimal(0))),
            "covered_until": max((item.interval_end for item in records), default=None),
        }
        if kind == "snapshot":
            active = [resource for resource in retained if resource.resource_kind == "snapshot"]
            breakdown[kind]["storage_gb"] = (
                sum(resource.size_gb for resource in active) if all(resource.size_gb is not None for resource in active) else None
            )
            breakdown[kind]["rate_usd_per_gb_hour"] = (
                str(policy.snapshot_gb_hour_rate_usd) if policy and policy.snapshot_gb_hour_rate_usd is not None else None
            )
    return {
        "known_cost_usd": str(estimates + reconciled),
        "estimated_cost_usd": str(estimates),
        "reconciled_cost_usd": str(reconciled) if billed else None,
        "total_cost_usd": None if unknown or not usage else str(estimates + reconciled),
        "coverage": "partial_unknown" if unknown else ("reconciled" if billed and not estimates else "estimated"),
        "observed_at": max((resource.last_observed_at for resource in resources if resource.last_observed_at), default=None),
        "estimated_through": max((item.interval_end for item in usage if not item.reconciled), default=None),
        "reconciled_through": max((item.interval_end for item in billed), default=None),
        "retained_resources": [
            {"kind": resource.resource_kind, "size_gb": resource.size_gb, "deletion_state": resource.deletion_state} for resource in retained
        ],
        "pending_cleanup_count": pending,
        "policy_denial_reason": (
            "admission_disabled"
            if not policy or not policy.enabled
            else operation.error_class
            if operation and operation.error_class in ("quota_changed", "entitlement_revoked", "workspace_policy_missing")
            else None
        ),
        "by_kind": breakdown,
    }
