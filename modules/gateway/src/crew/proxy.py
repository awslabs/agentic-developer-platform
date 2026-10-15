"""Authenticated Crew target lookup for proxy consumers."""

import os
import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.agentauth.chat_authority import current_chat_member
from src.auth.dependencies import get_current_user
from src.crew.inventory import CrewExecutorInventory
from src.crew.targets import (
    CrewLeaseFencedError,
    CrewOwner,
    CrewTargetMissingError,
    CrewTargetPolicy,
    CrewTargetResolver,
    OwnerTargetResolver,
    ResolvedCrewTarget,
)
from src.features.routes import _is_enabled, _is_enabled_strict
from src.orchestration.intake_wiring import _get_context_table
from src.shared.database import get_db, get_session_factory
from src.shared.models.organization import Organization
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["crew"])


def get_target_resolver() -> CrewTargetResolver:
    table = _get_context_table()
    if table is None:
        raise HTTPException(503, detail={"error": "crew_target_unavailable"})
    return OwnerTargetResolver(
        CrewExecutorInventory(get_session_factory()),
        table,
        deployment_id=os.environ.get("BG_DEV_BOX_DEPLOYMENT_ID", ""),
    )


async def current_crew_owner(
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CrewOwner:
    if not await current_chat_member(db, current_user.org_id, current_user.user_id, ""):
        raise HTTPException(404, detail={"error": "crew_scope_refused"}, headers={"Cache-Control": "no-store"})
    return CrewOwner(current_user.org_id, current_user.user_id)


async def active_crew_target(
    owner: Annotated[CrewOwner, Depends(current_crew_owner)],
    resolver: Annotated[CrewTargetResolver, Depends(get_target_resolver)],
) -> ResolvedCrewTarget:
    now = int(time.time())
    try:
        target = await resolver.resolve(owner, now=now)
    except CrewTargetMissingError:
        raise HTTPException(404, detail={"error": "crew_target_missing"}, headers={"Cache-Control": "no-store"}) from None
    except CrewLeaseFencedError:
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"}) from None
    if target.lease.tenant_id != owner.tenant_id or target.lease.user_id != owner.user_id:
        raise HTTPException(404, detail={"error": "crew_target_missing"}, headers={"Cache-Control": "no-store"})
    if target.health != "ready" or target.lease.expires_at <= now:
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"})
    return target


@router.get("/crew/target", response_model=ResolvedCrewTarget)
async def resolve_crew_target(target: Annotated[ResolvedCrewTarget, Depends(active_crew_target)]) -> ResolvedCrewTarget:
    return target


class CrewEnsureRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    runtime: str = "kirocrew"


def crew_dashboard_enabled() -> None:
    if not (
        _is_enabled_strict("FEATURE_CREW_DASHBOARD")
        and _is_enabled_strict("FEATURE_ASSISTANT_UI_ENABLED")
        and _is_enabled("FEATURE_CHAT_ENABLED")
        and _is_enabled_strict("CREW_PROXY_ENABLED")
        and os.environ.get("CREW_DASHBOARD_ORIGIN")
    ):
        raise HTTPException(404, detail={"error": "not_found"})


async def crew_allowed_targets(owner: CrewOwner, db: AsyncSession) -> frozenset[str]:
    settings = await db.scalar(select(Organization.settings).where(Organization.id == owner.tenant_id))
    if not isinstance(settings, dict):
        raise HTTPException(503, detail={"error": "crew_policy_unavailable"})
    try:
        return CrewTargetPolicy.from_tenant_settings(settings).allowed_targets
    except ValueError:
        raise HTTPException(503, detail={"error": "crew_policy_unavailable"}) from None


@router.get("/crew/runtime", dependencies=[Depends(crew_dashboard_enabled)])
async def crew_runtime(
    owner: Annotated[CrewOwner, Depends(current_crew_owner)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    allowed = await crew_allowed_targets(owner, db)
    return {"allowed_targets": sorted(allowed)}


@router.post("/crew/ensure", dependencies=[Depends(crew_dashboard_enabled)])
async def ensure_crew(
    body: CrewEnsureRequest,
    owner: Annotated[CrewOwner, Depends(current_crew_owner)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    if body.runtime != "kirocrew" or "eks-pod" not in await crew_allowed_targets(owner, db):
        raise HTTPException(404, detail={"error": "crew_runtime_unavailable"})
    raise HTTPException(503, detail={"error": "crew_admission_unavailable"})
