"""Owner-authorized, provider-verified replacement of one repository pin."""

import re
from copy import deepcopy
from datetime import timedelta

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.product_onboarding.routes import fingerprint, headers, preconditions
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.products.routes import profile, require_profile_admission, scoped_snapshots
from src.products.source_routes import binding_view, connection_access, scoped_binding
from src.products.verification import observe_binding
from src.products.verification_operations import _aware
from src.shared.database import get_db
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation
from src.shared.schemas.auth import TokenContext

OPERATION = "repinRepositoryBinding"
router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/bindings", tags=["products"])


class RepositoryRevision(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)
    source_revision: str = Field(pattern=r"^[a-f0-9]{40}$", min_length=40, max_length=40)


def _conflict(code="binding_conflict", status=409):
    return HTTPException(status, detail={"code": code})


def _binding_fence(binding):
    return (
        binding.project_id,
        binding.kind,
        binding.provider,
        binding.installation_id,
        binding.credential_id,
        getattr(binding, "managed_gitlab_product_id", None),
        binding.namespace,
        binding.native_id,
        binding.generation,
        binding.revision,
        deepcopy(binding.desired),
        binding.unlinked_at,
    )


def _connection_fence(connection):
    from src.gitlab.managed_source import ManagedGitlabConnection

    if isinstance(connection, ManagedGitlabConnection):
        return (connection.id, connection.org_id, connection.revision, connection.subject, connection.native_user_id)
    return tuple(
        getattr(connection, key)
        for key in ("id", "org_id", "provider", "provider_scope_id", "installation_id", "ownership_disputed", "installed_by_user_id")
    )


async def _scope(db, actor, product_id, project_id, binding_id, *, lock=False):
    if actor.account_type != "human":
        raise _conflict("permission_denied", 403)
    if lock:
        # The profile CAS and source generation serialize independent repins and
        # prevent any old verifier from overwriting the new observation.
        await db.get(Product, (actor.org_id, product_id), with_for_update=True, populate_existing=True)
        await db.get(Project, (actor.org_id, project_id), with_for_update=True, populate_existing=True)
    member, product, project, binding = await scoped_binding(db, actor, product_id, project_id, binding_id)
    if product.owner_user_id != member.id:
        raise _conflict("permission_denied", 403)
    if product.archived_at is not None or project.archived_at is not None:
        raise _conflict("product_archived")
    relationship_query = select(ProductProjectBinding).where(
        ProductProjectBinding.tenant_id == actor.org_id,
        ProductProjectBinding.product_id == product_id,
        ProductProjectBinding.project_id == project_id,
        ProductProjectBinding.valid_to.is_(None),
    )
    if lock:
        relationship_query = relationship_query.with_for_update().execution_options(populate_existing=True)
    relationship = await db.scalar(relationship_query)
    if relationship is None:
        raise _conflict("not_found", 404)
    if lock:
        binding = await db.get(ProductSourceBinding, (actor.org_id, binding_id), with_for_update=True, populate_existing=True)
    if binding is None or binding.project_id != project_id or binding.unlinked_at is not None:
        raise _conflict("not_found", 404)
    managed_gitlab = binding.provider == "gitlab" and bool(getattr(binding, "managed_gitlab_product_id", None))
    if (
        binding.kind != "repository"
        or not (managed_gitlab or binding.provider == "github" and binding.installation_id)
        or binding.credential_id is not None
    ):
        raise _conflict("repository_pin_unsupported", 422)
    if binding.status == "revoked":
        raise _conflict("connection_unavailable", 404)
    connection = await connection_access(db, actor, binding, lock=lock)
    if connection is None:
        raise _conflict("connection_unavailable", 404)
    return member, product, project, binding, relationship, connection


