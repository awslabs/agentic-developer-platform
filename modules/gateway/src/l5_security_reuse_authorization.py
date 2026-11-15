"""Owner consent to reuse an exact retained Security result, never execute work.

Execution grants and binding generations are deliberately not renewed. Consent
uses the existing Product operation journal and is revalidated on every copied
result release, including callbacks from the durable consumer.
"""

from datetime import UTC, datetime, timedelta
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from adp_platform_common.l5_contributions.contract import digest, kind_of
from fastapi import APIRouter, Depends, Header, HTTPException, Response
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration
from l5_services.models.evidence import AssessmentResult
from l5_services.models.publication import Publication
from l5_services.models.result import ResultDetail
from l5_services.models.run import Run
from l5_services.models.source_retention import SourceRetention
from l5_services.publication.contributions import validate_receipt
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError

from src.products.models import Product, ProductOperation, Project
from src.shared.identity.product_scope import owner_scope, product_member
from src.shared.models.audit import AuditLog
from src.shared.models.vault import CredentialServiceDelegation
from src.tasks.product_evidence_identity import TaskEvidenceReader

OPERATION = "authorizeSecurityResultReuse"


def denied(status=404, code="not_found"):
    return HTTPException(status, detail={"code": code})


def aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


async def owner(backend, product_id, project_id, result_id, *, active=True, existing_package=False):
    actor, db = backend.actor, backend.db
    authenticated_owner = getattr(actor, "auth_source", None) == "jwt" and getattr(actor, "token_use", None) == "access"
    package_reader = existing_package and isinstance(actor, TaskEvidenceReader)
    if actor.account_type != "human" or not (authenticated_owner or package_reader):
        raise denied()
    member = await product_member(db, user_id=actor.user_id, org_id=actor.org_id, username=actor.cognito_username)
    product = await db.scalar(
        select(Product)
        .where(
            Product.id == product_id,
            owner_scope(member, actor.org_id) if member else False,
        )
        .execution_options(populate_existing=True)
    )
    project = await db.get(Project, (actor.org_id, project_id), populate_existing=True)
    result = await db.get(AssessmentResult, (actor.org_id, result_id), populate_existing=True)
    run = await db.get(Run, (actor.org_id, result.run_id), populate_existing=True) if result else None
    config = await db.get(Configuration, (actor.org_id, run.configuration_id), populate_existing=True) if run else None
    if (
        member is None
        or product is None
        or project is None
        or run is None
        or config is None
        or run.service_id != "security"
        or config.service_id != "security"
        or (run.product_id, run.project_id) != (product_id, project_id)
        or (config.product_id, config.project_id) != (product_id, project_id)
        or product.owner_user_id != member.id
        or config.owner_id != member.id
        or ((run.admission or {}).get("scope") or {}).get("owner_id") != member.id
        or (active and (product.archived_at is not None or project.archived_at is not None))
    ):
        raise denied()
    return member, run, result


