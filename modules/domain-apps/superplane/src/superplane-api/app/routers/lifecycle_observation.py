"""Bounded observation of one retained lifecycle operation while dispatch is paused."""

import uuid

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field

from app.database import async_session_factory
from app.routers.dispatch_recovery import call
from app.routers.onboarding import _composition
from app.services.lifecycle_observation import LifecycleObservationService

router = APIRouter(
    prefix="/workspaces/{workspace_id}/lifecycle-recovery/{operation_id}",
    tags=["workspace-recovery"],
)


class LifecycleObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=1)
    expected_fence: int = Field(strict=True, ge=1)


@router.post("/observe")
async def observe(
    workspace_id: uuid.UUID,
    operation_id: uuid.UUID,
    body: LifecycleObservation,
    request: Request,
):
    service = LifecycleObservationService(async_session_factory, _composition(request))
    return await call(
        service.observe(
            str(workspace_id),
            str(operation_id),
            expected_version=body.expected_version,
            expected_fence=body.expected_fence,
        )
    )
