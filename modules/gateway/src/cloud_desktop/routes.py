"""Admission-only owner API; provider reconciliation is a separate service."""

import hashlib
import json
import os
import secrets
from datetime import UTC, datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Body, Depends, Header, HTTPException, Response, status
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import func, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.middleware import get_current_user_context
from src.cloud_desktop.capacity import check_capacity
from src.cloud_desktop.status import infrastructure_status
from src.shared.database import get_db
from src.shared.identity.workspaces import workspace_user
from src.shared.models.base import new_uuid
from src.shared.models.dev_box import (
    DevBox,
    DevBoxAccessSession,
    DevBoxDevice,
    DevBoxEvent,
    DevBoxInstance,
    DevBoxOperation,
    DevBoxPolicy,
    DevBoxResource,
    DevBoxTemplate,
)
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/cloud-desktops", tags=["cloud-desktops"])


class SetupRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    template: str = Field(min_length=1, max_length=128)
    profile: str = Field(min_length=1, max_length=128)


class HostEnrollmentRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    public_key_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ReleaseRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    workspace_retention: Literal["retain", "delete"]


class ActivityRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    kind: Literal["host", "assistant"]
    busy: bool = False


class OperationResponse(BaseModel):
    contract_version: Literal[1] = 1
    desktop_id: str
    operation_id: str
    status: str
    progress: str
    error_class: str | None = None


def deployment_id() -> str:
    value = os.getenv("BG_DEV_BOX_DEPLOYMENT_ID", "")
    if not value or len(value) > 128:
        raise HTTPException(403, "Dev Box admission is disabled")
    return value


async def owner(db: AsyncSession, context: TokenContext) -> str:
    if context.account_type != "human" or not context.org_id:
        raise HTTPException(403, "An active owner membership is required")
    user = await workspace_user(db, context.user_id, context.org_id, username=context.cognito_username)
    if not user or user.is_shadow:
        raise HTTPException(403, "An active owner membership is required")
    return user.id


def scope(box: DevBox) -> dict:
    return dict(box_id=box.id, user_id=box.user_id, org_id=box.org_id, deployment_id=box.deployment_id, machine_generation=box.machine_generation)


def receipt(operation: DevBoxOperation) -> OperationResponse:
    return OperationResponse(
        desktop_id=operation.box_id,
        operation_id=operation.id,
        status=operation.status,
        progress=operation.progress,
        error_class=operation.error_class,
    )


def digest(action: str, data: dict) -> str:
    return hashlib.sha256(json.dumps({"action": action, **data}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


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
    ):
        raise HTTPException(403, "Dev Box policy is disabled or incomplete")
    return policy


async def replay(db: AsyncSession, user_id: str, org_id: str, deployment: str, key: str, request_digest: str) -> DevBoxOperation | None:
    operation = await db.scalar(
        select(DevBoxOperation).where(
            DevBoxOperation.user_id == user_id,
            DevBoxOperation.org_id == org_id,
            DevBoxOperation.deployment_id == deployment,
            DevBoxOperation.idempotency_key == key,
        )
    )
    if operation and operation.request_digest != request_digest:
        raise HTTPException(409, "Idempotency key has a different request")
    return operation


async def owned_box(db: AsyncSession, desktop_id: str, user_id: str, org_id: str, deployment: str, *, lock: bool = False) -> DevBox:
    query = select(DevBox).where(DevBox.id == desktop_id, DevBox.user_id == user_id, DevBox.org_id == org_id, DevBox.deployment_id == deployment)
    box = await db.scalar(query.with_for_update() if lock else query)
    if box is None:
        raise HTTPException(404, "Desktop not found")
    return box


async def save_operation(
    db: AsyncSession, box: DevBox, action: str, key: str, request_digest: str, retention_choice: str | None = None
) -> DevBoxOperation:
    operation_id = new_uuid()
    operation = DevBoxOperation(
        id=operation_id,
        **scope(box),
        action=action,
        idempotency_key=key,
        request_digest=request_digest,
        actor_user_id=box.user_id,
        provider_token=digest("provider", {"operation_id": operation_id}),
        retention_choice=retention_choice,
        status="pending",
    )
    db.add(operation)
    try:
        await db.flush()
        db.add(DevBoxEvent(id=new_uuid(), **scope(box), operation_id=operation.id, event_type=f"{action}_admitted"))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, "A desktop operation is already active") from None
    return operation


