"""Review, decide and resume the original interrupted planning operation."""

import uuid

from fastapi import APIRouter, Request

from app.database import async_session_factory
from app.routers.dispatch_recovery import Decision, Resume, Review, call
from app.routers.onboarding import _composition
from app.services.provider_recovery import ProviderRecoveryService

router = APIRouter(
    prefix="/workspaces/{workspace_id}/provider-recovery", tags=["workspace-recovery"]
)


def service(request):
    return ProviderRecoveryService(async_session_factory, _composition(request))


@router.post("/review")
async def review(workspace_id: uuid.UUID, body: Review, request: Request):
    return await call(
        service(request).request(
            str(workspace_id),
            expected_version=body.expected_version,
            idempotency_key=str(body.idempotency_key),
        )
    )


@router.post("/decision")
async def decide(workspace_id: uuid.UUID, body: Decision, request: Request):
    return await call(
        service(request).decide(
            str(workspace_id), str(body.reauthorization_id), body.result
        )
    )


@router.post("/resume")
async def resume(workspace_id: uuid.UUID, body: Resume, request: Request):
    return await call(
        service(request).resume(str(workspace_id), str(body.reauthorization_id))
    )
