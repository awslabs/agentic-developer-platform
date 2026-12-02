"""Authenticated plan-approver endpoints for native DevLake closure."""

import zipfile
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.admin.config import Permission
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

from . import devlake_completion_service as service
from .devlake_completion_service import ClosurePreview, ClosureWrite
from .review_cycle import CycleBlockedError

router = APIRouter()


@router.post("/flows/{flow_id}/devlake-completion/preview")
async def preview_route(
    flow_id: Annotated[str, Path(min_length=1, max_length=36)],
    body: ClosurePreview,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await AccessControl(db).check_permission(current_user, Permission.PLAN_APPROVE, target_org_id=current_user.org_id)
    try:
        return await service.preview(db, current_user.org_id, flow_id, body)
    except (ValueError, CycleBlockedError, zipfile.BadZipFile, httpx.HTTPError):
        raise HTTPException(409, {"code": "devlake_closure_unverified"}) from None


@router.post("/flows/{flow_id}/devlake-completion/close")
async def close_route(
    flow_id: Annotated[str, Path(min_length=1, max_length=36)],
    body: ClosureWrite,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await AccessControl(db).check_permission(current_user, Permission.PLAN_APPROVE, target_org_id=current_user.org_id)
    from src.agentauth.bootstrap import BootstrapRefusedError
    from src.agentauth.human_control import authorize_human_session

    try:
        human = await authorize_human_session(current_user, db)
    except BootstrapRefusedError:
        raise HTTPException(403, "An authenticated human plan approver is required.") from None
    if human.tenant_id != current_user.org_id:
        raise HTTPException(403, "An authenticated human plan approver is required.")
    try:
        return await service.close_one(db, current_user.org_id, flow_id, body)
    except (ValueError, CycleBlockedError, zipfile.BadZipFile, httpx.HTTPError):
        raise HTTPException(409, {"code": "devlake_closure_unverified"}) from None
