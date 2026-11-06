"""Admission-only platform-wide Smart Endpoint administration."""

import hashlib
import json
from datetime import UTC, datetime
from typing import Annotated, Literal

from fastapi import APIRouter, Depends, Header, HTTPException, status
from pydantic import BaseModel, ConfigDict, field_serializer
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.models.organization import User
from src.shared.models.smart_endpoint import SmartEndpointEvent, SmartEndpointOperation
from src.shared.schemas.auth import TokenContext

from .state import SmartEndpointState, current_state

router = APIRouter(prefix="/admin/smart-endpoint", tags=["smart-endpoint"])


class OperationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    action: Literal["enable", "disable"]


class OperationResponse(BaseModel):
    id: str
    action: str
    status: str
    progress: str
    actor_user_id: str
    error_class: str | None
    created_at: datetime
    completed_at: datetime | None

    @field_serializer("created_at", "completed_at")
    def serialize_timestamp(self, value: datetime | None) -> str | None:
        return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC).isoformat().replace("+00:00", "Z") if value else None


class EventResponse(BaseModel):
    id: str
    operation_id: str
    event_type: str
    created_at: datetime


class StatusResponse(BaseModel):
    desired: str
    observed: str
    active_operation_id: str | None
    events: list[EventResponse]


async def replay(db: AsyncSession, key: str, request_digest: str) -> SmartEndpointOperation | None:
    operation = await db.scalar(select(SmartEndpointOperation).where(SmartEndpointOperation.idempotency_key == key))
    if operation is not None and operation.request_digest != request_digest:
        raise HTTPException(409, "Idempotency key has a different request")
    return operation


@router.get("", response_model=StatusResponse)
async def get_status(
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    AccessControl(db).require_platform_admin(current_user)
    state: SmartEndpointState = await current_state(db)
    events = (
        await db.scalars(select(SmartEndpointEvent).order_by(SmartEndpointEvent.created_at.desc(), SmartEndpointEvent.id.desc()).limit(20))
    ).all()
    return {"desired": state.desired, "observed": state.observed, "active_operation_id": state.active_operation_id, "events": events}


@router.post("/operations", response_model=OperationResponse, status_code=status.HTTP_202_ACCEPTED)
async def admit_operation(
    request: OperationRequest,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
    idempotency_key: Annotated[str, Header(min_length=1, max_length=128)],
) -> SmartEndpointOperation:
    AccessControl(db).require_platform_admin(current_user)
    actor_user_id = await db.scalar(select(User.id).where(User.cognito_sub == current_user.user_id))
    if actor_user_id is None:
        raise HTTPException(403, "Platform administrator account not registered")
    request_digest = hashlib.sha256(json.dumps(request.model_dump(), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    previous = await replay(db, idempotency_key, request_digest)
    if previous is not None:
        return previous
    active = await db.scalar(select(SmartEndpointOperation.id).where(SmartEndpointOperation.status.in_(("pending", "unknown"))).limit(1))
    if active is not None:
        raise HTTPException(409, "A Smart Endpoint operation is already active")
    operation = SmartEndpointOperation(
        action=request.action,
        idempotency_key=idempotency_key,
        request_digest=request_digest,
        actor_user_id=actor_user_id,
    )
    db.add(operation)
    try:
        await db.flush()
        db.add(SmartEndpointEvent(operation_id=operation.id, event_type=f"{request.action}_admitted"))
        await db.commit()
    except IntegrityError:
        await db.rollback()
        previous = await replay(db, idempotency_key, request_digest)
        if previous is not None:
            return previous
        raise HTTPException(409, "A Smart Endpoint operation is already active") from None
    return operation