@router.post("", response_model=OperationResponse, status_code=status.HTTP_202_ACCEPTED)
async def setup(
    request: SetupRequest,
    idempotency_key: str = Header(min_length=1, max_length=128),
    context: TokenContext = Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
):
    deployment = deployment_id()
    user_id = await owner(db, context)
    policy = await policy_for_update(db, context.org_id, deployment)
    request_digest = digest("setup", request.model_dump())
    previous = await replay(db, user_id, context.org_id, deployment, idempotency_key, request_digest)
    if previous:
        return receipt(previous)
    template = await db.scalar(
        select(DevBoxTemplate)
        .where(DevBoxTemplate.name == request.template, DevBoxTemplate.profile == request.profile, DevBoxTemplate.approved.is_(True))
        .order_by(DevBoxTemplate.revision.desc(), DevBoxTemplate.id)
    )
    if not template or template.instance_size not in policy.allowed_sizes or not 0 < template.disk_gb <= policy.max_disk_gb:
        raise HTTPException(403, "Template or requested capacity is not permitted")
    existing = await db.scalar(
        select(DevBox.id).where(
            DevBox.user_id == user_id, DevBox.org_id == context.org_id, DevBox.deployment_id == deployment, DevBox.status != "released"
        )
    )
    if existing:
        raise HTTPException(409, "A desktop is already reserved for this owner")
    await check_capacity(db, policy, deployment, new_box=True, requested_disk_gb=template.disk_gb)
    box = DevBox(
        id=new_uuid(),
        user_id=user_id,
        org_id=context.org_id,
        deployment_id=deployment,
        template_id=template.id,
        template_revision=template.revision,
        profile=template.profile,
        status="requested",
        desired_state="running",
        observed_state="unknown",
        machine_generation=1,
        last_activity_at=datetime.now(UTC),
        lease_expires_at=datetime.now(UTC) + timedelta(minutes=policy.max_lease_minutes),
    )
    db.add(box)
    return receipt(await save_operation(db, box, "setup", idempotency_key, request_digest))


async def box_response(db: AsyncSession, box: DevBox) -> dict:
    return {
        "contract_version": 1,
        "desktop_id": box.id,
        "status": box.status,
        "desired_state": box.desired_state,
        "observed_state": box.observed_state,
        "machine_generation": box.machine_generation,
        "template_revision": box.template_revision,
        "profile": box.profile,
        "lease_expires_at": box.lease_expires_at,
        "infrastructure_cost": await infrastructure_status(db, box),
    }


