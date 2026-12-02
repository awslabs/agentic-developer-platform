"""Self-service Smart Endpoint preferences for the authenticated principal."""

from typing import Annotated, Literal

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, ConfigDict, StrictBool
from sqlalchemy import select
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.dialects.sqlite import insert as sqlite_insert
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.persona_models import service as persona_service
from src.admin.persona_models.self_routes import _resolve_caller, get_persona_model_current_user
from src.admin.smart_endpoint.state import current_state
from src.shared.database import get_db
from src.shared.models.base import utcnow
from src.shared.models.smart_endpoint import SmartEndpointPreference
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/me/smart-endpoint", tags=["smart-endpoint"])


class PreferenceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    persona_key: Literal["claude-code"]
    enabled: StrictBool


async def caller(db: AsyncSession, current_user: TokenContext) -> tuple[str, str]:
    try:
        kind, _source, principal_id = await _resolve_caller(db, current_user)
    except persona_service.PreferenceRejectedError as exc:
        raise HTTPException(status_code=422, detail={"reason": exc.reason, "message": exc.message}) from exc
    return kind, principal_id


async def get_preference(db: AsyncSession, *, org_id: str, kind: str, principal_id: str) -> SmartEndpointPreference | None:
    return await db.scalar(
        select(SmartEndpointPreference).where(
            SmartEndpointPreference.org_id == org_id,
            SmartEndpointPreference.principal_kind == kind,
            SmartEndpointPreference.principal_id == principal_id,
            SmartEndpointPreference.persona_key == "claude-code",
        )
    )


@router.get("")
async def get_my_preference(
    current_user: Annotated[TokenContext, Depends(get_persona_model_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    kind, principal_id = await caller(db, current_user)
    preference = await get_preference(db, org_id=current_user.org_id, kind=kind, principal_id=principal_id)
    if preference is not None:
        return {
            "persona_key": preference.persona_key,
            "enabled": preference.enabled,
            "source": "preference",
            "revision": preference.revision,
        }
    state = await current_state(db)
    return {
        "persona_key": "claude-code",
        "enabled": state.observed == "enabled",
        "source": "platform_observed",
        "revision": None,
    }


@router.put("")
async def set_my_preference(
    request: PreferenceRequest,
    current_user: Annotated[TokenContext, Depends(get_persona_model_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    kind, principal_id = await caller(db, current_user)
    insert = sqlite_insert if db.get_bind().dialect.name == "sqlite" else pg_insert
    statement = insert(SmartEndpointPreference).values(
        org_id=current_user.org_id,
        principal_kind=kind,
        principal_id=principal_id,
        persona_key=request.persona_key,
        enabled=request.enabled,
        updated_by=principal_id,
        updated_at=utcnow(),
    )
    preference = await db.scalar(
        statement.on_conflict_do_update(
            index_elements=[
                SmartEndpointPreference.org_id,
                SmartEndpointPreference.principal_kind,
                SmartEndpointPreference.principal_id,
                SmartEndpointPreference.persona_key,
            ],
            set_={
                "enabled": statement.excluded.enabled,
                "revision": SmartEndpointPreference.revision + 1,
                "updated_by": statement.excluded.updated_by,
                "updated_at": statement.excluded.updated_at,
            },
        ).returning(SmartEndpointPreference)
    )
    await db.commit()
    return {"persona_key": preference.persona_key, "enabled": preference.enabled, "source": "preference", "revision": preference.revision}