async def _assert_no_active_grant(db, binding):
    now = utcnow()
    grants = (
        await db.scalars(
            select(CredentialServiceDelegation)
            .where(
                CredentialServiceDelegation.tenant_id == binding.tenant_id,
                CredentialServiceDelegation.project_id == binding.project_id,
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > now,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
    ).all()
    for grant in grants:
        selects_source = any(
            isinstance(ref, dict)
            and ref.get("source_connection_id") == (binding.installation_id or getattr(binding, "managed_gitlab_product_id", None))
            and ref.get("record_type") in {"repository", "repository_commit"}
            and ref.get("record_id") == binding.native_id
            for ref in grant.sources or []
        )
        if not selects_source:
            continue
        # A completed run's retained child is already ineffective when its
        # parent consent was revoked/expired through the ordinary grant API.
        # Never mutate children or unrelated still-effective grants here.
        current, seen, inactive = grant, {grant.id}, False
        while current.parent_delegation_id:
            parent_id = current.parent_delegation_id
            if parent_id in seen or len(seen) >= 16:
                break
            seen.add(parent_id)
            parent = await db.get(CredentialServiceDelegation, parent_id, with_for_update=True, populate_existing=True)
            if parent is None or parent.tenant_id != binding.tenant_id:
                break
            if parent.revoked_at is not None or _aware(parent.expires_at) <= now:
                inactive = True
                break
            current = parent
        if not inactive:
            raise _conflict("source_grant_active")


def _replay(operation, request_hash):
    if operation.request_hash != request_hash:
        raise _conflict("idempotency_conflict")
    if _aware(operation.expires_at) <= utcnow() or operation.receipt is None:
        raise _conflict("operation_expired", 410)
    # A receipt is a historical fact. Do not replace its profile revision or
    # binding view with current rows: orchestration uses this exact CAS token.
    return deepcopy(operation.receipt)


async def repin(
    db: AsyncSession,
    actor: TokenContext,
    *,
    product_id: str,
    project_id: str,
    binding_id: str,
    source_revision: str,
    expected_revision: int,
    idempotency_key: str,
) -> dict:
    """Commit one verified pin and its immutable receipt using a clean session.

    This operation owns its transaction. Project configuration and service
    consent remain separate owner-authorized operations using the returned
    profile_revision. Existing snapshots, runs and grants are never rewritten.
    """
    if db.new or db.dirty or db.deleted:
        raise RuntimeError("Repository repin requires a session without pending changes")
    preconditions(idempotency_key, expected_revision)
    if type(expected_revision) is not int or not isinstance(source_revision, str) or re.fullmatch(r"[a-f0-9]{40}", source_revision) is None:
        raise _conflict("validation_error", 422)
    body = dict(
        product_id=product_id, project_id=project_id, binding_id=binding_id, source_revision=source_revision, expected_revision=expected_revision
    )
    request_hash, key_hash = fingerprint(body), fingerprint({"key": idempotency_key})
    operation_query = None
    try:
        member, product, _, binding, relationship, connection = await _scope(db, actor, product_id, project_id, binding_id)
        member_id = member.id
        operation_query = select(ProductOperation).where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.actor_id == member_id,
            ProductOperation.operation == OPERATION,
            ProductOperation.key_hash == key_hash,
        )
        prior = await db.scalar(operation_query)
        if prior is not None:
            return _replay(prior, request_hash)
        if product.revision != expected_revision:
            raise _conflict("stale_revision", 412)
        original_binding = _binding_fence(binding)
        original_connection = _connection_fence(connection)
        original_relationship = (relationship.id, relationship.relationship_revision)
        await _assert_no_active_grant(db, binding)
        candidate = ProductSourceBinding(**{column.key: deepcopy(getattr(binding, column.key)) for column in ProductSourceBinding.__table__.columns})
        candidate.desired = {**candidate.desired, "source_revision": source_revision}
        installation = (
            deepcopy(connection)
            if getattr(binding, "managed_gitlab_product_id", None)
            else ChannelTenantMap(**{column.key: deepcopy(getattr(connection, column.key)) for column in ChannelTenantMap.__table__.columns})
        )
        # Release all database locks before the bounded, read-only provider I/O.
        await db.rollback()
        observation = await observe_binding(candidate, installation)
        observed = observation.get("observed") or {}
        if (
            observation.get("coverage") != "complete"
            or observation.get("status") != "healthy"
            or observed.get("source_revision") != source_revision
            or observed.get("native_id") != candidate.native_id
            or observed.get("namespace") != candidate.namespace
        ):
            raise _conflict("repository_revision_unverified")
        db.expire_all()
        member, product, project, binding, relationship, connection = await _scope(db, actor, product_id, project_id, binding_id, lock=True)
        if member.id != member_id:
            raise _conflict("permission_denied", 403)
        prior = await db.scalar(operation_query.execution_options(populate_existing=True))
        if prior is not None:
            return _replay(prior, request_hash)
        if product.revision != expected_revision:
            raise _conflict("stale_revision", 412)
        if (
            _binding_fence(binding) != original_binding
            or _connection_fence(connection) != original_connection
            or (relationship.id, relationship.relationship_revision) != original_relationship
        ):
            raise _conflict("source_scope_changed")
        await _assert_no_active_grant(db, binding)
        now, operation_id = utcnow(), new_uuid()
        # A stale provider observation is never a healthy saved binding.
        candidate.observed, candidate.status = observed, "healthy"
        if binding_view(candidate, True, now)["status"] != "healthy":
            raise _conflict("repository_revision_unverified")
        applied = await db.execute(
            update(Product)
            .where(
                Product.tenant_id == actor.org_id,
                Product.id == product_id,
                Product.revision == expected_revision,
                Product.owner_user_id == member_id,
                Product.archived_at.is_(None),
            )
            .values(revision=expected_revision + 1, updated_at=now)
        )
        if applied.rowcount != 1:
            raise _conflict("stale_revision", 412)
        changed = await db.execute(
            update(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.id == binding_id,
                ProductSourceBinding.generation == binding.generation,
                ProductSourceBinding.revision == binding.revision,
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .values(
                desired=candidate.desired,
                observed=observed,
                status="healthy",
                generation=binding.generation + 1,
                revision=binding.revision + 1,
                updated_at=now,
            )
        )
        if changed.rowcount != 1:
            raise _conflict()
        await db.refresh(product)
        await db.refresh(binding)
        receipt = {"binding": binding_view(binding, True, now), "profile_revision": product.revision, "operation_id": operation_id}
        operation = ProductOperation(
            id=operation_id,
            tenant_id=actor.org_id,
            actor_id=member_id,
            operation=OPERATION,
            key_hash=key_hash,
            request_hash=request_hash,
            request=body,
            product_id=product_id,
            project_id=project_id,
            binding_id=binding_id,
            binding_generation=binding.generation,
            expected_revision=expected_revision,
            receipt=deepcopy(receipt),
            state="succeeded",
            expires_at=now + timedelta(days=1),
            completed_at=now,
        )
        db.add(operation)
        await db.flush()
        db.add(
            ProductChange(
                tenant_id=actor.org_id,
                product_id=product_id,
                project_id=project_id,
                revision=product.revision,
                actor_id=member_id,
                operation_id=operation_id,
                changed_paths=[f"/bindings/{binding_id}/source_revision"],
                snapshot={
                    **profile(product, project),
                    **await scoped_snapshots(db, product),
                    "source_binding": deepcopy(receipt["binding"]),
                    "source_binding_relationship": {"id": relationship.id, "relationship_revision": relationship.relationship_revision},
                },
                source_revisions=[
                    {
                        "tenant_id": actor.org_id,
                        "project_id": project_id,
                        "source_connection_id": binding.installation_id or getattr(binding, "managed_gitlab_product_id", None),
                        "record_type": "repository_commit",
                        "record_id": binding.native_id,
                        "record_revision": source_revision,
                    }
                ],
            )
        )
        await db.commit()
        return receipt
    except IntegrityError:
        await db.rollback()
        await _scope(db, actor, product_id, project_id, binding_id)
        prior = await db.scalar(operation_query) if operation_query is not None else None
        if prior is not None:
            return _replay(prior, request_hash)
        raise _conflict() from None
    except Exception:
        await db.rollback()
        raise
    finally:
        # Also release locks from a successful replay, without changing rows.
        if db.in_transaction():
            await db.rollback()


@router.patch("/{binding_id}/revision", operation_id="repinRepositoryBinding", dependencies=[Depends(require_profile_admission)])
async def repin_repository_binding(
    product_id: str,
    project_id: str,
    binding_id: str,
    body: RepositoryRevision,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    result = await repin(
        db,
        actor,
        product_id=product_id,
        project_id=project_id,
        binding_id=binding_id,
        source_revision=body.source_revision,
        expected_revision=expected_revision,
        idempotency_key=idempotency_key,
    )
    headers(response, result["profile_revision"])
    return result