@router.get("")
async def list_desktops(context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    deployment = deployment_id()
    user_id = await owner(db, context)
    boxes = await db.scalars(select(DevBox).where(DevBox.user_id == user_id, DevBox.org_id == context.org_id, DevBox.deployment_id == deployment))
    return {"contract_version": 1, "items": [await box_response(db, box) for box in boxes]}


@router.get("/policy")
async def get_policy_status(context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    deployment = deployment_id()
    user_id = await owner(db, context)
    try:
        policy = await policy_for_update(db, context.org_id, deployment)
        existing = await db.scalar(
            select(DevBox.id).where(
                DevBox.user_id == user_id,
                DevBox.org_id == context.org_id,
                DevBox.deployment_id == deployment,
                DevBox.status != "released",
            )
        )
        if existing:
            raise HTTPException(409, "A desktop is already reserved for this owner")
        candidates = list(
            (
                await db.scalars(
                    select(DevBoxTemplate)
                    .where(
                        DevBoxTemplate.approved.is_(True),
                        DevBoxTemplate.disk_gb > 0,
                        DevBoxTemplate.disk_gb <= policy.max_disk_gb,
                    )
                    .order_by(DevBoxTemplate.disk_gb, DevBoxTemplate.id)
                )
            ).all()
        )
        template = next((item for item in candidates if item.instance_size in policy.allowed_sizes), None)
        if template is None:
            raise HTTPException(403, "No approved Dev Box template is available")
        await check_capacity(db, policy, deployment, new_box=True, requested_disk_gb=template.disk_gb)
    except HTTPException as error:
        return {"contract_version": 1, "admission_allowed": False, "reason": error.detail}
    return {"contract_version": 1, "admission_allowed": True, "reason": None}


@router.get("/{desktop_id}")
async def get_desktop(desktop_id: str, context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    deployment = deployment_id()
    user_id = await owner(db, context)
    return await box_response(db, await owned_box(db, desktop_id, user_id, context.org_id, deployment))


@router.post("/{desktop_id}/host-enrollment", status_code=201)
async def approve_host_enrollment(
    desktop_id: str,
    body: HostEnrollmentRequest,
    response: Response,
    context: TokenContext = Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
):
    from src.cloud_desktop.host_identity import current_host

    deployment = deployment_id()
    user_id = await owner(db, context)
    box = await owned_box(db, desktop_id, user_id, context.org_id, deployment, lock=True)
    instance = await db.scalar(
        select(DevBoxInstance).where(
            DevBoxInstance.box_id == box.id,
            DevBoxInstance.machine_generation == box.machine_generation,
        )
    )
    if (
        instance is None
        or await current_host(
            db,
            box_id=box.id,
            generation=box.machine_generation,
            provider_instance_id=instance.provider_instance_id,
            user_id=user_id,
            org_id=box.org_id,
            deployment_id=deployment,
            owner=context,
        )
        is None
    ):
        raise HTTPException(409, "Current host has not been verified")
    now = datetime.now(UTC)
    existing = await db.scalar(
        select(DevBoxDevice).where(
            DevBoxDevice.box_id == box.id,
            DevBoxDevice.machine_generation == box.machine_generation,
            DevBoxDevice.enrollment_consumed_at.is_(None),
            DevBoxDevice.revoked_at.is_(None),
            DevBoxDevice.enrollment_expires_at > now,
        )
    )
    if existing is not None:
        raise HTTPException(409, "A host enrollment is pending")
    active = await db.scalar(
        select(DevBoxAccessSession.id).where(
            DevBoxAccessSession.box_id == box.id,
            DevBoxAccessSession.machine_generation == box.machine_generation,
            DevBoxAccessSession.terminated_at.is_(None),
            DevBoxAccessSession.expires_at > now,
        )
    )
    if active is not None:
        raise HTTPException(409, "A host run is already active")
    challenge = secrets.token_urlsafe(32)
    device = DevBoxDevice(
        id=new_uuid(),
        **scope(box),
        instance_id=instance.id,
        public_key_digest=body.public_key_digest,
        enrollment_digest=hashlib.sha256(challenge.encode()).hexdigest(),
        enrollment_expires_at=now + timedelta(minutes=5),
        auth_epoch=0,
    )
    db.add(device)
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"device_id": device.id, "challenge": challenge, "expires_at": device.enrollment_expires_at.isoformat()}


@router.get("/{desktop_id}/operations/{operation_id}")
async def get_operation(
    desktop_id: str, operation_id: str, context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)
):
    deployment = deployment_id()
    user_id = await owner(db, context)
    await owned_box(db, desktop_id, user_id, context.org_id, deployment)
    operation = await db.scalar(
        select(DevBoxOperation).where(
            DevBoxOperation.id == operation_id,
            DevBoxOperation.box_id == desktop_id,
            DevBoxOperation.user_id == user_id,
            DevBoxOperation.org_id == context.org_id,
            DevBoxOperation.deployment_id == deployment,
        )
    )
    if not operation:
        raise HTTPException(404, "Operation not found")
    return receipt(operation)


@router.post("/{desktop_id}/activity", status_code=status.HTTP_202_ACCEPTED)
async def report_activity(
    desktop_id: str, request: ActivityRequest, context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)
):
    deployment = deployment_id()
    user_id = await owner(db, context)
    box = await owned_box(db, desktop_id, user_id, context.org_id, deployment, lock=True)
    now = datetime.now(UTC)
    if box.lease_expires_at and box.lease_expires_at.replace(tzinfo=UTC) <= now:
        raise HTTPException(409, "Desktop lease expired")
    pending = await db.scalar(
        select(DevBoxOperation)
        .where(
            DevBoxOperation.box_id == box.id,
            DevBoxOperation.action == "stop",
            DevBoxOperation.status.in_(("pending", "unknown")),
        )
        .with_for_update()
    )
    if box.status == "released" or (box.desired_state != "running" and not pending):
        raise HTTPException(409, "Desktop is not available for activity")
    if pending:
        if not pending.idempotency_key.startswith("auto-stop:") or pending.progress != "admitted":
            raise HTTPException(409, "Stop already in progress")
        pending.status = "failed"
        pending.error_class = "superseded_by_activity"
        box.desired_state = "running"
    if request.kind == "host":
        box.last_activity_at = now
    else:
        box.assistant_activity_at = now
        box.assistant_busy_until_at = now + timedelta(minutes=15) if request.busy else None
    await db.commit()
    return {"contract_version": 1, "accepted": True}