async def selection(backend, product_id, project_id, result_id, *, existing_package=False):
    from src.l5_integration import GatewayConfigurationBackend
    from src.l5_service_identity import worker_id

    member, run, result = await owner(backend, product_id, project_id, result_id, existing_package=existing_package)
    # A signed login subject and its canonical workspace identity are the same
    # human. Preserve the verified token's private claims while resolving it.
    reader = GatewayConfigurationBackend(backend.db, backend.actor.model_copy(update={"user_id": member.id}))
    visible = await reader.get_run(product_id, project_id, "security", run.run_id)
    db = backend.db
    detail = await db.get(ResultDetail, (run.tenant_id, result_id), populate_existing=True)
    binding = await db.get(Binding, (run.tenant_id, run.binding_id), populate_existing=True)
    sources = run.input.get("sources")
    admission = run.admission or {}
    result_scope = admission.get("scope")
    if (
        visible.run_id != run.run_id
        or detail is None
        or binding is None
        or run.state != "succeeded"
        or run.provider_state != "completed"
        or not isinstance(sources, list)
        or not sources
        or not run.native_job_ref
        or not isinstance(result_scope, dict)
        or (run.scope is not None and run.scope != result_scope)
        or detail.payload.get("result_id") != result_id
        or detail.payload.get("run_id") != run.run_id
        or detail.payload.get("revision") != result.version
        or detail.payload.get("scope") != result_scope
        or detail.payload.get("native_job_ref") != run.native_job_ref
        or (binding.product_id, binding.project_id, binding.configuration_id, binding.service_id)
        != (product_id, project_id, run.configuration_id, "security")
        or binding.state not in {"ready", "cleaned"}
        or any(
            not isinstance(source, dict)
            or source.get("tenant_id") != run.tenant_id
            or source.get("project_id") != project_id
            or any(
                not isinstance(source.get(key), str) or not source[key]
                for key in ("source_connection_id", "record_type", "record_id", "record_revision")
            )
            or source["record_revision"].lower() in {"head", "latest", "null"}
            for source in sources
        )
    ):
        raise denied()
    if await db.scalar(
        select(SourceRetention.artifact_id)
        .where(
            SourceRetention.tenant_id == run.tenant_id,
            SourceRetention.run_id == run.run_id,
            SourceRetention.revoked_at.is_not(None),
        )
        .limit(1)
    ):
        raise denied()
    grant = await db.get(CredentialServiceDelegation, admission.get("delegation_id"), populate_existing=True)
    parent = (
        await db.get(CredentialServiceDelegation, grant.parent_delegation_id, populate_existing=True)
        if grant and grant.parent_delegation_id
        else None
    )
    # This consent covers expired execution authority. It cannot undo an explicit
    # revocation of either original delegation, or repair altered admission data.
    if (
        grant is None
        or parent is None
        or grant.revision != admission.get("delegation_version")
        or any(
            g.revoked_at is not None
            or g.tenant_id != run.tenant_id
            or (g.product_id, g.project_id) != (product_id, project_id)
            or g.service_id != worker_id("security")
            or g.created_by != member.id
            or g.binding_generation != run.binding_generation
            or run.input.get("capability") not in g.capabilities
            or "source:read" not in g.operations
            or any(source not in g.sources for source in sources)
            for g in (grant, parent)
        )
    ):
        raise denied()
    publications = (
        await db.scalars(
            select(Publication)
            .where(
                Publication.tenant_id == run.tenant_id,
                Publication.result_id == result_id,
                Publication.result_version == result.version,
                Publication.destination == "product-context",
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(publications) != 1:
        raise denied(409, "publication_incomplete")
    publication = publications[0]
    payload = publication.payload
    expected_ref = {
        "tenant_id": run.tenant_id,
        "project_id": project_id,
        "source_connection_id": "l5-security",
        "record_type": "security_result",
        "record_id": result_id,
        "record_revision": str(result.version),
    }
    if (
        publication.state != "published"
        or publication.schema_version != "1.0"
        or publication.invalidation_watermark != 0
        or publication.applied_watermark != 0
        or publication.invalidation is not None
        or payload.get("invalidation_watermark") != 0
        or kind_of(payload) != "security_result"
        or payload.get("schema_version") != "1.0"
        or payload.get("contribution_id") != publication.publication_id
        or payload.get("run_id") != run.run_id
        or payload.get("scope") != result_scope
        or payload.get("result_ref") != expected_ref
        or payload.get("source_refs") != sources
        or payload.get("native_job_ref") != run.native_job_ref
        or not payload.get("manifest_ref")
        or publication.contribution_hash != digest(payload)
    ):
        raise denied()
    try:
        validate_receipt(publication, publication.receipt)
    except (ValueError, KeyError, TypeError):
        raise denied() from None
    scope = {
        "schema_version": "security-result-reuse/v1",
        "tenant_id": run.tenant_id,
        "product_id": product_id,
        "project_id": project_id,
        "actor_id": member.id,
        "actions": ["read", "use"],
        "run_id": run.run_id,
        "result_id": result_id,
        "result_revision": result.version,
        "result_digest": digest(detail.payload),
        "native_result_digest": digest(result.payload),
        "native_job_ref": run.native_job_ref,
        "source_refs": sources,
        "result_scope": result_scope,
        "admission_digest": digest(admission),
        "input_digest": digest(run.input),
        "binding": {"id": binding.binding_id, "generation": binding.generation, "state": binding.state, "configuration_id": binding.configuration_id},
        "execution_delegations": [{"id": g.id, "revision": g.revision, "expires_at": aware(g.expires_at).isoformat()} for g in (grant, parent)],
        "publication": {
            "publication_id": publication.publication_id,
            "revision": publication.revision,
            "contribution_hash": publication.contribution_hash,
            "receipt_digest": digest(publication.receipt),
        },
    }
    return run, scope


def query(backend, actor_id, result_id):
    return (
        select(ProductOperation)
        .where(
            ProductOperation.tenant_id == backend.actor.org_id,
            ProductOperation.actor_id == actor_id,
            ProductOperation.operation == OPERATION,
            ProductOperation.request["scope"]["result_id"].as_string() == result_id,
        )
        .execution_options(populate_existing=True)
    )


async def current_reuse(backend, run, publication):
    if backend.actor.account_type != "human" or run.service_id != "security" or publication.destination != "product-context":
        return None
    grants = (
        await backend.db.scalars(
            query(backend, ((run.admission or {}).get("scope") or {}).get("owner_id"), publication.result_id)
            .where(
                ProductOperation.state == "succeeded",
                ProductOperation.expires_at > datetime.now(UTC),
            )
            .limit(2)
        )
    ).all()
    if len(grants) != 1:
        return None
    try:
        _, scope = await selection(backend, run.product_id, run.project_id, publication.result_id, existing_package=True)
    except HTTPException:
        return None
    grant = grants[0]
    if (
        grant.request.get("scope") != scope
        or grant.request_hash != digest(grant.request)
        or (grant.product_id, grant.project_id) != (run.product_id, run.project_id)
        or grant.request.get("expires_at") != aware(grant.expires_at).isoformat()
        or (grant.receipt or {}).get("revision") != 1
    ):
        return None
    return {"authorization_id": grant.id, "revision": 1, "scope_digest": digest(scope)}


class Consent(BaseModel):
    model_config = ConfigDict(extra="forbid")
    scope_digest: str = Field(pattern=r"^[a-f0-9]{64}$")
    expires_at: AwareDatetime
    reason: str = Field(min_length=1, max_length=2000)


def view(grant):
    return {
        "authorization_id": grant.id,
        "revision": grant.receipt["revision"],
        "scope_digest": digest(grant.request["scope"]),
        "expires_at": aware(grant.expires_at).isoformat(),
        "revoked_at": grant.receipt.get("revoked_at"),
        "reason": grant.request["reason"],
    }


def create_router(backend_dependency):
    router = APIRouter(prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}/results/{result_id}", tags=["l5-reuse"])

    def selected_backend(service_id: Literal["security"], backend=Depends(backend_dependency)):
        return backend

    @router.get("/context-reuse-scope")
    async def preview(product_id: str, project_id: str, result_id: str, response: Response, backend=Depends(selected_backend)):
        _, scope = await selection(backend, product_id, project_id, result_id)
        hashed = digest(scope)
        response.headers.update({"Cache-Control": "no-store", "ETag": f'"{hashed}"'})
        return {"scope": scope, "scope_digest": hashed, "maximum_lifetime_seconds": 86400}

    @router.get("/context-reuse-authorizations")
    async def list_grants(product_id: str, project_id: str, result_id: str, response: Response, backend=Depends(selected_backend)):
        member, _, _ = await owner(backend, product_id, project_id, result_id, active=False)
        response.headers["Cache-Control"] = "no-store"
        return {
            "items": [
                view(row)
                for row in (
                    await backend.db.scalars(query(backend, member.id, result_id).order_by(ProductOperation.created_at.desc()).limit(100))
                ).all()
            ]
        }

    @router.post("/context-reuse-authorizations")
    async def authorize(
        product_id: str,
        project_id: str,
        result_id: str,
        body: Consent,
        response: Response,
        if_match: str | None = Header(None),
        idempotency_key: str | None = Header(None, min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$"),
        backend=Depends(selected_backend),
    ):
        if if_match is None or idempotency_key is None:
            raise denied(428, "precondition_required")
        member, _, _ = await owner(backend, product_id, project_id, result_id)
        await backend.db.scalar(
            select(AssessmentResult)
            .where(
                AssessmentResult.tenant_id == backend.actor.org_id,
                AssessmentResult.result_id == result_id,
            )
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        _, scope = await selection(backend, product_id, project_id, result_id)
        hashed, now = digest(scope), datetime.now(UTC)
        if body.scope_digest != hashed or if_match != f'"{hashed}"':
            raise denied(412, "reuse_scope_changed")
        if not now + timedelta(minutes=1) < body.expires_at <= now + timedelta(days=1):
            raise denied(422, "expiry_invalid")
        key_hash = digest([result_id, idempotency_key])
        identifier = str(uuid5(NAMESPACE_URL, digest([OPERATION, backend.actor.org_id, member.id, key_hash])))
        request = {"scope": scope, "expires_at": body.expires_at.astimezone(UTC).isoformat(), "reason": body.reason}
        grant = await backend.db.get(ProductOperation, (backend.actor.org_id, identifier), populate_existing=True)
        if grant is not None:
            if grant.operation != OPERATION or grant.actor_id != member.id or grant.request != request or grant.request_hash != digest(request):
                raise denied(409, "idempotency_conflict")
            if grant.state != "succeeded" or aware(grant.expires_at) <= now:
                raise denied(409, "authorization_inactive")
        else:
            if await backend.db.scalar(
                query(backend, member.id, result_id)
                .where(
                    ProductOperation.state == "succeeded",
                    ProductOperation.expires_at > now,
                )
                .limit(1)
            ):
                raise denied(409, "authorization_active")
            grant = ProductOperation(
                tenant_id=backend.actor.org_id,
                id=identifier,
                actor_id=member.id,
                product_id=product_id,
                project_id=project_id,
                operation=OPERATION,
                key_hash=key_hash,
                request_hash=digest(request),
                request=request,
                state="succeeded",
                expires_at=body.expires_at,
                receipt={"revision": 1},
                completed_at=now,
            )
            backend.db.add(grant)
            backend.db.add(
                AuditLog(
                    org_id=backend.actor.org_id,
                    actor_id=member.id,
                    event_type="security_result_reuse_authorized",
                    details={"authorization_id": identifier, "scope_digest": hashed, "result_id": result_id, "reason": body.reason},
                )
            )
            try:
                await backend.db.commit()
            except IntegrityError:
                await backend.db.rollback()
                raise denied(409, "authorization_conflict") from None
        response.headers.update({"Cache-Control": "no-store", "ETag": f'"{grant.receipt["revision"]}"'})
        return view(grant)

    @router.delete("/context-reuse-authorizations/{authorization_id}")
    async def revoke(
        product_id: str,
        project_id: str,
        result_id: str,
        authorization_id: str,
        response: Response,
        if_match: str | None = Header(None),
        backend=Depends(selected_backend),
    ):
        member, _, _ = await owner(backend, product_id, project_id, result_id, active=False)
        grant = await backend.db.scalar(
            query(backend, member.id, result_id)
            .where(
                ProductOperation.id == authorization_id,
            )
            .with_for_update()
        )
        if grant is None:
            raise denied()
        if if_match is None:
            raise denied(428, "precondition_required")
        if if_match != f'"{grant.receipt["revision"]}"':
            raise denied(412, "stale_revision")
        if grant.state == "succeeded":
            grant.state = "revoked"
            grant.receipt = {"revision": grant.receipt["revision"] + 1, "revoked_at": datetime.now(UTC).isoformat()}
            backend.db.add(
                AuditLog(
                    org_id=backend.actor.org_id,
                    actor_id=member.id,
                    event_type="security_result_reuse_revoked",
                    details={"authorization_id": grant.id},
                )
            )
            await backend.db.commit()
        response.headers.update({"Cache-Control": "no-store", "ETag": f'"{grant.receipt["revision"]}"'})
        return view(grant)

    return router
