"""Shared durable capacity checks for admission and delayed provider actions."""

import os
from datetime import UTC, datetime, timedelta
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from sqlalchemy import func, select

from src.shared.models.dev_box import DevBox, DevBoxPolicy, DevBoxResource, DevBoxTemplate, DevBoxUsage


def deployment_limit(name: str) -> int:
    value = os.getenv(name, "")
    if not value.isdecimal() or int(value) <= 0:
        raise HTTPException(403, "Dev Box deployment capacity is not configured")
    return int(value)


def _num(value) -> str:
    """Render a Decimal/int to at most 2 decimal places, without noisy trailing zeros."""
    decimal_value = value if isinstance(value, Decimal) else Decimal(value)
    text = format(decimal_value.quantize(Decimal("0.01")), "f")
    if text.endswith(".00"):
        return text[:-3]
    return text.rstrip("0").rstrip(".") if "." in text else text


def _detail(code: str, message: str, **fields) -> dict:
    """Shape a structured 403 detail.

    `message` is duplicated onto `reason` so existing clients that unwrap a non-string `detail`
    by reading `.reason`/`.detail`/`.error` (see `useDevBox.ts`'s `detailText`) keep working
    unchanged; `code` and the scope/numeric fields are additive, for a UI that wants to act on
    them (render a progress bar, link "purge snapshots", etc.) instead of just printing text.
    """
    return {"code": code, "message": message, "reason": message, **fields}


def _storage_capacity_detail(*, scope: str, limit_gb, current_gb, reserved_disk_gb, retained_snapshots_gb, requested_disk_gb, own_usage=None):
    """Build the structured 403 detail for the storage branch of the combined capacity check.

    `scope` is "org" (the signed-in tenant's own usage — safe to show verbatim) or
    "deployment" (summed across every tenant on the deployment). For "deployment" we never surface
    the cross-tenant total or breakdown; we report the caller's own org-scoped portion instead
    (`own_usage`, captured from the org pass of the same check) and state only that the limit is
    shared deployment-wide.
    """
    if scope == "org":
        breakdown = f"{_num(reserved_disk_gb)} GB reserved disk + {_num(retained_snapshots_gb)} GB retained snapshots"
        if requested_disk_gb:
            breakdown += f" + {_num(requested_disk_gb)} GB requested for this box"
        return _detail(
            "dev_box_storage_capacity_reached",
            f"Dev Box storage capacity reached: {_num(current_gb)} GB used ({breakdown}) against a {_num(limit_gb)} GB limit. "
            "Release workspaces or purge retained snapshots from boxes you no longer need, or ask an admin to raise the limit.",
            scope="org",
            limit_gb=_num(limit_gb),
            current_gb=_num(current_gb),
            breakdown={
                "reserved_disk_gb": _num(reserved_disk_gb),
                "retained_snapshots_gb": _num(retained_snapshots_gb),
                "requested_disk_gb": _num(requested_disk_gb),
            },
        )
    own = own_usage or {"reserved_disk_gb": Decimal(0), "retained_snapshots_gb": Decimal(0), "total_gb": Decimal(0)}
    return _detail(
        "dev_box_storage_capacity_reached",
        f"Dev Box storage capacity reached: the deployment-wide limit of {_num(limit_gb)} GB has been reached. "
        f"Your usage is {_num(own['total_gb'])} GB ({_num(own['reserved_disk_gb'])} GB reserved disk + "
        f"{_num(own['retained_snapshots_gb'])} GB retained snapshots). Release workspaces or purge your retained "
        "snapshots, or ask an admin to free deployment-wide capacity.",
        scope="deployment",
        limit_gb=_num(limit_gb),
        current_gb=_num(own["total_gb"]),
        breakdown={
            "reserved_disk_gb": _num(own["reserved_disk_gb"]),
            "retained_snapshots_gb": _num(own["retained_snapshots_gb"]),
            "requested_disk_gb": _num(requested_disk_gb),
        },
    )


def _running_time_capacity_detail(*, scope: str, limit_hours, current_hours, own_usage=None):
    """Build the structured 403 detail for the running-time (hours) branch of the combined check.

    Same cross-tenant handling as `_storage_capacity_detail`: "deployment" scope reports the
    caller's own org-scoped hours, not the deployment-wide total.
    """
    if scope == "org":
        return _detail(
            "dev_box_running_time_capacity_reached",
            f"Dev Box running-time capacity reached: {_num(current_hours)} hours used against a {_num(limit_hours)} hour limit. "
            "Stop or release boxes you are not using, or ask an admin to raise the limit.",
            scope="org",
            limit_hours=_num(limit_hours),
            current_hours=_num(current_hours),
        )
    own_hours = own_usage if own_usage is not None else Decimal(0)
    return _detail(
        "dev_box_running_time_capacity_reached",
        f"Dev Box running-time capacity reached: the deployment-wide limit of {_num(limit_hours)} hours has been reached. "
        f"Your usage is {_num(own_hours)} hours. Stop or release boxes you are not using, or ask an admin to free "
        "deployment-wide capacity.",
        scope="deployment",
        limit_hours=_num(limit_hours),
        current_hours=_num(own_hours),
    )


