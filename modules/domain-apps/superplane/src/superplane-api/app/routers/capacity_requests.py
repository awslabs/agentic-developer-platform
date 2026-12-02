"""One authorized serving outcome backed by original native child allocations."""

import uuid

from fastapi import APIRouter, Depends, Request
from sqlalchemy.ext.asyncio import AsyncSession

from app.database import get_session
from app.middleware.auth import get_current_org
from app.routers.proxy import DeploymentRoute
from app.schemas.capacity_request import (
    CapacityAllocationRequest,
    CapacityCreateRequest,
    CapacityPreviewRequest,
    CapacityWorkloadReceipt,
)

router = APIRouter(
    prefix="/workspaces/{workspace_id}/capacity-requests",
    tags=["capacity-requests"],
    route_class=DeploymentRoute,
)


def service():
    from app.services import capacity_requests

    return capacity_requests


@router.post("/preview")
async def preview(
    workspace_id: uuid.UUID,
    body: CapacityPreviewRequest,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().preview(request, db, org_id, workspace_id, body)


@router.post("", status_code=201)
async def create(
    workspace_id: uuid.UUID,
    body: CapacityCreateRequest,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().create(request, db, org_id, workspace_id, body)


@router.post("/{capacity_request_id}/allocations", status_code=201)
async def allocate(
    workspace_id: uuid.UUID,
    capacity_request_id: uuid.UUID,
    body: CapacityAllocationRequest,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().allocate(
        request, db, org_id, workspace_id, capacity_request_id, body
    )


@router.get("/{capacity_request_id}")
async def status(
    workspace_id: uuid.UUID,
    capacity_request_id: uuid.UUID,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().status(
        request, db, org_id, workspace_id, capacity_request_id
    )


@router.get("/{capacity_request_id}/workload")
async def workload(
    workspace_id: uuid.UUID,
    capacity_request_id: uuid.UUID,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().workload(
        request, db, org_id, workspace_id, capacity_request_id
    )


@router.post("/{capacity_request_id}/workload-receipt")
async def receipt(
    workspace_id: uuid.UUID,
    capacity_request_id: uuid.UUID,
    body: CapacityWorkloadReceipt,
    request: Request,
    org_id: uuid.UUID = Depends(get_current_org),
    db: AsyncSession = Depends(get_session),
):
    return await service().receipt(
        request, db, org_id, workspace_id, capacity_request_id, body
    )
