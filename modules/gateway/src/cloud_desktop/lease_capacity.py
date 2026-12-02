"""Conservative, unsettled exposure for short renewable infrastructure allowances.

No estimates enter the usage ledger. Lock observation rows before reading charges,
so a concurrent metering transaction cannot advance an anchor behind an older sum.
The deployment admission lock must already be held by the caller.
"""

from datetime import UTC, datetime
from decimal import Decimal

from fastapi import HTTPException
from sqlalchemy import func, select

from src.shared.models.dev_box import DevBox, DevBoxOperation, DevBoxPolicy, DevBoxResource, DevBoxUsage


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value.astimezone(UTC)


def hours(start, end):
    return max(Decimal(0), Decimal(str((utc(end) - utc(start)).total_seconds())) / Decimal(3600))


def refused():
    raise HTTPException(403, "Dev Box lease renewal requires complete, current infrastructure accounting")


async def retired_snapshot_allowance(db, resource, policy, now):
    """Bound a closed observation gap without claiming it was metered usage.

    The snapshot observer records ``missing`` and ``verified_deleted`` together
    only after two provider not-found observations. Its final observation is a
    durable upper bound, unlike a cleanup flag with no observation timestamp.
    Keep the gap for cost reporting; reserve its uncovered duration at the
    highest known rate. The creation prefix is reserved separately below.
    """
    if (
        resource.resource_kind != "snapshot"
        or resource.deletion_state != "verified_deleted"
        or resource.last_observed_state != "missing"
        or resource.retention_state != "deleted"
        or not resource.provider_resource_id.startswith("snap-")
        or resource.snapshot_created_at is None
        or resource.last_observed_at is None
        or resource.size_gb is None
        or resource.size_gb <= 0
    ):
        refused()
    created, gap, end = utc(resource.snapshot_created_at), utc(resource.coverage_gap_at), utc(resource.last_observed_at)
    if not created <= gap <= end <= utc(now):
        refused()
    intervals = (
        await db.execute(
            select(DevBoxUsage.interval_start, DevBoxUsage.interval_end, DevBoxUsage.rate_usd)
            .where(DevBoxUsage.resource_id == resource.id)
            .order_by(DevBoxUsage.interval_start)
        )
    ).all()
    rates = [resource.last_rate_usd, policy.snapshot_gb_hour_rate_usd, *(row.rate_usd for row in intervals)]
    if any(rate is None or not rate.is_finite() or rate <= 0 for rate in rates):
        refused()
    rate = max(rates)
    first = utc(intervals[0].interval_start) if intervals else end
    if not created <= first <= end:
        refused()
    cursor = max(gap, first)
    uncovered = Decimal(0)
    for interval in intervals:
        start, stop = utc(interval.interval_start), utc(interval.interval_end)
        if not created <= start < stop <= end:
            refused()
        if start > cursor:
            uncovered += hours(cursor, start)
        cursor = max(cursor, stop)
    uncovered += hours(cursor, end)
    return rate, uncovered * resource.size_gb * rate


