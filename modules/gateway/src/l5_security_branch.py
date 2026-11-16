"""Product-owned branch discovery and idempotent Continuum scan preparation."""

import asyncio
import re
from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Literal
from urllib.parse import quote
from uuid import NAMESPACE_URL, uuid5

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Response
from l5_services.continuum_target import branch_selection, target_capability, target_detail, valid_branch
from l5_services.models.configuration import Configuration
from l5_services.run_input import RunInput
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.admin.connections.github_client import GitHubAppClient
from src.auth import l5_continuum_branch_scope as branch
from src.auth.l5_execution_scope import require_execution_scope
from src.auth.l5_owner_delegation import _owner
from src.l5_source_preflight import metadata_json
from src.products.l5_branch_sources import branch_binding_identity, owned_repository_binding, repository_owned_by_mapping, resolve_branch
from src.products.models import Product, ProductOperation, ProductSourceBinding, Project
from src.shared.identity.product_scope import owner_scope, product_member
from src.shared.models.vault import CredentialServiceDelegation


class TargetRequest(BaseModel):
    model_config = ConfigDict(strict=True, extra="forbid")
    capability: Literal["vulnerability_remediation", "code_review"] = "vulnerability_remediation"
    configuration_revision: int = Field(ge=1)
    binding_id: str = Field(min_length=1, max_length=255)


async def read_branches(binding, mapping, *, page=1, selected=None):
    """One-repository metadata read; no provider ref creation or content read."""
    from src.admin.connections.service import _get_github_app_credentials
    from src.knowledge.github_app_service import mint_installation_token_with_expiry

    unavailable = HTTPException(503, detail={"code": "branch_resolution_unavailable"})
    try:
        app_id, key = _get_github_app_credentials()
    except Exception:
        raise unavailable from None
    if not app_id or not key:
        raise unavailable
    client = GitHubAppClient(app_id, key)
    try:
        async with asyncio.timeout(25):
            token, _ = await mint_installation_token_with_expiry(
                app_id,
                key,
                int(mapping.installation_id),
                repository_ids=[int(binding.native_id)],
                permissions={"contents": "read", "metadata": "read"},
                http_client=client._http_client,
            )
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
            repository = await metadata_json(client._http_client, f"/repositories/{binding.native_id}", headers, limit=128 * 1024)
            name = repository.get("full_name") if isinstance(repository, dict) else None
            default = repository.get("default_branch") if isinstance(repository, dict) else None
            if (
                not repository_owned_by_mapping(repository, binding, mapping)
                or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
                or not valid_branch(default)
            ):
                raise HTTPException(403, detail={"code": "branch_source_unavailable"})
            rows = await metadata_json(
                client._http_client, f"/repos/{name}/branches", headers, limit=1024 * 1024, params={"per_page": 100, "page": page}
            )
            if not isinstance(rows, list) or len(rows) > 100:
                raise unavailable
            branches = {}
            for row in rows:
                if (
                    not isinstance(row, dict)
                    or not valid_branch(row.get("name"))
                    or not isinstance(row.get("commit"), dict)
                    or not re.fullmatch(r"[a-f0-9]{40}", row["commit"].get("sha", ""))
                ):
                    raise unavailable
                branches[row["name"]] = row["commit"]["sha"]
            # The actual default and explicit saved selection are always visible
            # on page one, even when their native alphabetical page is later.
            if page == 1:
                for value in dict.fromkeys([default, *([selected] if selected else [])]):
                    try:
                        ref = await metadata_json(
                            client._http_client, f"/repos/{name}/git/ref/heads/{quote(value, safe='')}", headers, limit=16 * 1024
                        )
                    except httpx.HTTPStatusError as error:
                        if error.response.status_code == 404 and value == selected and value != default:
                            # A deleted saved selection must not prevent choosing
                            # an existing branch. The verified default is required.
                            branches.pop(value, None)
                            continue
                        raise
                    if (
                        not isinstance(ref, dict)
                        or ref.get("ref") != f"refs/heads/{value}"
                        or not isinstance(ref.get("object"), dict)
                        or ref["object"].get("type") != "commit"
                        or not re.fullmatch(r"[a-f0-9]{40}", ref["object"].get("sha", ""))
                    ):
                        raise unavailable
                    branches[value] = ref["object"]["sha"]
            return {
                "source_connection_id": binding.installation_id,
                "repository_id": binding.native_id,
                "repository": name,
                "default_branch": default,
                "branches": [{"name": key, "commit_sha": sha} for key, sha in sorted(branches.items())],
                "page": page,
                "next_page": page + 1 if len(rows) == 100 else None,
            }
    except httpx.HTTPStatusError as error:
        if error.response.status_code in {401, 403, 404, 422}:
            raise HTTPException(403, detail={"code": "branch_source_unavailable"}) from None
        raise unavailable from None
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError):
        raise unavailable from None
    finally:
        await client.aclose()


