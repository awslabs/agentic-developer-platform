"""Authenticated Crew target lookup for proxy consumers."""

import time
from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from src.agentauth.chat_authority import current_chat_member
from src.auth.dependencies import get_current_user
from src.crew.inventory import CrewExecutorInventory
from src.crew.targets import CrewLeaseFencedError, CrewOwner, CrewTargetResolver, EksPodTarget, ResolvedCrewTarget
from src.orchestration.intake_wiring import _get_context_table
from src.shared.database import get_db, get_session_factory
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["crew"])


def get_target_resolver() -> CrewTargetResolver:
    table = _get_context_table()
    if table is None:
        raise HTTPException(503, detail={"error": "crew_target_unavailable"})
    return EksPodTarget(CrewExecutorInventory(get_session_factory()), table)


async def current_crew_owner(
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> CrewOwner:
    if not await current_chat_member(db, current_user.org_id, current_user.user_id, ""):
        raise HTTPException(404, detail={"error": "crew_scope_refused"}, headers={"Cache-Control": "no-store"})
    return CrewOwner(current_user.org_id, current_user.user_id)


@router.get("/crew/target", response_model=ResolvedCrewTarget)
async def resolve_crew_target(
    owner: Annotated[CrewOwner, Depends(current_crew_owner)],
    resolver: Annotated[CrewTargetResolver, Depends(get_target_resolver)],
) -> ResolvedCrewTarget:
    try:
        return await resolver.resolve(owner, now=int(time.time()))
    except CrewLeaseFencedError:
        raise HTTPException(409, detail={"error": "lease_fenced"}, headers={"Cache-Control": "no-store"}) from None