@router.post("/{desktop_id}/{action}", response_model=OperationResponse, status_code=status.HTTP_202_ACCEPTED)
async def change_state(
    desktop_id: str,
    action: Literal["start", "stop", "replace", "release"],
    request: ReleaseRequest | None = Body(default=None),
    idempotency_key: str = Header(min_length=1, max_length=128),
    context: TokenContext = Depends(get_current_user_context),
    db: AsyncSession = Depends(get_db),
):
    deployment = deployment_id()
    user_id = await owner(db, context)
    policy = await policy_for_update(db, context.org_id, deployment) if action in ("start", "replace") else None
    box = await owned_box(db, desktop_id, user_id, context.org_id, deployment, lock=True)
    if action == "release" and request is None:
        raise HTTPException(422, "An explicit workspace retention choice is required")
    if action != "release" and request is not None:
        raise HTTPException(422, "Retention choice is only valid for release")
    request_digest = digest(action, {"desktop_id": desktop_id, **(request.model_dump() if request else {})})
    previous = await replay(db, user_id, context.org_id, deployment, idempotency_key, request_digest)
    if previous:
        return receipt(previous)
    if box.status == "released":
        raise HTTPException(409, "Desktop was released")
    active = await db.scalar(select(DevBoxOperation.id).where(DevBoxOperation.box_id == box.id, DevBoxOperation.status.in_(["pending", "unknown"])))
    if active:
        raise HTTPException(409, "A desktop operation is already active")
    if action in ("stop", "release"):
        from src.cloud_desktop.host_fencing import fence_host

        await fence_host(db, box)
    if policy is not None:
        await check_capacity(db, policy, deployment, new_box=False)
        box.lease_expires_at = datetime.now(UTC) + timedelta(minutes=policy.max_lease_minutes)
        box.last_activity_at = datetime.now(UTC)
    if action == "replace":
        disk = await db.scalar(
            select(DevBoxResource).where(
                DevBoxResource.box_id == box.id,
                DevBoxResource.resource_kind == "workspace_disk",
                DevBoxResource.encrypted.is_(True),
                DevBoxResource.retention_state == "retained",
                DevBoxResource.provider_resource_id.like("vol-%"),
            )
        )
        if box.status != "stopped" or box.observed_state != "stopped" or box.auth_readiness not in ("unknown", "fenced") or disk is None:
            raise HTTPException(409, "Stop and verify the owned workspace before replacement")
        from src.cloud_desktop.host_fencing import fence_host

        await fence_host(db, box)
        box.machine_generation += 1
        box.observed_state = "unknown"
        box.status = "requested"
    if action == "release" and request.workspace_retention == "delete":
        resources = await db.scalars(select(DevBoxResource).where(DevBoxResource.box_id == box.id))
        for resource in resources:
            if resource.retention_state == "retained":
                resource.retention_state = "delete_requested"
    box.desired_state = {"start": "running", "stop": "stopped", "replace": "running", "release": "released"}[action]
    return receipt(
        await save_operation(
            db,
            box,
            action,
            idempotency_key,
            request_digest,
            retention_choice=request.workspace_retention if request else None,
        )
    )


@router.get("/{desktop_id}/resources")
async def get_resources(desktop_id: str, context: TokenContext = Depends(get_current_user_context), db: AsyncSession = Depends(get_db)):
    deployment = deployment_id()
    user_id = await owner(db, context)
    await owned_box(db, desktop_id, user_id, context.org_id, deployment)
    resources = await db.scalars(
        select(DevBoxResource)
        .where(
            DevBoxResource.box_id == desktop_id,
            DevBoxResource.user_id == user_id,
            DevBoxResource.org_id == context.org_id,
            DevBoxResource.deployment_id == deployment,
        )
        .order_by(DevBoxResource.id)
    )
    return {
        "contract_version": 1,
        "items": [
            {
                "resource_id": resource.id,
                "resource_kind": resource.resource_kind,
                "provider_resource_id": resource.provider_resource_id,
                "machine_generation": resource.machine_generation,
                "retention_state": resource.retention_state,
                "deletion_state": resource.deletion_state,
                "encrypted": resource.encrypted,
                "size_gb": resource.size_gb,
            }
            for resource in resources
        ],
    }