async def discovery_owner(backend, product_id, project_id):
    """Branch selection is needed before the first Security configuration save."""
    actor, db = backend.actor, backend.db
    denied = HTTPException(404, detail={"code": "not_found"})
    if actor.account_type != "human" or actor.auth_source != "jwt" or actor.token_use != "access":
        raise denied
    member = await product_member(db, user_id=actor.user_id, org_id=actor.org_id)
    product = await db.scalar(
        select(Product)
        .where(Product.id == product_id, owner_scope(member, actor.org_id) if member else False)
        .execution_options(populate_existing=True)
    )
    project = await db.get(Project, (actor.org_id, project_id), populate_existing=True)
    relationship = await backend.relationship(product_id, project_id)
    if relationship is not None:
        await db.refresh(relationship)
    configuration = await db.scalar(
        select(Configuration)
        .where(
            Configuration.tenant_id == actor.org_id,
            Configuration.product_id == product_id,
            Configuration.project_id == project_id,
            Configuration.service_id == "security",
        )
        .execution_options(populate_existing=True)
    )
    if (
        member is None
        or product is None
        or project is None
        or product.archived_at is not None
        or project.archived_at is not None
        or relationship is None
        or relationship.valid_to is not None
        or configuration is not None
        and (configuration.owner_id != member.id or str(relationship.relationship_revision) != configuration.relationship_revision)
    ):
        raise denied


async def discover(backend, product_id, project_id, connection_id, repository_id, *, page=1, selected=None):
    await discovery_owner(backend, product_id, project_id)
    if selected is not None and not valid_branch(selected):
        raise HTTPException(422, detail={"code": "validation_error"})
    options = await backend.options(product_id, project_id, "security")
    authorized = [
        source
        for source in options.get("sources", [])
        if source.get("record_type") in {"repository", "repository_commit"}
        and source.get("source_connection_id") == connection_id
        and source.get("record_id") == repository_id
    ]
    if len(authorized) != 1:
        raise HTTPException(404, detail={"code": "not_found"})
    subject = SimpleNamespace(tenant_id=backend.actor.org_id, project_id=project_id, created_by=backend.actor.user_id)
    binding, mapping = await owned_repository_binding(backend.db, subject, authorized[0])
    identity = branch_binding_identity(binding, mapping)
    result = await read_branches(binding, mapping, page=page, selected=selected)
    backend.db.expire_all()
    await discovery_owner(backend, product_id, project_id)
    binding, mapping = await owned_repository_binding(backend.db, subject, authorized[0])
    if identity != branch_binding_identity(binding, mapping):
        raise branch.denied()
    return result


def prepared_view(target):
    return {
        "input": RunInput(
            configuration_revision=target["configuration_revision"],
            binding_id=target["binding_id"],
            capability=target_capability(target),
            sources=[target["source_ref"]],
            continuum_target=branch.target_ref(target),
        ).model_dump(exclude_none=True),
        "target": target_detail(target),
    }


