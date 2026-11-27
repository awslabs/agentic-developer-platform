"""Inert, idempotent first-install setup for a platform-owned probe role."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Path, Response
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.admin.bedrock_routing import revisions as routing_revisions
from src.auth.dependencies import get_current_user
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.base import utcnow
from src.shared.models.bedrock_routing import BedrockDestinationRegistry
from src.shared.schemas.auth import TokenContext

from .posture_service import PLATFORM_AUDIT_ORG, PostureMutationError, resolve_posture_actor_id
from .probe_destination import destination_identity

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
        identifier, role = destination_identity(settings.platform_bedrock_account_id, settings.aws_region, environment)
    except ValueError as exc:
        raise HTTPException(422, {"reason": "platform_account_unconfigured"}) from exc
    if settings.aws_region not in {"us-east-1", "us-east-2", "us-west-2"}:
        raise HTTPException(422, {"reason": "native_probe_region_unsupported"})
    await routing_revisions.serialize_writes(db)
    row = await db.get(BedrockDestinationRegistry, identifier)
    if row is not None:
        if (
            row.account_id != settings.platform_bedrock_account_id
            or row.region != settings.aws_region
            or row.role_arn != role
            or row.label != environment
            or not row.is_platform_registered
            or row.owner_org_id is not None
            or row.credential_id is not None
        ):
            raise HTTPException(409, {"reason": "probe_destination_binding_conflict"})
    else:
        # Never adopt another connection or duplicate a role under a second ID.
        if await db.scalar(select(BedrockDestinationRegistry.id).where(BedrockDestinationRegistry.role_arn == role)):
            raise HTTPException(409, {"reason": "probe_destination_binding_conflict"})
        now = utcnow()
        row = BedrockDestinationRegistry(
            id=identifier,
            account_id=settings.platform_bedrock_account_id,
            region=settings.aws_region,
            role_arn=role,
            label=environment,
            is_platform_registered=True,
            owner_org_id=None,
            credential_id=None,
            routing_capable=False,
            verified_at=None,
            registered_by_user_id=actor,
            created_at=now,
            updated_at=now,
        )
        db.add(row)
        db.add(
            AuditLog(
                event_type="platform_model_probe_destination_prepared",
                actor_id=actor,
                org_id=PLATFORM_AUDIT_ORG,
                details={"destination_id": identifier, "account_id": row.account_id, "region": row.region, "environment": environment},
            )
        )
        await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {
        "destination_id": row.id,
        "account_id": row.account_id,
        "region": row.region,
        "role_arn": row.role_arn,
        "external_id": f"adp-platform:{row.id}",
        "routing_ready": row.is_usable_for_routing,
        "qualification_required": True,
    }
