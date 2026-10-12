"""Lease and admission fences shared by delayed host mutations."""

import asyncio
from contextlib import asynccontextmanager, suppress
from datetime import UTC, datetime, timedelta

from sqlalchemy import func, or_, select, update
from src.shared.models.dev_box import (
    DevBox,
    DevBoxOperation,
    DevBoxPolicy,
    DevBoxTemplate,
)
from src.shared.models.onboarding import TenantMembership


async def claim(session_factory, operation_id, worker_id, actions, *, lease_seconds=60):
    async with session_factory() as db:
        generation = await db.scalar(
            update(DevBoxOperation)
            .where(
                DevBoxOperation.id == operation_id,
                DevBoxOperation.action.in_(actions),
                DevBoxOperation.status.in_(("pending", "unknown")),
                or_(DevBoxOperation.lease_expires_at.is_(None), DevBoxOperation.lease_expires_at <= datetime.now(UTC)),
            )
            .values(lease_owner=worker_id, lease_expires_at=datetime.now(UTC) + timedelta(seconds=lease_seconds),
                    retries=DevBoxOperation.retries + 1)
            .returning(DevBoxOperation.retries)
        )
        if generation is None:
            await db.rollback()
            return None
        await db.commit()
        return generation


async def current(db, operation_id, worker_id, lease_generation):
    operation = await db.scalar(
        select(DevBoxOperation).where(
            DevBoxOperation.id == operation_id,
            DevBoxOperation.lease_owner == worker_id,
            DevBoxOperation.retries == lease_generation,
            DevBoxOperation.status.in_(("pending", "unknown")),
        ).with_for_update()
    )
    if operation is None:
        return None, None, "stale_lease"
    box = await db.scalar(select(DevBox).where(DevBox.id == operation.box_id).with_for_update())
    if (box is None or box.machine_generation != operation.machine_generation
            or (box.user_id, box.org_id, box.deployment_id) != (operation.user_id, operation.org_id, operation.deployment_id)
            or box.desired_state != {"setup": "running", "start": "running", "stop": "stopped", "replace": "running", "release": "released"}.get(operation.action)):
        return operation, box, "stale_generation"
    member = await db.scalar(select(TenantMembership.id).where(
        TenantMembership.user_id == box.user_id, TenantMembership.tenant_id == box.org_id,
        TenantMembership.revoked_at.is_(None),
    ))
    if member is None:
        return operation, box, "owner_membership_revoked"
    policy = await db.scalar(select(DevBoxPolicy).where(
        DevBoxPolicy.org_id == box.org_id, DevBoxPolicy.deployment_id == box.deployment_id,
    ))
    template = await db.get(DevBoxTemplate, box.template_id)
    if not policy or not template or template.revision != box.template_revision:
        return operation, box, "entitlement_revoked"
    if operation.action in ("setup", "start", "replace"):
        if not template.approved:
            return operation, box, "entitlement_revoked"
        if (not policy.enabled or template.instance_size not in policy.allowed_sizes
                or template.disk_gb > policy.max_disk_gb):
            return operation, box, "entitlement_revoked"
        reservations = await db.scalar(select(func.count(DevBox.id)).where(
            DevBox.org_id == box.org_id, DevBox.deployment_id == box.deployment_id,
            DevBox.status != "released", DevBox.desired_state == "running",
        ))
        if reservations > policy.max_running_boxes:
            return operation, box, "quota_changed"
    return operation, box, None


def finish(operation, error=None):
    if error:
        operation.status = "unknown"
        operation.error_class = error
    operation.lease_owner = None
    operation.lease_expires_at = None


async def renew(session_factory, operation_id, worker_id, lease_generation, lease_seconds=60):
    async with session_factory() as db:
        renewed = await db.scalar(
            update(DevBoxOperation)
            .where(DevBoxOperation.id == operation_id,
                   DevBoxOperation.lease_owner == worker_id,
                   DevBoxOperation.retries == lease_generation,
                   DevBoxOperation.status.in_(("pending", "unknown")))
            .values(lease_expires_at=datetime.now(UTC) + timedelta(seconds=lease_seconds))
            .returning(DevBoxOperation.id)
        )
        await db.commit()
        return renewed is not None




@asynccontextmanager
async def maintained_lease(session_factory, operation_id, worker_id, lease_generation, lease_seconds=60):
    async def heartbeat():
        while True:
            await asyncio.sleep(lease_seconds / 3)
            if not await renew(session_factory, operation_id, worker_id, lease_generation, lease_seconds):
                return

    task = asyncio.create_task(heartbeat())
    try:
        yield
    finally:
        task.cancel()
        with suppress(asyncio.CancelledError):
            await task


async def require_access_fenced(box, action, fence=None):
    if box.auth_readiness == "unknown":
        return None
    if fence is None or await fence(box.id, box.machine_generation, action) is not True:
        return "identity_fence_required"
    return None