async def prepare(backend, product_id, project_id, request, idempotency_key):
    """Human-only API wrapper; scheduled callers keep their service identity."""
    actor = backend.actor
    await _owner(backend, product_id, project_id, "security")

    async def validate():
        configuration, version = await _owner(backend, product_id, project_id, "security")
        selection = branch_selection(version.settings, actor.org_id, project_id, request.capability)
        if selection is None:
            raise HTTPException(409, detail={"code": "continuum_branch_selection_required"})
        initial = RunInput(
            configuration_revision=version.revision,
            binding_id=request.binding_id,
            capability=request.capability,
            sources=[selection["original_source_ref"]],
        ).model_dump(exclude_none=True)
        verified, _ = await backend.admission_authority(product_id, project_id, "security", initial, prepare_continuum_branch=True)
        return configuration, version, verified

    return await prepare_validated(
        backend.db,
        tenant_id=actor.org_id,
        product_id=product_id,
        project_id=project_id,
        owner_id=actor.user_id,
        request=request,
        idempotency_key=idempotency_key,
        validate=validate,
    )


def _same_request(stored, requested):
    return stored == requested or (
        requested.get("capability") == "vulnerability_remediation"
        and "capability" not in stored
        and stored == {key: value for key, value in requested.items() if key != "capability"}
    )


async def prepare_validated(db, *, tenant_id, product_id, project_id, owner_id, request, idempotency_key, validate):
    """Freeze one branch target with caller-specific current-authority checks.

    ``validate`` returns (configuration, version, verified) without issuing a
    child grant. The caller authenticates before entry, including on replay.
    Human and service callers supply their own authority without impersonation.
    """
    from src.l5_security_remediation import ensure_continuum_branch_enrollment

    key_hash = branch.target_digest([tenant_id, product_id, project_id, owner_id, idempotency_key])
    identifier = str(uuid5(NAMESPACE_URL, branch.OPERATION + ":" + key_hash))
    body = {**request.model_dump(), "idempotency_key": idempotency_key}
    existing = await db.get(ProductOperation, (tenant_id, identifier), populate_existing=True)
    if existing is not None:
        if not _same_request(existing.request, body):
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        target = await branch.resolve(
            db, tenant_id=tenant_id, product_id=product_id, project_id=project_id, owner_id=owner_id, ref=branch.target_ref(existing.receipt)
        )
        return prepared_view(target)
    configuration, version, verified = await validate()
    frozen_verified = deepcopy(verified)
    if version.revision != request.configuration_revision:
        raise HTTPException(412, detail={"code": "stale_revision"})
    selection = branch_selection(version.settings, tenant_id, project_id, request.capability)
    if selection is None:
        raise HTTPException(409, detail={"code": "continuum_branch_selection_required"})
    parent = await db.get(CredentialServiceDelegation, verified["delegation_id"], populate_existing=True)
    if parent is None or (parent.execution_scope or {}).get(branch.consent_key(request.capability)) != selection:
        raise HTTPException(403, detail={"code": "continuum_branch_consent_required"})
    enrollment = (
        await ensure_continuum_branch_enrollment(db, tenant_id, product_id, owner_id, selection["selector"])
        if request.capability == "vulnerability_remediation"
        else None
    )
    binding, mapping = await owned_repository_binding(db, parent, selection["selector"])
    before = branch_binding_identity(binding, mapping)
    target = {
        "target_id": identifier,
        "capability": request.capability,
        **selection,
        "repair_enrollment": enrollment,
        "source_binding_id": binding.id,
        "source_binding_generation": binding.generation,
        "configuration_id": configuration.configuration_id,
        "configuration_revision": version.revision,
        "configuration_hash": version.hash,
        "binding_id": request.binding_id,
        "parent_delegation_id": parent.id,
        "idempotency_key": idempotency_key,
        "owner_id": owner_id,
    }
    provider_binding = SimpleNamespace(native_id=binding.native_id, namespace=binding.namespace)
    provider_mapping = SimpleNamespace(
        installation_id=mapping.installation_id, provider_scope_id=mapping.provider_scope_id, installed_by_user_id=mapping.installed_by_user_id
    )
    # Enrollment may lock Product rows while it checks repository ownership.
    # Release that read transaction before resolving the moving branch.
    await db.commit()
    target["source_ref"] = await resolve_branch(provider_binding, provider_mapping, selection["selector"])
    # The branch read happens outside locks. Final identity checks and persistence
    # share the ordinary Product/source/delegation lock order.
    db.expire_all()
    for model, identity in (
        (Product, product_id),
        (Project, project_id),
        (Configuration, target["configuration_id"]),
        (ProductSourceBinding, target["source_binding_id"]),
    ):
        await db.get(model, (tenant_id, identity), with_for_update=True, populate_existing=True)
    configuration, version, current_verified = await validate()
    existing = await db.get(ProductOperation, (tenant_id, identifier), populate_existing=True)
    if existing is not None:
        if not _same_request(existing.request, body):
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        target = await branch.resolve(
            db, tenant_id=tenant_id, product_id=product_id, project_id=project_id, owner_id=owner_id, ref=branch.target_ref(existing.receipt)
        )
        await db.commit()
        return prepared_view(target)
    parent = await db.get(CredentialServiceDelegation, target["parent_delegation_id"], with_for_update=True, populate_existing=True)
    if (
        current_verified != frozen_verified
        or parent is None
        or parent.id != current_verified.get("delegation_id")
        or (parent.execution_scope or {}).get(branch.consent_key(request.capability)) != selection
        or parent.revoked_at is not None
        or parent.expires_at.replace(tzinfo=parent.expires_at.tzinfo or UTC) <= datetime.now(UTC)
        or (version.revision, version.hash) != (target["configuration_revision"], target["configuration_hash"])
    ):
        raise branch.denied()
    await require_execution_scope(db, parent)
    binding, mapping = await owned_repository_binding(db, parent, selection["selector"])
    if before != branch_binding_identity(binding, mapping):
        raise branch.denied()
    now = datetime.now(UTC)
    job = ProductOperation(
        tenant_id=tenant_id,
        id=identifier,
        actor_id=owner_id,
        product_id=product_id,
        project_id=project_id,
        binding_id=binding.id,
        binding_generation=binding.generation,
        operation=branch.OPERATION,
        key_hash=key_hash,
        request_hash=branch.target_digest(body),
        request=body,
        state="succeeded",
        receipt=deepcopy(target),
        expires_at=datetime.max.replace(tzinfo=UTC),
        created_at=now,
        updated_at=now,
        completed_at=now,
    )
    try:
        async with db.begin_nested():
            db.add(job)
            await db.flush()
    except IntegrityError:
        existing = await db.get(ProductOperation, (tenant_id, identifier), populate_existing=True)
        if existing is None or not _same_request(existing.request, body):
            raise HTTPException(409, detail={"code": "idempotency_conflict"}) from None
        target = await branch.resolve(
            db, tenant_id=tenant_id, product_id=product_id, project_id=project_id, owner_id=owner_id, ref=branch.target_ref(existing.receipt)
        )
    await db.commit()
    return prepared_view(target)


