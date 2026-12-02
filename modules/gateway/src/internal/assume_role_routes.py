"""Internal endpoint: POST /internal/v1/credential-assume-role

Issue #481: aws_role credential type + STS assume_role as a vault delivery path.

Server-side STS AssumeRole with session tagging. Returns short-lived temporary
credentials so the agent can write them to an AWS profile.

Authentication: X-Internal-Api-Key shared secret (same as other /internal/v1/* endpoints).
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import uuid
from datetime import UTC, datetime
from typing import Literal

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel
from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from src.agentauth.broker_identity import user_credential_audit, verify_selected_user_credential, worker_tenant
from src.auth.exceptions import STSClientError
from src.auth.sts_client import STSClient
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.credential_binding import resolve_broker_binding
from src.internal.sts_assume_service import AssumeRoleResult, STSAssumeError, assume_role
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.organization import User
from src.shared.models.vault import UserCredential
from src.shared.services.canonical_user import resolve_canonical_user
from src.shared.services.credential_resolver import CredentialNotFoundError, CredentialResolver
from src.shared.services.secrets_manager import SecretsManagerHelper

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/internal/v1", tags=["internal-credentials"])

_sm_helper = SecretsManagerHelper()


def get_secrets_manager() -> SecretsManagerHelper:
    """FastAPI dependency — override in tests."""
    return _sm_helper


# ---------------------------------------------------------------------------
# Schemas
# ---------------------------------------------------------------------------


class AssumeRoleRequestBody(BaseModel):
    """Body for POST /internal/v1/credential-assume-role."""

    user_id: str
    agent_id: str
    task_id: str
    service: str = "aws"
    label: str | None = None
    purpose: str | None = None
    permission_tier: Literal["deploy-bootstrap"] | None = None
    invocation_id: str | None = None
    credential_id: str | None = None


class AssumeRoleResponse(BaseModel):
    """Response for POST /internal/v1/credential-assume-role."""

    profile_name: str
    access_key_id: str
    secret_access_key: str
    session_token: str
    expiration: str
    region: str
    provenance_id: str


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


async def _get_user(user_id: str, db: AsyncSession) -> User:
    """Fetch canonical User row or raise 404.

    Issue #700: uses canonical user resolution to ensure credential queries
    use the correct user_id and org_id even when the inbound row has drifted.
    """
    user = await resolve_canonical_user(db, user_id, calling_endpoint="credential-assume-role")
    if user is None:
        raise HTTPException(
            status_code=404,
            detail={"error": "user_not_found", "message": f"No user with id={user_id!r}"},
        )
    return user


async def _resolve_credential(
    *,
    db: AsyncSession,
    org_id: str,
    service: str,
    label: str | None,
    user_id: str,
    team_id: str | None,
) -> UserCredential:
    """Resolve credential via scope chain; raise 404 on miss."""
    resolver = CredentialResolver(db)
    try:
        return await resolver.resolve(
            org_id=org_id,
            service=service,
            label=label,
            user_id=user_id,
            team_id=team_id or None,
        )
    except CredentialNotFoundError as exc:
        raise HTTPException(
            status_code=404,
            detail={"error": "credential_not_found", "message": str(exc)},
        ) from exc


async def _write_audit(
    db: AsyncSession,
    *,
    event_type: str,
    org_id: str,
    actor_id: str | None,
    details: dict | None,
) -> None:
    log = AuditLog(
        org_id=org_id,
        event_type=event_type,
        actor_id=actor_id,
        details=details,
    )
    db.add(log)
    await db.flush()


# ---------------------------------------------------------------------------
# Endpoint: POST /internal/v1/credential-assume-role
# ---------------------------------------------------------------------------


@router.post(
    "/credential-assume-role",
    response_model=AssumeRoleResponse,
    summary="Assume an AWS role stored in the user's vault (internal)",
    description=(
        "Resolves the aws_role credential for (user_id, service, label?), performs "
        "STS AssumeRole with session tagging, and returns short-lived temporary "
        "credentials. Updates last_used_at and writes an audit log on every call."
    ),
)
async def credential_assume_role(
    body: AssumeRoleRequestBody,
    request: Request,
    db: AsyncSession = Depends(get_db),
    sm: SecretsManagerHelper = Depends(get_secrets_manager),
    _: None = Depends(verify_internal_or_irsa),
) -> AssumeRoleResponse:
    settings = get_settings()

    # Issue #3175: Credential-authorization binding (S2).
    # Resolve the effective user from the webhook-events registry.
    binding = resolve_broker_binding(
        request,
        invocation_id=body.invocation_id,
        body_user_id=body.user_id,
        agent_id=body.agent_id,
        settings=settings,
    )
    selected, product_context = None, None
    grant = getattr(request.state, "agent_broker_grant", None)
    if body.credential_id:
        selected = await db.scalar(select(UserCredential).where(UserCredential.id == body.credential_id))
        if selected is None or not selected.product_id:
            raise HTTPException(404, "Product AWS connection not found")
    elif grant is not None and body.service == "aws":
        from src.products.models import ProjectRun

        run = await db.get(ProjectRun, (grant.tenant_id, body.invocation_id)) if body.invocation_id else None
        if run is not None:
            query = select(UserCredential).where(
                UserCredential.org_id == grant.tenant_id,
                UserCredential.product_id == run.product_id,
                UserCredential.service == "aws",
                UserCredential.expires_at.is_(None),
            )
            if body.label:
                query = query.where(UserCredential.label == body.label)
            matches = (await db.scalars(query)).all()
            if len(matches) > 1:
                raise HTTPException(409, detail={"error": "select_aws_account", "message": "Select an AWS account by connection ID or name."})
            selected = matches[0] if matches else None
    if selected is not None:
        from src.auth.product_aws_authority import worker_product_scope

        run = await worker_product_scope(db, grant=grant, invocation_id=body.invocation_id)
        if selected.product_id != run.product_id or selected.org_id != run.tenant_id or binding.resolved_user_id != run.owner_user_id:
            raise HTTPException(403, "AWS connection does not belong to this run's product")
        product_context = {"product_id": run.product_id, "tenant_id": run.tenant_id, "project_id": run.project_id, "run_id": run.run_id}
        body = body.model_copy(
            update={
                "agent_id": re.sub(r"[^A-Za-z0-9_=,.@-]", "-", grant.principal)[:64],
                "task_id": run.run_id,
                "label": selected.label,
            }
        )

    async def validate(credential, **kwargs):
        await verify_selected_user_credential(request, credential, db=db, **kwargs)
        if credential.product_id:
            from src.auth.product_aws_authority import worker_product_scope

            current = await worker_product_scope(db, grant=getattr(request.state, "agent_broker_grant", None), invocation_id=body.invocation_id)
            if (current.product_id, current.project_id) != (product_context["product_id"], product_context["project_id"]):
                raise HTTPException(403, "Product authority changed")
            await db.refresh(credential)
            if credential.agent_consent is not True:
                raise HTTPException(403, detail={"error": "not_consented"})

    return await assume_bound_role(
        body,
        request,
        db,
        sm,
        binding=binding,
        validate=validate,
        selected_credential=selected,
        product_context=product_context,
    )


async def assume_bound_role(
    body, request, db, sm, *, binding, validate, audit_fields=None, session_policy=None, selected_credential=None, product_context=None
):
    """Shared vault delivery after a worker or deployment job proves its binding."""
    provenance_id = str(uuid.uuid4())
    settings = get_settings()
    effective_user_id = binding.resolved_user_id

    user = await _get_user(effective_user_id, db)
    if worker_tenant(request) is not None and user.org_id != worker_tenant(request):
        raise HTTPException(404, "not found")
    # Issue #700: use canonical user's id and org_id for credential resolution.
    cred = (
        selected_credential
        if selected_credential is not None
        else await _resolve_credential(
            db=db,
            org_id=user.org_id,
            service=body.service,
            label=body.label,
            user_id=user.id,
            team_id=user.team_id,
        )
    )

    if cred.product_id:
        if not product_context or product_context.get("product_id") != cred.product_id or product_context.get("tenant_id") != cred.org_id:
            raise HTTPException(403, "Product AWS sessions require product authority")
        audit_fields = {**(audit_fields or {}), **product_context}
    elif product_context:
        raise HTTPException(403, "Product AWS sessions require a product connection")

    async def _validate_selected(*, revalidate=False):
        try:
            if revalidate:
                await validate(cred, revalidate=True)
            else:
                await validate(cred)
        except HTTPException as exc:
            if not isinstance(exc.detail, dict) or exc.detail.get("error") != "not_consented":
                raise
            try:
                await _write_audit(
                    db,
                    event_type="vault_aws_role_assumed",
                    org_id=user.org_id,
                    actor_id=body.agent_id,
                    details={
                        "provenance_id": provenance_id,
                        "authorized_user_id": effective_user_id,
                        "agent_id": body.agent_id,
                        "task_id": body.task_id,
                        "service": body.service,
                        "label": body.label,
                        "credential_id": cred.id,
                        "success": False,
                        "error_code": "not_consented",
                    },
                )
                await db.commit()
            except Exception:
                logger.warning("AWS role consent denial audit write failed")
            raise

    await _validate_selected()

    # Validate credential type.
    if cred.credential_type != "aws_role":
        raise HTTPException(
            status_code=400,
            detail={
                "error": "invalid_credential_type",
                "message": (f"credential_type={cred.credential_type!r} is not an aws_role. This endpoint only works with aws_role credentials."),
            },
        )

    stored_tier = (cred.scopes or {}).get("permission_tier")
    if body.permission_tier != stored_tier and (body.permission_tier == "deploy-bootstrap" or stored_tier == "deploy-bootstrap"):
        raise HTTPException(
            status_code=403,
            detail={
                "error": "permission_tier_mismatch",
                "message": "The selected AWS credential is not authorized for the requested operation tier.",
            },
        )

    from src.auth.aws_connection_authority import connection_conflict, connection_material, verified_connection_evidence

    evidence = verified_connection_evidence(cred)
    version = evidence[1]
    if await asyncio.to_thread(sm.current_version_id, cred.secret_arn) != version:
        raise connection_conflict()
    # Fetch the exact version that passed ownership verification.
    secret_value, served_version = await asyncio.to_thread(sm.get_secret_at_version, cred.secret_arn, version)
    if served_version != version:
        raise connection_conflict()
    try:
        role_config = json.loads(secret_value)
        if not isinstance(role_config, dict):
            raise TypeError("aws_role secret must be an object")
    except (json.JSONDecodeError, TypeError) as exc:
        logger.error("Failed to parse aws_role secret for credential %s", cred.id)
        raise HTTPException(
            status_code=500,
            detail={
                "error": "invalid_credential_value",
                "message": "aws_role credential value is not valid JSON.",
            },
        ) from exc

    role_arn = role_config.get("role_arn")
    if not role_arn:
        raise HTTPException(
            status_code=500,
            detail={
                "error": "invalid_credential_value",
                "message": "aws_role credential is missing 'role_arn'.",
            },
        )

    role_arn, external_id, _account = connection_material(role_config, cred.scopes or {}, cred)
    session_duration = 900 if session_policy is not None else min(role_config.get("session_duration_seconds", 900), 900)
    default_region = role_config.get("default_region", settings.aws_region)
    label_for_profile = body.label or cred.label or "default"

    await _validate_selected(revalidate=True)
    await db.refresh(cred)
    if verified_connection_evidence(cred) != evidence or await asyncio.to_thread(sm.current_version_id, cred.secret_arn) != version:
        raise connection_conflict()

    # Perform the STS AssumeRole call (blocking — run in thread).
    # Issue #3175 §Q6: session tags use authorized_user_id (from registry), not body.
    try:
        # Quick-Create workspace records have server-owned account metadata.
        # Both delivery paths require the same server-issued ownership evidence.
        scopes = cred.scopes or {}
        if not cred.product_id and "account_id" in scopes and scopes.get("source") != "imported_role":
            try:
                if scopes["account_id"] != role_config.get("account_id"):
                    raise STSClientError("Stored account metadata disagrees", details={"error_type": "invalid_account_role"})
                credentials = await STSClient().assume_workspace_role(
                    role_config,
                    f"adp-{body.agent_id}-{body.task_id[:8]}"[:64],
                    session_duration,
                    user_id=effective_user_id,
                    agent_id=body.agent_id,
                    task_id=body.task_id,
                    **({"session_policy": session_policy} if session_policy is not None else {}),
                )
                expiration = credentials["Expiration"]
                result = AssumeRoleResult(
                    access_key_id=credentials["AccessKeyId"],
                    secret_access_key=credentials["SecretAccessKey"],
                    session_token=credentials["SessionToken"],
                    expiration=expiration.isoformat() if hasattr(expiration, "isoformat") else str(expiration),
                    region=default_region,
                    profile_name=f"adp-aws-{label_for_profile}",
                )
            except STSClientError as exc:
                # AWS/SDK messages can echo stored metadata. Only a bounded code
                # goes to the existing failure audit and user-facing response.
                raise STSAssumeError("Workspace role broker refused the request", code="workspace_assume_failed") from exc
        else:
            result = await asyncio.to_thread(
                assume_role,
                role_arn=role_arn,
                external_id=external_id,
                session_duration_seconds=session_duration,
                default_region=default_region,
                user_id=effective_user_id,
                agent_id=body.agent_id,
                task_id=body.task_id,
                label=label_for_profile,
                aws_region=settings.aws_region,
                **(product_context or {}),
                **({"session_policy": session_policy} if session_policy is not None else {}),
            )
    except STSAssumeError as exc:
        # Write audit for failed attempt — do NOT include role_arn in user-facing error.
        await _write_audit(
            db,
            event_type="vault_aws_role_assumed",
            org_id=user.org_id,
            actor_id=body.agent_id,
            details={
                "provenance_id": provenance_id,
                "user_id": body.user_id,
                "authorized_user_id": effective_user_id,
                "agent_id": body.agent_id,
                "task_id": body.task_id,
                "service": body.service,
                "label": body.label,
                "credential_id": cred.id,
                **user_credential_audit(request),
                **(audit_fields or {}),
                "purpose": body.purpose,
                "invocation_id": body.invocation_id,
                "binding_from_registry": binding.from_registry,
                "binding_drift_detected": binding.drift_detected,
                "success": False,
                "error_code": exc.code,
            },
        )
        await db.commit()
        raise HTTPException(
            status_code=502,
            detail={
                "error": "sts_assume_failed",
                "message": "AWS role trust verification failed.",
                "provenance_id": provenance_id,
            },
        ) from exc

    await _validate_selected(revalidate=True)
    await db.refresh(cred)
    if verified_connection_evidence(cred) != evidence or await asyncio.to_thread(sm.current_version_id, cred.secret_arn) != version:
        raise connection_conflict()

    # Update last_used_at.
    stmt = update(UserCredential).where(UserCredential.id == cred.id).values(last_used_at=datetime.now(UTC))
    await db.execute(stmt)

    # Write success audit.
    await _write_audit(
        db,
        event_type="vault_aws_role_assumed",
        org_id=user.org_id,
        actor_id=body.agent_id,
        details={
            "provenance_id": provenance_id,
            "user_id": body.user_id,
            "authorized_user_id": effective_user_id,
            "agent_id": body.agent_id,
            "task_id": body.task_id,
            "service": body.service,
            "label": body.label,
            "credential_id": cred.id,
            **user_credential_audit(request),
            **(audit_fields or {}),
            "purpose": body.purpose,
            "invocation_id": body.invocation_id,
            "binding_from_registry": binding.from_registry,
            "binding_drift_detected": binding.drift_detected,
            "success": True,
            # NOTE: role_arn intentionally logged in audit (server-side only, not returned to agent).
            "role_arn": role_arn,
        },
    )
    await db.commit()

    logger.info(
        "AWS role assumed provenance_id=%s service=%s label=%s",
        provenance_id,
        body.service,
        body.label,
    )

    await _validate_selected(revalidate=True)
    await db.refresh(cred)
    if verified_connection_evidence(cred) != evidence or await asyncio.to_thread(sm.current_version_id, cred.secret_arn) != version:
        raise connection_conflict()
    return AssumeRoleResponse(
        profile_name=result.profile_name,
        access_key_id=result.access_key_id,
        secret_access_key=result.secret_access_key,
        session_token=result.session_token,
        expiration=result.expiration,
        region=result.region,
        provenance_id=provenance_id,
    )
