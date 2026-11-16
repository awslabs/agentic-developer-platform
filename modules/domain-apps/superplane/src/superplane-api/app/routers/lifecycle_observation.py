"""Bounded observation of one retained lifecycle operation while dispatch is paused."""

import uuid
from typing import Literal

from fastapi import APIRouter, Request
from pydantic import BaseModel, ConfigDict, Field, model_validator

from app.database import async_session_factory
from app.routers.dispatch_recovery import call
from app.routers.onboarding import _composition
from app.services.lifecycle_observation import LifecycleObservationService
from app.services.preparation_cancellation import PreparationCancellationService

router = APIRouter(
    prefix="/workspaces/{workspace_id}/lifecycle-recovery/{operation_id}",
    tags=["workspace-recovery"],
)


class LifecycleObservation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    expected_version: int = Field(strict=True, ge=1)
    expected_fence: int = Field(strict=True, ge=1)


class ObservationContinuation(BaseModel):
    model_config = ConfigDict(extra="forbid")
    kind: Literal["expired-unbound"] | None = None
    predecessor_invocation_id: str = Field(pattern=r"^domain-[a-f0-9]{32}$")
    expected_workload_uid: uuid.UUID | None = None
    expected_credential_epoch: int = Field(strict=True, ge=1)
    audit_id: uuid.UUID | None = None
    audit_at: str | None = Field(default=None, min_length=20, max_length=40)

    @model_validator(mode="after")
    def observation_boundary(self):
        evidence = (self.expected_workload_uid, self.audit_id, self.audit_at)
        if self.kind == "expired-unbound":
            if self.expected_credential_epoch != 1 or any(
                value is not None for value in evidence
            ):
                raise ValueError(
                    "unbound observation cannot carry workload or exit evidence"
                )
        elif any(value is None for value in evidence):
            raise ValueError(
                "bound observation requires its workload and exit evidence"
            )
        return self


class ObserveLifecycle(LifecycleObservation):
    observation_continuation: ObservationContinuation | None = None


@router.post("/observe")
async def observe(
    workspace_id: uuid.UUID,
    operation_id: uuid.UUID,
    body: ObserveLifecycle,
    request: Request,
):
    service = LifecycleObservationService(async_session_factory, _composition(request))
    return await call(
        service.observe(
            str(workspace_id),
            str(operation_id),
            expected_version=body.expected_version,
            expected_fence=body.expected_fence,
            observation_continuation=body.observation_continuation.model_dump(
                mode="json", exclude_none=True
            )
            if body.observation_continuation
            else None,
        )
    )


@router.post("/cancel-unstarted-preparation")
async def cancel_unstarted_preparation(
    workspace_id: uuid.UUID,
    operation_id: uuid.UUID,
    body: LifecycleObservation,
    request: Request,
):
    service = PreparationCancellationService(
        async_session_factory, _composition(request)
    )
    return await call(
        service.cancel(
            str(workspace_id),
            str(operation_id),
            expected_version=body.expected_version,
            expected_fence=body.expected_fence,
        )
    )