def create_router(backend_dependency):
    router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/security/continuum", tags=["l5-security"])

    @router.get("/branches", operation_id="listContinuumBranches")
    async def branches(
        product_id: str,
        project_id: str,
        response: Response,
        source_connection_id: str = Query(min_length=1, max_length=255),
        repository_id: str = Query(pattern=r"^[0-9]+$"),
        page: int = Query(1, ge=1, le=100),
        branch: str | None = Query(None, min_length=1, max_length=255),
        backend=Depends(backend_dependency),
    ):
        response.headers["Cache-Control"] = "no-store"
        return await discover(backend, product_id, project_id, source_connection_id, repository_id, page=page, selected=branch)

    @router.post("/targets", operation_id="prepareContinuumTarget")
    async def target(
        product_id: str,
        project_id: str,
        body: TargetRequest,
        response: Response,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        backend=Depends(backend_dependency),
    ):
        if idempotency_key is None:
            raise HTTPException(428, detail={"code": "precondition_required"})
        if re.fullmatch(r"[A-Za-z0-9_-]{16,128}", idempotency_key) is None:
            raise HTTPException(422, detail={"code": "validation_error"})
        response.headers["Cache-Control"] = "no-store"
        return await prepare(backend, product_id, project_id, body, idempotency_key)

    return router
