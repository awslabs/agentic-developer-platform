"""Issue a work-scoped L5 grant from the owner's current Product and vault rights."""

from datetime import UTC, datetime, timedelta
from uuid import NAMESPACE_URL, uuid5

from fastapi import HTTPException
from sqlalchemy import or_, select
from sqlalchemy.exc import IntegrityError

from src.auth.l5_execution_scope import require_execution_scope
from src.auth.vault_service import _visible_credential_filter
from src.l5_service_identity import worker_id
from src.products.models import Product
from src.products.source_routes import allowed_source_ref, service_visible_bindings
from src.shared.identity.product_scope import owner_scope, product_member
from src.shared.models.vault import CredentialServiceDelegation, UserCredential


def required_l5_work_operations(service_id, sources, capability=None):
    if not sources and (service_id == "finops" or (service_id == "devops" and capability in {"investigation", "release_verification"})):
        return ["product:read", "credential:session"]
    return ["product:read", "source:pin", "source:read", "credential:session"]


async def issue_l5_work_delegation(
    db, actor, template, credential, binding, connection, sources, capability, deadline_seconds, operation, idempotency_key, previous_id=None
):
    denied = HTTPException(403, detail={"code": "delegation_denied"})
    if template.execution_scope is not None:
        await require_execution_scope(db, template, check_binding=True, binding_id=binding.binding_id, binding_generation=binding.generation)
        if binding.configuration_id != template.execution_scope["configuration_id"]:
            raise denied
    member = await product_member(db, user_id=actor.user_id, org_id=actor.org_id)
    visible = _visible_credential_filter(actor)
    if (
        member is None
        or template.created_by != member.id
        or not await db.scalar(select(Product.id).where(Product.id == template.product_id, owner_scope(member, template.tenant_id)))
        or not visible
        or not await db.scalar(
            select(UserCredential.id).where(UserCredential.id == credential.id, UserCredential.org_id == actor.org_id, or_(*visible))
        )
        or template.service_id != worker_id(binding.service_id)
        or template.parent_delegation_id is not None
        or template.revoked_at is not None
        or template.credential_id != credential.id
        or template.binding_generation != binding.generation
        or template.tenant_id != actor.org_id
        or template.project_id != binding.project_id
        or not isinstance(deadline_seconds, int)
        or not 60 <= deadline_seconds <= 86400
        or capability not in template.capabilities
        or operation not in {"submit", "retry"}
        or not idempotency_key
        or not set(required_l5_work_operations(binding.service_id, sources, capability)).issubset(template.operations)
    ):
        raise denied
    session_ref = {**connection, "record_type": "credential"}
    if session_ref not in template.sources:
        raise denied
    visible_sources = {
        tuple(sorted(allowed_source_ref(template, item).items()))
        for item in await service_visible_bindings(db, template)
        if allowed_source_ref(template, item) is not None
    }
    if any(tuple(sorted(source.items())) not in visible_sources for source in sources):
        raise denied
    expiry = template.expires_at.replace(tzinfo=UTC) if template.expires_at.tzinfo is None else template.expires_at
    if expiry <= datetime.now(UTC) + timedelta(seconds=deadline_seconds):
        raise denied
    identity = (template.tenant_id, template.product_id, template.project_id, actor.user_id, operation, idempotency_key)
    grant_id = previous_id or str(uuid5(NAMESPACE_URL, ":".join(identity if binding.service_id == "security" else (*identity, template.service_id))))
    existing = await db.get(CredentialServiceDelegation, grant_id, populate_existing=True)
    if existing is not None:
        if (
            existing.parent_delegation_id != template.id
            or existing.execution_scope != template.execution_scope
            or existing.service_id != template.service_id
            or existing.revoked_at is not None
            or existing.credential_id != credential.id
            or existing.sources != [session_ref, *sources]
            or existing.capabilities != [capability]
            or existing.binding_generation != binding.generation
            or _expired(existing.expires_at)
        ):
            raise denied
        return existing
    if previous_id is not None:
        raise denied
    grant = CredentialServiceDelegation(
        id=grant_id,
        tenant_id=actor.org_id,
        credential_id=credential.id,
        service_id=template.service_id,
        product_id=template.product_id,
        project_id=template.project_id,
        created_by=member.id,
        operations=required_l5_work_operations(binding.service_id, sources, capability),
        sources=[session_ref, *sources],
        capabilities=[capability],
        visibility=template.visibility,
        revision=1,
        binding_generation=binding.generation,
        parent_delegation_id=template.id,
        execution_scope=template.execution_scope,
        expires_at=min(expiry, datetime.now(UTC) + timedelta(days=1)),
    )
    try:
        async with db.begin_nested():
            db.add(grant)
            await db.flush()
    except IntegrityError:
        existing = await db.get(CredentialServiceDelegation, grant_id, populate_existing=True)
        if existing is None or existing.parent_delegation_id != template.id:
            raise denied from None
        return existing
    return grant


def _expired(value):
    return (value.replace(tzinfo=UTC) if value.tzinfo is None else value) <= datetime.now(UTC)