async def check_capacity(
    db,
    policy: DevBoxPolicy,
    deployment: str,
    *,
    new_box: bool,
    admitted: bool = False,
    requested_disk_gb: int = 0,
    box_id: str | None = None,
    lease_expiry=None,
    now=None,
) -> None:
    live_limit = deployment_limit("BG_DEV_BOX_MAX_DEPLOYMENT_LIVE_BOXES")
    running_limit = deployment_limit("BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_BOXES")
    live = await db.scalar(
        select(func.count(DevBox.id)).where(
            DevBox.org_id == policy.org_id,
            DevBox.deployment_id == deployment,
            DevBox.status != "released",
        )
    )
    running = await db.scalar(
        select(func.count(DevBox.id)).where(
            DevBox.org_id == policy.org_id,
            DevBox.deployment_id == deployment,
            DevBox.status != "released",
            (DevBox.desired_state == "running") | (DevBox.observed_state.not_in(("stopped", "terminated"))),
        )
    )
    deployment_live = await db.scalar(
        select(func.count(DevBox.id)).where(
            DevBox.deployment_id == deployment,
            DevBox.status != "released",
        )
    )
    deployment_running = await db.scalar(
        select(func.count(DevBox.id)).where(
            DevBox.deployment_id == deployment,
            DevBox.status != "released",
            (DevBox.desired_state == "running") | (DevBox.observed_state.not_in(("stopped", "terminated"))),
        )
    )
    retained = await db.scalar(
        select(func.count(func.distinct(DevBoxResource.box_id)))
        .join(DevBox, DevBox.id == DevBoxResource.box_id)
        .where(
            DevBox.org_id == policy.org_id,
            DevBox.deployment_id == deployment,
            DevBox.status == "released",
            DevBoxResource.retention_state == "retained",
            DevBoxResource.deletion_state != "verified_deleted",
        )
    )
    deployment_retained = await db.scalar(
        select(func.count(func.distinct(DevBoxResource.box_id)))
        .join(DevBox, DevBox.id == DevBoxResource.box_id)
        .where(
            DevBox.deployment_id == deployment,
            DevBox.status == "released",
            DevBoxResource.retention_state == "retained",
            DevBoxResource.deletion_state != "verified_deleted",
        )
    )
    if new_box and (live + retained >= policy.max_live_boxes or deployment_live + deployment_retained >= live_limit):
        raise HTTPException(403, "Dev Box live capacity reached")
    if (
        (running > policy.max_running_boxes or deployment_running > running_limit)
        if admitted
        else (running >= policy.max_running_boxes or deployment_running >= running_limit)
    ):
        raise HTTPException(403, "Dev Box running capacity reached")
    try:
        deployment_budget = Decimal(str(os.getenv("BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD", "0")))
    except InvalidOperation:
        raise HTTPException(403, "Dev Box deployment budget is not configured") from None
    exposure = None
    if await db.scalar(
        select(func.count(DevBoxPolicy.id)).where(
            DevBoxPolicy.deployment_id == deployment,
            DevBoxPolicy.lease_mode == "inactivity",
        )
    ):
        from src.cloud_desktop.lease_capacity import lease_exposure

        now = now or datetime.now(UTC)
        expiry = lease_expiry or (None if admitted else now + timedelta(minutes=policy.max_lease_minutes))
        exposure = await lease_exposure(
            db, deployment, now=now, candidate_policy=policy if not admitted else None, candidate_box_id=box_id, candidate_expiry=expiry
        )
    # Captured from the org-scoped pass (first iteration below) so the deployment-wide pass can
    # report "your portion" of a shared limit without exposing the cross-tenant total.
    own_storage_usage: dict | None = None
    own_hours_usage: Decimal | None = None
    for org_id, storage_limit, time_limit, budget_limit in (
        (policy.org_id, policy.max_storage_gb, policy.max_running_hours, policy.budget_usd),
        (
            None,
            deployment_limit("BG_DEV_BOX_MAX_DEPLOYMENT_STORAGE_GB"),
            deployment_limit("BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_HOURS"),
            deployment_budget,
        ),
    ):
        if not storage_limit or not time_limit or not budget_limit or budget_limit <= 0:
            raise HTTPException(403, "Dev Box storage, time or budget policy is incomplete")
        box_scope = (DevBox.deployment_id == deployment,)
        if org_id is not None:
            box_scope += (DevBox.org_id == org_id,)
        reserved_disk = await db.scalar(
            select(func.coalesce(func.sum(DevBoxTemplate.disk_gb), 0))
            .join(DevBox, DevBox.template_id == DevBoxTemplate.id)
            .where(*box_scope, DevBox.status != "released")
        )
        extra_disk = await db.scalar(
            select(func.coalesce(func.sum(DevBoxResource.size_gb), 0))
            .join(DevBox, DevBox.id == DevBoxResource.box_id)
            .where(
                *box_scope,
                DevBoxResource.deletion_state != "verified_deleted",
                (DevBox.status == "released") | (DevBoxResource.resource_kind == "snapshot"),
            )
        )
        unknown_size = await db.scalar(
            select(func.count(DevBoxResource.id))
            .join(DevBox, DevBox.id == DevBoxResource.box_id)
            .where(
                *box_scope,
                DevBoxResource.deletion_state != "verified_deleted",
                DevBoxResource.resource_kind.in_(("workspace_disk", "snapshot")),
                DevBoxResource.size_gb.is_(None),
            )
        )
        if unknown_size:
            raise HTTPException(403, "Dev Box retained storage size is unknown")
        storage = Decimal(reserved_disk + extra_disk + requested_disk_gb)
        if org_id is not None:
            own_storage_usage = {
                "reserved_disk_gb": Decimal(reserved_disk),
                "retained_snapshots_gb": Decimal(extra_disk),
                "total_gb": storage,
            }
        charged_cost = await db.scalar(
            select(func.coalesce(func.sum(DevBoxUsage.cost_usd), 0)).join(DevBox, DevBox.id == DevBoxUsage.box_id).where(*box_scope)
        )
        charged_hours = await db.scalar(
            select(func.coalesce(func.sum(DevBoxUsage.units), 0))
            .join(DevBox, DevBox.id == DevBoxUsage.box_id)
            .join(DevBoxResource, DevBoxResource.id == DevBoxUsage.resource_id)
            .where(*box_scope, DevBoxResource.resource_kind == "instance")
        )
        rates = (policy.max_lease_minutes, policy.instance_hour_rate_usd, policy.disk_gb_hour_rate_usd, policy.snapshot_gb_hour_rate_usd)
        if org_id is None:
            rates = (
                await db.execute(
                    select(
                        func.max(DevBoxPolicy.max_lease_minutes),
                        func.max(DevBoxPolicy.instance_hour_rate_usd),
                        func.max(DevBoxPolicy.disk_gb_hour_rate_usd),
                        func.max(DevBoxPolicy.snapshot_gb_hour_rate_usd),
                    ).where(DevBoxPolicy.deployment_id == deployment)
                )
            ).one()
        lease_minutes, instance_rate, disk_rate, snapshot_rate = rates
        if any(value is None or value <= 0 for value in rates):
            raise HTTPException(403, "Dev Box deployment pricing is incomplete")
        current_running = running if org_id is not None else deployment_running
        pending_hours = Decimal(current_running + (0 if admitted else 1)) * Decimal(lease_minutes) / Decimal(60)
        projected_hours = Decimal(charged_hours) + pending_hours
        projected_cost = Decimal(charged_cost) + pending_hours * instance_rate
        if exposure is not None:
            scoped = [exposure[org_id]] if org_id is not None else exposure.values()
            projected_hours = sum((item[0] for item in scoped), Decimal(0))
            projected_cost = sum((item[1] for item in scoped), Decimal(0))
        if org_id is not None:
            own_hours_usage = projected_hours
        scope = "org" if org_id is not None else "deployment"
        if storage > storage_limit:
            raise HTTPException(
                403,
                _storage_capacity_detail(
                    scope=scope,
                    limit_gb=storage_limit,
                    current_gb=storage,
                    reserved_disk_gb=reserved_disk,
                    retained_snapshots_gb=extra_disk,
                    requested_disk_gb=requested_disk_gb,
                    own_usage=own_storage_usage,
                ),
            )
        if projected_hours > time_limit:
            raise HTTPException(
                403,
                _running_time_capacity_detail(
                    scope=scope,
                    limit_hours=time_limit,
                    current_hours=projected_hours,
                    own_usage=own_hours_usage,
                ),
            )
        allowance = storage * Decimal(24) * max(disk_rate, snapshot_rate)
        if projected_cost + allowance > budget_limit:
            raise HTTPException(403, "Dev Box budget allowance exhausted")