async def lease_exposure(db, deployment, *, now, candidate_policy=None, candidate_box_id=None, candidate_expiry=None):
    resources = list(
        (
            await db.scalars(
                select(DevBoxResource)
                .where(
                    DevBoxResource.deployment_id == deployment,
                    DevBoxResource.resource_kind.in_(("instance", "workspace_disk", "snapshot")),
                )
                .order_by(DevBoxResource.id)
                .with_for_update()
            )
        ).all()
    )
    policies = {
        row.org_id: row
        for row in (
            await db.scalars(
                select(DevBoxPolicy).where(
                    DevBoxPolicy.deployment_id == deployment,
                )
            )
        ).all()
    }
    boxes = {row.id: row for row in (await db.scalars(select(DevBox).where(DevBox.deployment_id == deployment))).all()}
    totals = {org: [Decimal(0), Decimal(0)] for org in policies}
    for org, kind, cost, units in (
        await db.execute(
            select(
                DevBoxUsage.org_id,
                DevBoxResource.resource_kind,
                func.sum(DevBoxUsage.cost_usd),
                func.sum(DevBoxUsage.units),
            )
            .join(DevBoxResource, DevBoxResource.id == DevBoxUsage.resource_id)
            .where(
                DevBoxUsage.deployment_id == deployment,
            )
            .group_by(DevBoxUsage.org_id, DevBoxResource.resource_kind)
        )
    ).all():
        total = totals.setdefault(org, [Decimal(0), Decimal(0)])
        total[1] += cost or 0
        if kind == "instance":
            total[0] += units or 0
    instance_resources = {}
    retired_snapshot_rates = {}
    pending_boxes = set()
    for box in boxes.values():
        if box.status in ("requested", "provisioning") and box.lease_expires_at and utc(box.lease_expires_at) > now:
            pending_boxes.add(box.id)
    for resource in resources:
        box = boxes.get(resource.box_id)
        policy = policies.get(resource.org_id)
        if box is None or policy is None:
            refused()
        if resource.coverage_gap_at is not None:
            rate, allowance = await retired_snapshot_allowance(db, resource, policy, now)
            retired_snapshot_rates[resource.id] = rate
            totals[resource.org_id][1] += allowance
        if resource.resource_kind == "instance":
            instance_resources[(resource.box_id, resource.machine_generation)] = resource
        if resource.deletion_state == "verified_deleted":
            continue
        if box.id in pending_boxes and (resource.provider_resource_id.startswith("intent:") or resource.last_observed_at is None):
            continue  # The full current admission interval is reserved below.
        if (
            resource.provider_resource_id.startswith("intent:")
            or resource.last_observed_at is None
            or resource.last_observed_state not in ("running", "stopped", "terminated", "present")
            or resource.last_rate_usd is None
            or resource.last_rate_usd <= 0
        ):
            refused()
        # A missed/provider-failed observation must not fund another unattended window.
        if not 0 <= (utc(now) - utc(resource.last_observed_at)).total_seconds() <= 300:
            refused()
        if resource.last_observed_state not in ("running", "present"):
            continue
        multiplier = 1 if resource.resource_kind == "instance" else resource.size_gb
        if multiplier is None or multiplier <= 0:
            refused()
        tail = hours(resource.last_observed_at, now) * multiplier
        totals[box.org_id][1] += tail * resource.last_rate_usd
        if resource.resource_kind == "instance":
            totals[box.org_id][0] += tail

    # Initial/restart observation begins the settled ledger. Keep the unobserved
    # admission-to-first-coverage prefix reserved (never reported as actual usage).
    operations = list(
        (
            await db.scalars(
                select(DevBoxOperation)
                .where(
                    DevBoxOperation.deployment_id == deployment,
                    DevBoxOperation.action.in_(("setup", "start", "replace", "stop", "release")),
                )
                .order_by(DevBoxOperation.box_id, DevBoxOperation.created_at)
            )
        ).all()
    )
    epochs = {}
    for operation in operations:
        epochs.setdefault(operation.box_id, []).append(operation)
    for resource in resources:
        if resource.resource_kind == "instance":
            continue
        if resource.resource_kind == "snapshot":
            anchor = resource.snapshot_created_at
        else:
            starts = [
                item.created_at
                for item in epochs.get(resource.box_id, [])
                if item.machine_generation == resource.machine_generation and item.action in ("setup", "replace")
            ]
            anchor = min(starts) if starts else None
        if anchor is None:
            refused()
        first = await db.scalar(select(func.min(DevBoxUsage.interval_start)).where(DevBoxUsage.resource_id == resource.id))
        if first is None:
            first = resource.last_observed_at
        if first is None:
            if resource.box_id not in pending_boxes:
                refused()
            first = now
        rate = retired_snapshot_rates.get(resource.id, resource.last_rate_usd)
        if rate is None and resource.box_id in pending_boxes:
            policy = policies[resource.org_id]
            rate = policy.disk_gb_hour_rate_usd if resource.resource_kind == "workspace_disk" else policy.snapshot_gb_hour_rate_usd
        if resource.size_gb is None or rate is None or resource.size_gb <= 0 or rate <= 0:
            refused()
        totals[resource.org_id][1] += hours(anchor, first) * resource.size_gb * rate
    for box_id, items in epochs.items():
        for index, operation in enumerate(items):
            if operation.action not in ("setup", "start", "replace"):
                continue
            resource = instance_resources.get((box_id, operation.machine_generation))
            if resource is None:
                continue  # Pending/unobserved owners are refused below, not assumed free.
            end = utc(items[index + 1].created_at) if index + 1 < len(items) else utc(now)
            start = utc(operation.created_at)
            first = await db.scalar(
                select(func.min(DevBoxUsage.interval_start)).where(
                    DevBoxUsage.resource_id == resource.id,
                    DevBoxUsage.interval_end > start,
                    DevBoxUsage.interval_start < end,
                )
            )
            if first is None:
                if resource.last_observed_at is None:
                    if box_id not in pending_boxes:
                        refused()
                    first = end
                else:
                    first = min(utc(resource.last_observed_at), end)
            prefix = hours(start, min(utc(first), end))
            rate = resource.last_rate_usd
            if rate is None and box_id in pending_boxes:
                rate = policies[operation.org_id].instance_hour_rate_usd
            if prefix and (rate is None or rate <= 0):
                refused()
            totals[operation.org_id][0] += prefix
            totals[operation.org_id][1] += prefix * (rate or 0)

    for box in boxes.values():
        pending = box.lease_renewal or {}
        pending_expiry = pending.get("expires_at", 0)
        if type(pending_expiry) is not int:
            refused()
        pending_expiry = datetime.fromtimestamp(pending_expiry, UTC)
        running = box.status != "released" and (box.desired_state == "running" or box.observed_state not in ("stopped", "terminated"))
        if not running and pending_expiry <= now and box.id != candidate_box_id:
            continue
        policy = policies.get(box.org_id)
        resource = instance_resources.get((box.id, box.machine_generation))
        if box.id in pending_boxes:
            expiry = max(utc(box.lease_expires_at), pending_expiry)
            interval = hours(now, expiry)
            if resource is None:
                starts = [operation for operation in epochs.get(box.id, []) if operation.action in ("setup", "start", "replace")]
                start = starts[-1].created_at if starts else box.created_at
                interval += hours(start, now)
            totals[box.org_id][0] += interval
            rate = max(policy.instance_hour_rate_usd, resource.last_rate_usd or 0) if resource else policy.instance_hour_rate_usd
            totals[box.org_id][1] += interval * rate
            continue
        if policy is None or resource is None or resource.last_rate_usd is None or resource.last_rate_usd <= 0 or box.lease_expires_at is None:
            refused()
        expiry = max(utc(box.lease_expires_at) if running else now, pending_expiry)
        if box.id == candidate_box_id and candidate_expiry is not None:
            expiry = max(expiry, candidate_expiry)
        remaining = hours(now, expiry)
        totals[box.org_id][0] += remaining
        # The observed rate covers a fallback instance; never price it at a cheaper preferred rate.
        totals[box.org_id][1] += remaining * max(resource.last_rate_usd, policy.instance_hour_rate_usd or 0)
    if candidate_policy is not None and candidate_box_id is None:
        remaining = hours(now, candidate_expiry)
        totals[candidate_policy.org_id][0] += remaining
        totals[candidate_policy.org_id][1] += remaining * candidate_policy.instance_hour_rate_usd
    return totals
