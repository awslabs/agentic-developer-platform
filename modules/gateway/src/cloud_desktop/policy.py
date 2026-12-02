"""Shared admission serialization and complete policy validation; no HTTP auth bootstrap."""

from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.shared.models.dev_box import DevBoxPolicy


async def policy_for_update(db: AsyncSession, org_id: str, deployment: str) -> DevBoxPolicy:
    if db.bind.dialect.name == "postgresql":
        await db.execute(select(func.pg_advisory_xact_lock(func.hashtext("dev-box:" + deployment))))
    policy = await db.scalar(select(DevBoxPolicy).where(DevBoxPolicy.org_id == org_id, DevBoxPolicy.deployment_id == deployment).with_for_update())
    if (
        not policy
        or not policy.enabled
        or policy.max_live_boxes <= 0
        or policy.max_running_boxes <= 0
        or policy.max_disk_gb <= 0
        or not policy.max_storage_gb
        or policy.max_storage_gb <= 0
        or not policy.max_running_hours
        or policy.max_running_hours <= 0
        or not policy.budget_usd
        or policy.budget_usd <= 0
        or any(
            rate is None or rate <= 0
            for rate in (
                policy.instance_hour_rate_usd,
                policy.disk_gb_hour_rate_usd,
                policy.snapshot_gb_hour_rate_usd,
            )
        )
        or not policy.allowed_sizes
        or not policy.max_lease_minutes
        or policy.max_lease_minutes <= 0
        or (policy.idle_stop_minutes is not None and policy.idle_stop_minutes <= 0)
        or policy.lease_mode not in ("fixed", "inactivity")
        or (policy.lease_mode == "inactivity" and not policy.idle_stop_minutes)
    ):
        raise HTTPException(403, "Dev Box policy is disabled or incomplete")
    return policy
