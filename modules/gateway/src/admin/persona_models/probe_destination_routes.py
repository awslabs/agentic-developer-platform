"""Inert, idempotent first-install setup for a platform-owned probe role."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.auth.dependencies import get_current_user
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

from .posture_service import PostureMutationError, resolve_posture_actor_id
from .probe_destination_setup import ProbeDestinationConflictError, prepare_destination

router = APIRouter(prefix="/admin/persona-models/probe-destination", tags=["persona-model-probes"])
Environment = Annotated[str, Path(pattern=r"^[a-z][a-z0-9-]{0,31}$")]


@router.put("/{environment}")
async def prepare_probe_destination(
    environment: Environment,
    response: Response,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
) -> dict:
    """Prepare only the configured platform account. Does not enable or run probes."""
    AccessControl(db).require_platform_admin(current_user)
    try:
        actor = await resolve_posture_actor_id(db, current_user.user_id)
    except PostureMutationError as exc:
        raise HTTPException(422, {"reason": exc.reason}) from None
    settings = get_settings()
    try:
        result = await prepare_destination(
            db,
            account=settings.platform_bedrock_account_id,
            region=settings.aws_region,
            environment=environment,
            actor_id=actor,
        )
    except ProbeDestinationConflictError as exc:
        raise HTTPException(409, {"reason": "probe_destination_binding_conflict"}) from exc
    except ValueError as exc:
        reason = "native_probe_region_unsupported" if str(exc) == "native_probe_region_unsupported" else "platform_account_unconfigured"
        raise HTTPException(422, {"reason": reason}) from exc
    response.headers["Cache-Control"] = "no-store"
    return result
