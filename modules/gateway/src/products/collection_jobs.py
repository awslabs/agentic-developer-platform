"""Admit and lease bounded collection work from explicit Product source grants."""

import hashlib
import hmac
import json
import os
import secrets
from datetime import datetime, timedelta
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import and_, or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.connector_context_routes import ResolveContextInput, _authorize, _aware, _flags_enabled, _lock_module
from src.internal.connector_work_authority import get_connector_work_authorizer
from src.internal.l5_product_routes import service_actor
from src.product_onboarding.routes import fingerprint, preconditions
from src.product_onboarding.source_discovery import connector_credential
from src.products.insights_policy import LEGACY_MODES, SOURCE_MODES, policy_allows_feed, selected_feed
from src.products.models import (
    ConnectorCell,
    ConnectorCollectionGrant,
    ConnectorOperationContext,
    ConnectorPolicyRealm,
    Product,
    ProductInsightsPolicy,
    ProductOperation,
    ProductSourceBinding,
)
from src.products.routes import scoped_product
from src.products.source_routes import binding_view, collection_connection_access, native_gitlab_repository_id
from src.shared.database import get_db
from src.shared.identity.product_scope import product_member, service_product_scope
from src.shared.models.base import new_uuid, utcnow
from src.shared.models.vault import CredentialServiceDelegation
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["collection-jobs"])
LEASE = timedelta(seconds=120)
COLLECTION_KINDS = {
    "github": "repository",
    "jira": "tracker",
    "gitlab": "repository",
    "sonarqube": "quality_project",
    "jenkins": "ci_job",
    "argocd": "deployment_application",
    "pagerduty": "incident_service",
    "linear": "tracker_team",
    "slack": "communication_channel",
}


class CollectionJobInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    grant_ids: list[str] = Field(min_length=1, max_length=20)
    cutoff: datetime
    page_size: int = Field(default=100, ge=1, le=100)
    page_limit: int = Field(default=5, ge=1, le=5)
    source_refresh: bool = False
    continuation_cursor: str | None = Field(default=None, min_length=1, max_length=512)
    story_history: bool = False


class PolicyAdmissionInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=36)
    project_id: str = Field(min_length=1, max_length=255)
    binding_id: str = Field(min_length=1, max_length=36)
    binding_generation: int = Field(ge=1)
    mode: Literal["repository.story_history.v1", "pipeline.runs.v1", "repository.deployments.v1", "backlog.issue_snapshot.v1"] | None = None
    cell_id: str = Field(min_length=1, max_length=36)
    cutoff: datetime
    page_size: int = Field(default=100, ge=1, le=100)
    page_limit: int = Field(default=5, ge=1, le=5)
    continuation_cursor: str | None = Field(default=None, min_length=1, max_length=512)


class SourceRenewalInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str = Field(min_length=1, max_length=36)
    project_id: str = Field(min_length=1, max_length=255)
    binding_id: str = Field(min_length=1, max_length=36)
    binding_generation: int = Field(ge=1)
    policy_revision: int = Field(ge=1)
    cell_id: str = Field(min_length=1, max_length=36)


class ClaimInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    claim_key: str = Field(min_length=16, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")


class PickupInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    cell_id: str = Field(min_length=1, max_length=36)


class LeaseInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    attempt_id: str = Field(min_length=1, max_length=64)
    lease_fence: int = Field(ge=1, le=10)


class FinishInput(LeaseInput):
    state: Literal["succeeded", "failed", "cancelled"]
    content_digest: str | None = Field(default=None, pattern=r"^[0-9a-f]{64}$")
    batch_id: str | None = Field(default=None, pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")
    items: int | None = Field(default=None, ge=0, le=100000)
    batch_attempt_id: str | None = Field(default=None, min_length=1, max_length=64)
    continuation_cursor: str | None = Field(default=None, min_length=1, max_length=512)


def source_request(job, child, delegation):
    return ResolveContextInput(
        product_id=job.product_id,
        project_id=job.project_id,
        grant_id=child.request["grant_id"],
        delegation_id=delegation.id,
        delegation_revision=delegation.revision,
        operation_id=child.id,
        attempt_id=child.lease_owner,
    )


def feed_identity(job):
    admission = job.request.get("insights_admission") or {}
    mode = admission.get("mode")
    return {"feed_mode": mode, "feed_generation": admission["binding_generation"]} if mode else {}


def collection_window_end(job):
    created_at = _aware(job.created_at)
    if not job.request.get("source_refresh"):
        return created_at.isoformat()
    try:
        cursor = json.loads(job.request.get("continuation_cursor") or "{}")
        window_end = datetime.fromisoformat(cursor.get("until", created_at.isoformat()))
        if window_end.tzinfo is None or window_end > created_at:
            raise ValueError()
    except (ValueError, TypeError, AttributeError):
        raise HTTPException(409, detail={"code": "invalid_collection_window"}) from None
    return window_end.isoformat()


async def enabled(db, tenant):
    admission = await _lock_module(db, tenant)
    if not _flags_enabled() or admission is not None and not admission.enabled:
        raise HTTPException(503, detail={"code": "feature_disabled"})


def insights_controller(cell):
    return cell.insights_controller_id or cell.workload_id


def controller_cells(service):
    return or_(
        ConnectorCell.insights_controller_id == service.agent_registry_id,
        and_(ConnectorCell.insights_controller_id.is_(None), ConnectorCell.workload_id == service.agent_registry_id),
    )


async def current_insights_policy(db, job):
    revision = job.request.get("insights_policy_revision")
    if revision is None:
        return
    policy = await db.get(ProductInsightsPolicy, (job.tenant_id, job.product_id, job.project_id), populate_existing=True)
    if policy is None or not policy.enabled or policy.revision != revision:
        raise HTTPException(409, detail={"code": "stale_insights_policy"})
    for source in job.request.get("insights_sources", []):
        if not policy_allows_feed(policy.feeds, source):
            raise HTTPException(409, detail={"code": "stale_insights_policy"})


@router.get("/internal/v1/collection-jobs/insights-selections", dependencies=[Depends(verify_internal_or_irsa)])
async def insights_selections(
    request: Request,
    response: Response,
    cell_id: str = Query(min_length=1, max_length=36),
    cursor: str | None = Query(default=None, min_length=1, max_length=36),
    db: AsyncSession = Depends(get_db),
):
    service = service_actor(request)
    cells = (
        await db.scalars(
            select(ConnectorCell).where(ConnectorCell.id == cell_id, controller_cells(service), ConnectorCell.state == "active").limit(2)
        )
    ).all()
    if len(cells) != 1:
        raise HTTPException(404, detail={"code": "not_found"})
    cell = cells[0]
    await enabled(db, cell.tenant_id)
    query = select(ProductInsightsPolicy).where(
        ProductInsightsPolicy.tenant_id == cell.tenant_id,
        ProductInsightsPolicy.project_id == cell.project_id,
        ProductInsightsPolicy.enabled.is_(True),
    )
    if cursor is not None:
        query = query.where(ProductInsightsPolicy.product_id > cursor)
    policies = (await db.scalars(query.order_by(ProductInsightsPolicy.product_id).limit(11))).all()
    items = []
    for policy in policies[:10]:
        product = await db.get(Product, (cell.tenant_id, policy.product_id))
        if product is None or product.archived_at is not None:
            continue
        member = await product_member(db, user_id=product.owner_user_id, org_id=cell.tenant_id)
        if member is None or member.id != product.owner_user_id:
            continue
        owner = service.model_copy(
            update={"account_type": "human", "user_id": member.id, "org_id": cell.tenant_id, "team_id": member.team_id, "is_admin": False}
        )
        try:
            await scoped_product(db, owner, product.id, cell.project_id)
        except HTTPException:
            continue
        feeds = []
        renewals = {}
        for selection in policy.feeds[:20]:
            mode = selection.get("mode", LEGACY_MODES.get(selection.get("feed")))
            if mode not in SOURCE_MODES.get(selection.get("feed"), ()):
                continue
            binding = await db.get(ProductSourceBinding, (cell.tenant_id, selection.get("binding_id")), populate_existing=True)
            if (
                binding is None
                or binding.project_id != cell.project_id
                or binding.unlinked_at is not None
                or binding.provider != selection["feed"]
                or binding.kind != COLLECTION_KINDS.get(binding.provider)
                or binding.generation != selection.get("binding_generation")
                or binding.status != "healthy"
                or await collection_connection_access(db, owner, binding, product.id) is None
            ):
                continue
            try:
                valid_until = datetime.fromisoformat(binding.observed["stale_after"].replace("Z", "+00:00"))
                renewal_due = valid_until <= utcnow() + timedelta(minutes=5)
            except (KeyError, TypeError, ValueError):
                renewal_due = True
            if renewal_due:
                renewals[binding.id] = {
                    "product_id": product.id,
                    "project_id": cell.project_id,
                    "cell_id": cell.id,
                    "binding_id": binding.id,
                    "binding_generation": binding.generation,
                    "policy_revision": policy.revision,
                }
            if binding_view(binding, True)["status"] == "healthy":
                feeds.append({"source_id": binding.id, "feed": mode, "grant_id": binding.id, "binding_generation": binding.generation})
        native_delegations = {}
        grants = (
            await db.scalars(
                select(CredentialServiceDelegation)
                .where(
                    CredentialServiceDelegation.tenant_id == cell.tenant_id,
                    CredentialServiceDelegation.product_id == product.id,
                    CredentialServiceDelegation.project_id == cell.project_id,
                    CredentialServiceDelegation.service_id == service.agent_registry_id,
                    CredentialServiceDelegation.revoked_at.is_(None),
                    CredentialServiceDelegation.expires_at > utcnow(),
                )
                .limit(101)
                .execution_options(populate_existing=True)
            )
        ).all()
        if len(grants) <= 100:
            for grant in grants:
                for source in ("adp.delivery", "adp.usage"):
                    if (
                        source in grant.sources
                        and source not in native_delegations
                        and await service_product_scope(db, service, grant.id, product.id, cell.project_id, "product:read") is not None
                    ):
                        native_delegations[source] = grant.id
        from src.products.insights_native_policy import native_sources, policy_reference

        # Explicit owner opt-in authorizes Product-native history without
        # manufacturing a repository credential delegation.
        for source in native_sources(policy):
            native_delegations[source] = policy_reference(policy, cell)
        if feeds or native_delegations or renewals:
            items.append(
                {
                    "tenant_id": cell.tenant_id,
                    "project_id": cell.project_id,
                    "product_id": product.id,
                    "generation": str(policy.revision),
                    "interval_seconds": policy.interval_seconds,
                    "cell_id": cell.id,
                    "feeds": feeds,
                    "native_delegations": native_delegations,
                    **({"renewals": list(renewals.values())} if renewals else {}),
                }
            )
    response.headers["Cache-Control"] = "no-store"
    return {"items": items, "next_cursor": policies[9].product_id if len(policies) > 10 else None}


@router.post("/internal/v1/collection-jobs/insights-source-renewal", dependencies=[Depends(verify_internal_or_irsa)])
async def renew_insights_source(body: SourceRenewalInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    from src.products.insights_source_renewal import renew_selected_binding

    result = await renew_selected_binding(db, service_actor(request), body)
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/internal/v1/collection-jobs/insights-admission", status_code=201, dependencies=[Depends(verify_internal_or_irsa)])
async def admit_insights_job(
    body: PolicyAdmissionInput,
    request: Request,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    db: AsyncSession = Depends(get_db),
):
    service = service_actor(request)
    preconditions(idempotency_key, needs_revision=False)
    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.id == body.cell_id,
                ConnectorCell.project_id == body.project_id,
                controller_cells(service),
                ConnectorCell.state == "active",
            )
            .with_for_update()
            .execution_options(populate_existing=True)
            .limit(2)
        )
    ).all()
    if len(cells) != 1:
        raise HTTPException(404, detail={"code": "not_found"})
    cell = cells[0]
    await enabled(db, cell.tenant_id)
    product = await db.get(Product, (cell.tenant_id, body.product_id), populate_existing=True)
    policy = await db.scalar(
        select(ProductInsightsPolicy)
        .where(
            ProductInsightsPolicy.tenant_id == cell.tenant_id,
            ProductInsightsPolicy.product_id == body.product_id,
            ProductInsightsPolicy.project_id == body.project_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if product is None or product.archived_at is not None or policy is None or not policy.enabled:
        raise HTTPException(404, detail={"code": "not_found"})
    member = await product_member(db, user_id=product.owner_user_id, org_id=cell.tenant_id)
    if member is None or member.id != product.owner_user_id:
        raise HTTPException(404, detail={"code": "not_found"})
    owner = service.model_copy(
        update={"account_type": "human", "user_id": member.id, "org_id": cell.tenant_id, "team_id": member.team_id, "is_admin": False}
    )
    await scoped_product(db, owner, body.product_id, body.project_id)
    binding = await db.get(ProductSourceBinding, (cell.tenant_id, body.binding_id), populate_existing=True)
    if binding is None or binding.project_id != body.project_id or binding.unlinked_at is not None:
        raise HTTPException(404, detail={"code": "not_found"})
    source = selected_feed(binding.provider, binding.id, body.binding_generation, body.mode)
    if (
        binding.generation != body.binding_generation
        or body.mode is not None
        and body.mode not in SOURCE_MODES.get(binding.provider, ())
        or not policy_allows_feed(policy.feeds, source)
    ):
        raise HTTPException(409, detail={"code": "stale_insights_policy"})
    realm = await db.get(ConnectorPolicyRealm, (cell.tenant_id, body.project_id, cell.realm_id, cell.realm_revision))
    if realm is None or realm.state != "active" or binding.kind != COLLECTION_KINDS.get(binding.provider):
        raise HTTPException(409, detail={"code": "stale_source"})
    connection = await collection_connection_access(db, owner, binding, body.product_id, lock=True)
    if connection is None or binding_view(binding, True)["status"] != "healthy":
        raise HTTPException(409, detail={"code": "stale_source"})
    native_gitlab = binding.managed_gitlab_product_id is not None
    if native_gitlab and (binding.managed_gitlab_product_id != body.product_id or not native_gitlab_repository_id(binding.native_id)):
        raise HTTPException(409, detail={"code": "stale_source"})
    if (
        binding.provider == "gitlab"
        and not native_gitlab
        and (not connector_credential("gitlab", connection) or not native_gitlab_repository_id(binding.native_id))
    ):
        raise HTTPException(409, detail={"code": "stale_source"})
    source_revision = (binding.observed or {}).get("source_revision")
    if not isinstance(source_revision, str) or not source_revision:
        raise HTTPException(409, detail={"code": "stale_source"})
    source_ref = {
        "tenant_id": cell.tenant_id,
        "project_id": body.project_id,
        "source_connection_id": binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id,
        "record_type": binding.kind,
        "record_id": binding.native_id,
        "record_revision": source_revision,
    }
    key = fingerprint({"insights": idempotency_key, "tenant": cell.tenant_id, "product": body.product_id, "service": service.agent_registry_id})
    key_hash = fingerprint({"key": key})
    previous = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == cell.tenant_id,
            ProductOperation.actor_id == member.id,
            ProductOperation.operation == "collectConnectorSources",
            ProductOperation.key_hash == key_hash,
        )
    )
    if previous is not None:
        expected = {
            "binding_id": binding.id,
            "binding_generation": binding.generation,
            "source_ref": source_ref,
            "policy_revision": policy.revision,
            **({"mode": body.mode} if body.mode is not None else {}),
        }
        if (
            previous.request.get("insights_admission") != expected
            or previous.request.get("cell_id") != cell.id
            or previous.request.get("insights_controller", previous.request.get("consumer")) != service.agent_registry_id
            or previous.request.get("consumer") != cell.workload_id
            or previous.request.get("insights_controller_revision", cell.routing_revision) != cell.routing_revision
            or datetime.fromisoformat(previous.request["cutoff"].replace("Z", "+00:00")) != body.cutoff
            or previous.request.get("page_size") != body.page_size
            or previous.request.get("page_limit") != body.page_limit
            or previous.request.get("continuation_cursor") != body.continuation_cursor
            or previous.state not in ("pending", "running", "succeeded")
            or _aware(previous.expires_at) <= utcnow()
        ):
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        response.status_code = 200
        response.headers["Cache-Control"] = "no-store"
        return {"job_id": previous.id, "tenant_id": cell.tenant_id, "state": previous.state}

    if body.continuation_cursor is not None and body.mode is not None:
        try:
            pinned_cursor = json.loads(body.continuation_cursor)
            if (
                not isinstance(pinned_cursor, dict)
                or pinned_cursor.get("feed_mode") != body.mode
                or pinned_cursor.get("feed_generation") != binding.generation
            ):
                raise ValueError()
        except (ValueError, TypeError):
            raise HTTPException(409, detail={"code": "stale_feed_cursor"}) from None

    now = utcnow()
    grant = ConnectorCollectionGrant(
        tenant_id=cell.tenant_id,
        project_id=body.project_id,
        binding_id=binding.id,
        binding_generation=binding.generation,
        cell_id=cell.id,
        consumer=cell.workload_id,
        purpose="collection",
        source_selections=[source_ref],
        granting_actor_id=member.id,
        policy_revision=realm.revision,
        expires_at=now + timedelta(minutes=30),
    )
    db.add(grant)
    # The enabled project feed authorizes collection and publication together.
    # Keep export authority bounded to this owner, cell, binding and source pin.
    if body.mode is not None:
        db.add(
            ConnectorCollectionGrant(
                tenant_id=grant.tenant_id,
                project_id=grant.project_id,
                binding_id=grant.binding_id,
                binding_generation=grant.binding_generation,
                cell_id=grant.cell_id,
                consumer=grant.consumer,
                purpose="export",
                source_selections=grant.source_selections,
                granting_actor_id=grant.granting_actor_id,
                policy_revision=grant.policy_revision,
                expires_at=grant.expires_at,
            )
        )
    await db.flush()
    if native_gitlab:
        db.add(
            ProductOperation(
                tenant_id=cell.tenant_id,
                product_id=body.product_id,
                project_id=body.project_id,
                actor_id=member.id,
                operation="createCollectionGrant",
                key_hash=fingerprint({"insights_grant": key, "binding": binding.id}),
                request_hash=fingerprint({"source_ref": source_ref, "policy_revision": policy.revision}),
                request={"managed_home_revision": connection.revision},
                receipt={"grant_id": grant.id},
                binding_id=binding.id,
                binding_generation=binding.generation,
                expires_at=grant.expires_at,
            )
        )
    collection = CollectionJobInput(
        grant_ids=[grant.id],
        cutoff=body.cutoff,
        page_size=body.page_size,
        page_limit=body.page_limit,
        source_refresh=body.mode is not None,
        story_history=body.mode == "repository.story_history.v1",
        continuation_cursor=body.continuation_cursor,
    )
    try:
        return await _create_job(
            body.product_id,
            body.project_id,
            collection,
            response,
            key,
            product.revision,
            db,
            owner,
            insights_controller_id=service.agent_registry_id,
            insights_admission={
                "binding_id": binding.id,
                "binding_generation": binding.generation,
                "source_ref": source_ref,
                "policy_revision": policy.revision,
                **({"mode": body.mode} if body.mode is not None else {}),
            },
        )
    except Exception:
        await db.rollback()
        raise


@router.post("/internal/v1/collection-jobs/pickup", dependencies=[Depends(verify_internal_or_irsa)])
async def pickup_job(body: PickupInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    actor = service_actor(request)
    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(ConnectorCell.id == body.cell_id, ConnectorCell.workload_id == actor.agent_registry_id, ConnectorCell.state == "active")
            .limit(2)
        )
    ).all()
    if len(cells) != 1:
        raise HTTPException(404, detail={"code": "not_found"})
    cell = cells[0]
    await enabled(db, cell.tenant_id)
    now = utcnow()
    job = await db.scalar(
        select(ProductOperation)
        .where(
            ProductOperation.tenant_id == cell.tenant_id,
            ProductOperation.project_id == cell.project_id,
            ProductOperation.operation == "collectConnectorSources",
            ProductOperation.request["cell_id"].as_string() == cell.id,
            ProductOperation.request["consumer"].as_string() == actor.agent_registry_id,
            or_(
                ProductOperation.state == "pending",
                and_(ProductOperation.state == "running", ProductOperation.lease_until <= now),
                and_(
                    ProductOperation.state == "succeeded",
                    ProductOperation.expires_at > now,
                    or_(
                        ProductOperation.request["pipeline_publication_required"].as_boolean().is_(True),
                        ProductOperation.request["story_publication_required"].as_boolean().is_(True),
                        ProductOperation.request["jira_publication_required"].as_boolean().is_(True),
                    ),
                    ProductOperation.request["published_version"].as_string().is_(None),
                    or_(
                        ProductOperation.receipt["continuation_cursor"].as_string().is_(None),
                        and_(
                            ProductOperation.request["source_refresh"].as_boolean().is_(True),
                            ProductOperation.request["insights_admission"]["mode"].as_string().in_(
                                ("pipeline.runs.v1", "repository.deployments.v1")
                            ),
                        ),
                    ),
                ),
            ),
        )
        .order_by(ProductOperation.created_at, ProductOperation.id)
        .limit(1)
    )
    response.headers["Cache-Control"] = "no-store"
    if job is None:
        return {"job": None}
    try:
        _, job, children = await owned_job(db, request, cell.tenant_id, job.id)
    except HTTPException as error:
        if error.status_code == 409 and error.detail == {"code": "collection_retired"}:
            return {"job": None}
        raise
    try:
        await current_insights_policy(db, job)
    except HTTPException as error:
        if error.status_code != 409 or error.detail != {"code": "stale_insights_policy"}:
            raise
        await retire_job(db, job, children, "failed", None)
        await db.commit()
        return {"job": None}
    if job.state == "succeeded":
        if _aware(job.expires_at) <= now:
            return {"job": None}
        return {
            "job": {
                "job_id": job.id,
                "tenant_id": job.tenant_id,
                "recovery": True,
                "attempt_id": job.lease_owner,
                "lease_fence": job.attempt_count,
                "receipt": job.receipt,
                "story_history": job.request.get("story_publication_required", False),
                **feed_identity(job),
            }
        }
    if job.state not in ("pending", "running") or (job.state == "running" and (job.lease_until is None or _aware(job.lease_until) > now)):
        return {"job": None}
    grant_ids = job.request.get("grant_ids")
    if (
        not isinstance(grant_ids, list)
        or not 1 <= len(grant_ids) <= 20
        or any(not isinstance(grant_id, str) for grant_id in grant_ids)
        or len(set(grant_ids)) != len(grant_ids)
    ):
        await retire_job(db, job, children, "failed", None)
        await db.commit()
        return {"job": None}
    for grant_id in grant_ids:
        grant = await db.get(ConnectorCollectionGrant, (cell.tenant_id, grant_id), populate_existing=True)
        if (
            grant is None
            or grant.state != "active"
            or _aware(grant.expires_at) <= now
            or grant.project_id != cell.project_id
            or grant.cell_id != cell.id
            or grant.consumer != actor.agent_registry_id
        ):
            await retire_job(db, job, children, "failed", None)
            await db.commit()
            return {"job": None}
    return {"job": {"job_id": job.id, "tenant_id": job.tenant_id}}


@router.post("/v1/products/{product_id}/projects/{project_id}/collection-jobs", status_code=201)
async def create_job(
    product_id: str,
    project_id: str,
    body: CollectionJobInput,
    response: Response,
    idempotency_key: str | None = Header(default=None, alias="Idempotency-Key"),
    expected_revision: int | None = Header(default=None, alias="If-Profile-Revision"),
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    return await _create_job(product_id, project_id, body, response, idempotency_key, expected_revision, db, actor)


async def _create_job(
    product_id, project_id, body, response, idempotency_key, expected_revision, db, actor, *, insights_admission=None, insights_controller_id=None
):
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    await enabled(db, actor.org_id)
    preconditions(idempotency_key, expected_revision)
    member, product, _ = await scoped_product(db, actor, product_id, project_id)
    now = utcnow()
    if (
        len(set(body.grant_ids)) != len(body.grant_ids)
        or body.source_refresh
        and len(body.grant_ids) != 1
        or body.continuation_cursor is not None
        and not body.source_refresh
    ):
        raise HTTPException(422, detail={"code": "invalid_collection_selection"})
    if body.cutoff.tzinfo is None or product.archived_at is not None:
        raise HTTPException(409, detail={"code": "invalid_collection_selection"})
    selected = []
    for grant_id in sorted(body.grant_ids):
        grant = await db.get(ConnectorCollectionGrant, (actor.org_id, grant_id), populate_existing=True)
        if (
            grant is None
            or grant.project_id != project_id
            or grant.granting_actor_id != member.id
            or grant.state != "active"
            or grant.purpose != "collection"
            or _aware(grant.expires_at) <= now
            or len(grant.source_selections) != 1
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        binding = await db.get(ProductSourceBinding, (actor.org_id, grant.binding_id), populate_existing=True)
        if (
            binding is None
            or binding.project_id != project_id
            or binding.generation != grant.binding_generation
            or binding.unlinked_at is not None
            or binding_view(binding, True)["status"] != "healthy"
        ):
            raise HTTPException(409, detail={"code": "stale_source"})
        connection = await collection_connection_access(db, actor, binding, product_id, lock=True)
        if connection is None:
            raise HTTPException(409, detail={"code": "stale_source"})
        native_gitlab = binding.managed_gitlab_product_id is not None
        if binding.kind != COLLECTION_KINDS.get(binding.provider) or not (
            (binding.provider == "github" and binding.installation_id and not binding.credential_id)
            or (binding.provider == "jira" and binding.credential_id and not binding.installation_id)
            or (binding.provider not in ("github", "jira") and binding.credential_id and not binding.installation_id and not native_gitlab)
            or (
                binding.provider == "gitlab"
                and native_gitlab
                and binding.managed_gitlab_product_id == product_id
                and not binding.credential_id
                and not binding.installation_id
            )
        ):
            raise HTTPException(422, detail={"code": "unsupported_collection_source"})
        if binding.provider not in ("github", "jira"):
            if (not native_gitlab and not connector_credential(binding.provider, connection)) or (
                binding.provider == "gitlab" and not native_gitlab_repository_id(binding.native_id)
            ):
                raise HTTPException(422, detail={"code": "unsupported_collection_source"})
        reference = {
            "tenant_id": actor.org_id,
            "project_id": project_id,
            "source_connection_id": binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id,
            "record_type": binding.kind,
            "record_id": binding.native_id,
            "record_revision": (binding.observed or {}).get("source_revision"),
        }
        if grant.source_selections != [reference]:
            raise HTTPException(409, detail={"code": "stale_source"})
        native_scope = {}
        if native_gitlab:
            consent = await db.scalar(
                select(ProductOperation).where(
                    ProductOperation.tenant_id == actor.org_id,
                    ProductOperation.product_id == product_id,
                    ProductOperation.project_id == project_id,
                    ProductOperation.binding_id == binding.id,
                    ProductOperation.operation == "createCollectionGrant",
                    ProductOperation.receipt["grant_id"].as_string() == grant.id,
                )
            )
            if consent is None or consent.request.get("managed_home_revision") != connection.revision:
                raise HTTPException(409, detail={"code": "stale_source"})
            native_scope = {"managed_home_revision": connection.revision}
        selected.append((grant, binding, reference, native_scope))
    first = selected[0][0]
    if any(grant.cell_id != first.cell_id or grant.consumer != first.consumer for grant, _, _, _ in selected):
        raise HTTPException(404, detail={"code": "not_found"})
    if len({binding.id for _, binding, _, _ in selected}) != len(selected):
        raise HTTPException(422, detail={"code": "invalid_collection_selection"})
    if body.story_history and any(binding.provider not in ("github", "gitlab") for _, binding, _, _ in selected):
        raise HTTPException(422, detail={"code": "invalid_collection_selection"})
    cell = await db.get(ConnectorCell, (actor.org_id, first.cell_id), with_for_update=True, populate_existing=True)
    if cell is not None and cell.workload_id != first.consumer:
        raise HTTPException(404, detail={"code": "not_found"})
    if cell is None or cell.state != "active" or cell.project_id != project_id:
        raise HTTPException(409, detail={"code": "stale_connector_grant"})
    if insights_controller_id is not None and insights_controller(cell) != insights_controller_id:
        raise HTTPException(409, detail={"code": "stale_insights_controller"})
    realm = await db.get(ConnectorPolicyRealm, (actor.org_id, project_id, cell.realm_id, cell.realm_revision))
    if realm is None or realm.state != "active" or any(grant.policy_revision != realm.revision for grant, _, _, _ in selected):
        raise HTTPException(409, detail={"code": "stale_connector_grant"})
    key_hash = fingerprint({"key": idempotency_key})
    request_body = body.model_dump(mode="json")
    if not body.source_refresh and body.continuation_cursor is None:
        request_body.pop("source_refresh")
        request_body.pop("continuation_cursor")
    request_hash = fingerprint({"body": {**request_body, "grant_ids": sorted(body.grant_ids)}, "product": product_id, "project": project_id})
    prior = await db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.actor_id == member.id,
            ProductOperation.operation == "collectConnectorSources",
            ProductOperation.key_hash == key_hash,
        )
    )
    if prior is not None:
        prior_grants = prior.request.get("grant_ids")
        compatible_bodies = [request_body, body.model_dump(mode="json")]
        if not body.story_history:
            compatible_bodies.extend(
                {key: value for key, value in candidate.items() if key != "story_history"} for candidate in tuple(compatible_bodies)
            )
        compatible_hashes = {
            fingerprint({"body": {**candidate, "grant_ids": order}, "product": product_id, "project": project_id})
            for candidate in compatible_bodies
            for order in (sorted(body.grant_ids), prior_grants)
            if order == sorted(body.grant_ids)
            or (
                isinstance(prior_grants, list)
                and len(prior_grants) == len(selected) == 2
                and set(prior_grants) == set(body.grant_ids)
                and len({binding.provider for _, binding, _, _ in selected}) == 2
            )
        }
        if prior.request_hash not in compatible_hashes or prior.request.get("expected_revision", expected_revision) != expected_revision:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        prior_children = (
            await db.scalars(
                select(ProductOperation).where(
                    ProductOperation.tenant_id == actor.org_id,
                    ProductOperation.id.in_(prior.request.get("children", [])),
                    ProductOperation.operation == "collectConnectorSource",
                )
            )
        ).all()
        saved_pins = {
            child.request.get("grant_id"): (
                child.binding_id,
                child.binding_generation,
                child.request.get("source_ref"),
                child.request.get("managed_home_revision"),
            )
            for child in prior_children
        }
        current_pins = {
            grant.id: (binding.id, binding.generation, reference, native_scope.get("managed_home_revision"))
            for grant, binding, reference, native_scope in selected
        }
        if len(prior_children) != len(selected) or saved_pins != current_pins:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        response.status_code = 200
        return {"job_id": prior.id, "tenant_id": actor.org_id, "state": prior.state}
    if product.revision != expected_revision or not now - timedelta(days=30) <= body.cutoff <= now:
        raise HTTPException(409, detail={"code": "invalid_collection_selection"})
    active = (
        await db.scalars(
            select(ProductOperation).where(
                ProductOperation.tenant_id == actor.org_id,
                ProductOperation.operation == "collectConnectorSources",
                ProductOperation.state.in_(("pending", "running")),
                ProductOperation.expires_at > now,
            )
        )
    ).all()
    if any(
        operation.request.get("cell_id") == cell.id
        and (
            insights_admission is None
            or insights_admission.get("mode") is None
            or operation.request.get("insights_admission", {}).get("mode") is None
            or (operation.request["insights_admission"].get("binding_id"), operation.request["insights_admission"]["mode"])
            == (insights_admission["binding_id"], insights_admission["mode"])
        )
        for operation in active
    ):
        raise HTTPException(409, detail={"code": "collection_already_active"})
    deadline = min(now + timedelta(minutes=30), *(_aware(row[0].expires_at) for row in selected))
    job = ProductOperation(
        id=new_uuid(),
        tenant_id=actor.org_id,
        product_id=product_id,
        project_id=project_id,
        actor_id=member.id,
        operation="collectConnectorSources",
        key_hash=key_hash,
        request_hash=request_hash,
        state="pending",
        expires_at=deadline,
        request={},
    )
    children = []
    for grant, binding, reference, native_scope in selected:
        child_id = new_uuid()
        delegation = CredentialServiceDelegation(
            id=new_uuid(),
            tenant_id=actor.org_id,
            credential_id=binding.credential_id,
            installation_id=binding.installation_id,
            managed_gitlab_product_id=binding.managed_gitlab_product_id,
            service_id=first.consumer,
            product_id=product_id,
            project_id=project_id,
            created_by=member.id,
            operations=["product:read", "source:read"],
            sources=[reference],
            capabilities=[],
            visibility="restricted",
            operation_id=child_id,
            binding_generation=binding.generation,
            expires_at=deadline,
        )
        child = ProductOperation(
            id=child_id,
            tenant_id=actor.org_id,
            product_id=product_id,
            project_id=project_id,
            actor_id=member.id,
            operation="collectConnectorSource",
            key_hash=fingerprint({"job": job.id, "grant": grant.id}),
            request_hash=request_hash,
            state="pending",
            binding_id=binding.id,
            binding_generation=binding.generation,
            expires_at=deadline,
            request={
                "job_id": job.id,
                "consumer": first.consumer,
                "cell_id": cell.id,
                "grant_id": grant.id,
                "delegation_id": delegation.id,
                "delegation_revision": 1,
                "binding_revision": binding.revision,
                "source_ref": reference,
                **native_scope,
            },
        )
        db.add_all([delegation, child])
        children.append(child_id)
    job.request = {
        **body.model_dump(mode="json"),
        **(
            {"insights_controller": insights_controller_id, "insights_controller_revision": cell.routing_revision}
            if insights_controller_id is not None
            else {}
        ),
        "grant_ids": sorted(body.grant_ids),
        "cell_id": cell.id,
        "consumer": first.consumer,
        "children": children,
        "source_pins_version": 1,
        "expected_revision": expected_revision,
        "pipeline_publication_required": not body.story_history and all(row[1].provider in ("gitlab", "jenkins", "github") for row in selected),
        "story_publication_required": body.story_history,
        "jira_publication_required": insights_admission is not None and insights_admission.get("mode") == "backlog.issue_snapshot.v1",
        **(
            {
                "insights_policy_revision": insights_admission["policy_revision"],
                "insights_sources": [
                    selected_feed(binding.provider, binding.id, binding.generation, insights_admission.get("mode")) for _, binding, _, _ in selected
                ],
                "insights_admission": insights_admission,
            }
            if insights_admission is not None
            else {}
        ),
    }
    db.add(job)
    try:
        await db.commit()
    except IntegrityError:
        await db.rollback()
        raise HTTPException(409, detail={"code": "collection_conflict"}) from None
    response.headers["Cache-Control"] = "no-store"
    return {"job_id": job.id, "tenant_id": actor.org_id, "state": job.state}


@router.get("/v1/products/{product_id}/projects/{project_id}/collection-jobs/{job_id}")
async def observe_job(
    product_id: str,
    project_id: str,
    job_id: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    if actor.account_type != "human":
        raise HTTPException(404, detail={"code": "not_found"})
    await scoped_product(db, actor, product_id, project_id)
    job = await db.get(ProductOperation, (actor.org_id, job_id))
    if (
        job is None
        or job.product_id != product_id
        or job.project_id != project_id
        or job.operation != "collectConnectorSources"
        or not isinstance(job.request, dict)
        or not isinstance(job.request.get("cell_id"), str)
        or not job.request["cell_id"]
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    response.headers["Cache-Control"] = "no-store"
    result = {
        "job_id": job.id,
        "tenant_id": job.tenant_id,
        "product_id": product_id,
        "cell_id": job.request["cell_id"],
        "project_id": project_id,
        "created_at": _aware(job.created_at).isoformat(),
        "state": job.state,
        "receipt": None,
    }
    if job.state == "running" and job.lease_owner and job.attempt_count > 0:
        result.update(attempt_id=job.lease_owner, lease_fence=job.attempt_count)
        if isinstance(job.request.get("attempt_started_at"), str):
            result["attempt_started_at"] = job.request["attempt_started_at"]
    if job.state == "succeeded":
        if job.request.get("source_refresh"):
            receipt = job.receipt if isinstance(job.receipt, dict) else {}
            feed = feed_identity(job)
            result["backfill"] = {
                "complete": receipt.get("continuation_cursor") is None,
                "next_cursor": receipt.get("continuation_cursor"),
                "cutoff": job.request["cutoff"],
                "window_end": collection_window_end(job),
                **({"feed_mode": feed["feed_mode"], "binding_generation": feed["feed_generation"]} if feed else {}),
            }
            result["publication_required"] = bool(
                job.request.get("pipeline_publication_required")
                or job.request.get("story_publication_required")
                or job.request.get("jira_publication_required")
            )
            if isinstance(job.request.get("published_version"), str):
                result["published_version"] = job.request["published_version"]
            elif result["publication_required"]:
                # Completed collection does not extend its publication authority.
                # Consumers need this boundary to request fresh work instead of
                # waiting forever for a job that pickup can no longer recover.
                deadline = _aware(job.expires_at)
                result["publication_recovery"] = {"expires_at": deadline.isoformat(), "expired": deadline <= utcnow()}
        pins_version = job.request.get("source_pins_version")
        if pins_version is not None and (type(pins_version) is not int or pins_version != 1):
            raise HTTPException(404, detail={"code": "not_found"})
        children = job.request.get("children")
        grant_ids = job.request.get("grant_ids")
        if (
            not isinstance(children, list)
            or not 1 <= len(children) <= 20
            or any(not isinstance(child_id, str) or not child_id for child_id in children)
            or len(set(children)) != len(children)
            or not isinstance(grant_ids, list)
            or len(grant_ids) != len(children)
            or any(not isinstance(grant_id, str) or not grant_id for grant_id in grant_ids)
            or len(set(grant_ids)) != len(grant_ids)
        ):
            raise HTTPException(404, detail={"code": "not_found"})
        sources = []
        selected_grants = set()
        for child_id in children:
            child = await db.get(ProductOperation, (actor.org_id, child_id))
            selection = child.request.get("source_ref") if child is not None and isinstance(child.request, dict) else None
            if (
                child is None
                or child.operation != "collectConnectorSource"
                or child.product_id != product_id
                or child.project_id != project_id
                or child.request.get("job_id") != job.id
                or child.request.get("cell_id") != job.request["cell_id"]
                or child.request.get("grant_id") not in grant_ids
                or not isinstance(child.binding_id, str)
                or not child.binding_id
                or type(child.binding_generation) is not int
                or child.binding_generation < 1
                or (pins_version == 1 and (type(child.request.get("binding_revision")) is not int or child.request["binding_revision"] < 1))
                or not isinstance(selection, dict)
                or selection.get("tenant_id") != actor.org_id
                or selection.get("project_id") != project_id
                or not isinstance(selection.get("source_connection_id"), str)
                or not selection["source_connection_id"]
                or not isinstance(selection.get("record_id"), str)
                or not selection["record_id"]
            ):
                raise HTTPException(404, detail={"code": "not_found"})
            binding = await db.get(ProductSourceBinding, (actor.org_id, child.binding_id))
            if (
                binding is None
                or binding.project_id != project_id
                or binding.provider not in COLLECTION_KINDS
                or binding.kind != COLLECTION_KINDS[binding.provider]
                or selection.get("record_type") != binding.kind
                or selection["source_connection_id"] != (binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id)
                or selection["record_id"] != binding.native_id
            ):
                raise HTTPException(404, detail={"code": "not_found"})
            source = {
                "tool": binding.provider,
                "connection_id": selection["source_connection_id"],
                "scope": selection["record_id"],
                "binding_id": child.binding_id,
                "generation": child.binding_generation,
            }
            if pins_version == 1:
                source["revision"] = child.request["binding_revision"]
            sources.append(source)
            selected_grants.add(child.request["grant_id"])
        if selected_grants != set(grant_ids) or len({source["binding_id"] for source in sources}) != len(sources):
            raise HTTPException(404, detail={"code": "not_found"})
        result.update(attempt_id=job.lease_owner, lease_fence=job.attempt_count, receipt=job.receipt)
        if isinstance(job.request.get("attempt_started_at"), str):
            result["attempt_started_at"] = job.request["attempt_started_at"]
        if job.completed_at is not None:
            result["completed_at"] = _aware(job.completed_at).isoformat()
        if pins_version == 1:
            result["selected_sources"] = sorted(sources, key=lambda source: (source["tool"], source["binding_id"]))
    return result


@router.get("/internal/v1/collection-jobs/{tenant}/{job_id}/insights-readback", dependencies=[Depends(verify_internal_or_irsa)])
async def insights_readback(tenant: str, job_id: str, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    service, job = await owned_operation(db, request, tenant, job_id, controller=True)
    if not job.request.get("insights_admission"):
        raise HTTPException(404, detail={"code": "not_found"})
    cell = await db.get(ConnectorCell, (tenant, job.request.get("cell_id")))
    if (
        cell is None
        or cell.project_id != job.project_id
        or insights_controller(cell) != service.agent_registry_id
        or cell.state != "active"
        or job.request.get("insights_controller_revision", cell.routing_revision) != cell.routing_revision
    ):
        raise HTTPException(404, detail={"code": "not_found"})
    await current_insights_policy(db, job)
    product = await db.get(Product, (tenant, job.product_id))
    if product is None or product.archived_at is not None:
        raise HTTPException(404, detail={"code": "not_found"})
    member = await product_member(db, user_id=product.owner_user_id, org_id=tenant)
    if member is None or member.id != product.owner_user_id:
        raise HTTPException(404, detail={"code": "not_found"})
    owner = service.model_copy(update={"account_type": "human", "user_id": member.id, "org_id": tenant, "team_id": member.team_id, "is_admin": False})
    for selection in job.request.get("insights_sources", []):
        binding = await db.get(ProductSourceBinding, (tenant, selection["binding_id"]), populate_existing=True)
        if (
            binding is None
            or binding.project_id != job.project_id
            or binding.unlinked_at is not None
            or binding.generation != selection["binding_generation"]
            or binding_view(binding, True)["status"] != "healthy"
            or await collection_connection_access(db, owner, binding, product.id) is None
        ):
            raise HTTPException(409, detail={"code": "stale_insights_policy"})
    result = await observe_job(product.id, job.project_id, job.id, response, db, owner)
    # A sealed batch may outlive its authority to export. Tell the controller
    # the handoff expired so the next slot recollects under fresh policy checks.
    # Preserve the durable collection receipt and never extend old grants.
    unpublished = result.get("publication_required") and not result.get("published_version")
    if _aware(job.expires_at) <= utcnow() and (job.state in ("pending", "running") or job.state == "succeeded" and unpublished):
        result.update(state="expired", collection_state=job.state, reason="collection_authority_expired")
    return result


async def owned_operation(db, request, tenant, job_id, *, controller=False):
    actor = service_actor(request)
    await _lock_module(db, tenant)
    job = await db.scalar(
        select(ProductOperation)
        .where(ProductOperation.tenant_id == tenant, ProductOperation.id == job_id, ProductOperation.operation == "collectConnectorSources")
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    principal = (job.request.get("insights_controller", job.request.get("consumer")) if controller else job.request.get("consumer")) if job else None
    if job is None or principal != actor.agent_registry_id:
        raise HTTPException(404, detail={"code": "not_found"})
    return actor, job


async def owned_job(db, request, tenant, job_id):
    actor, job = await owned_operation(db, request, tenant, job_id)
    children = []
    for child_id in job.request["children"]:
        child = await db.get(ProductOperation, (tenant, child_id), populate_existing=True)
        if child is None or child.request.get("job_id") != job.id:
            raise HTTPException(409, detail={"code": "stale_collection_work"})
        delegation = await db.get(CredentialServiceDelegation, child.request["delegation_id"], populate_existing=True)
        children.append((child, delegation))
    if job.state in ("pending", "running") and _aware(job.expires_at) <= utcnow():
        await retire_job(db, job, children, "expired", None)
        await db.commit()
        raise HTTPException(409, detail={"code": "collection_retired"})
    return actor, job, children


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/receipt", dependencies=[Depends(verify_internal_or_irsa)])
async def read_receipt(tenant: str, job_id: str, body: ClaimInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    _, job = await owned_operation(db, request, tenant, job_id)
    response.headers["Cache-Control"] = "no-store"
    if job.state in ("pending", "running"):
        return {"job_id": job.id, "tenant_id": tenant, "state": job.state, "receipt": None}
    if job.request.get("claim_key") != fingerprint({"claim": body.claim_key}):
        raise HTTPException(404, detail={"code": "not_found"})
    return {
        "job_id": job.id,
        "tenant_id": tenant,
        "state": job.state,
        "attempt_id": job.lease_owner,
        "lease_fence": job.attempt_count,
        "receipt": job.receipt if job.state == "succeeded" else None,
        "publication_required": job.state == "succeeded"
        and (
            job.request.get("pipeline_publication_required", False)
            or job.request.get("story_publication_required", False)
            or job.request.get("jira_publication_required", False)
        ),
        "story_history": job.request.get("story_publication_required", False),
        **feed_identity(job),
    }


async def retire_job(db, job, children, state, digest):
    now = utcnow()
    job.state, job.receipt, job.updated_at, job.completed_at = state, {"content_digest": digest}, now, now
    for child, delegation in children:
        child.state, child.receipt = state, job.receipt
        if delegation is not None:
            delegation.revoked_at = now
        await db.execute(
            update(ConnectorOperationContext)
            .where(ConnectorOperationContext.tenant_id == job.tenant_id, ConnectorOperationContext.operation_id == child.id)
            .values(revoked_at=now)
        )


async def authorize_children(db, actor, job, children):
    await current_insights_policy(db, job)
    for child, delegation in children:
        if delegation is None:
            raise HTTPException(409, detail={"code": "stale_collection_work"})
        await _authorize(db, actor, source_request(job, child, delegation), get_connector_work_authorizer(db))


def lease_current(job, body):
    if (
        job.state != "running"
        or job.lease_owner != body.attempt_id
        or job.attempt_count != body.lease_fence
        or job.lease_until is None
        or min(_aware(job.expires_at), _aware(job.lease_until)) <= utcnow()
    ):
        raise HTTPException(409, detail={"code": "stale_collection_work"})


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/claim", dependencies=[Depends(verify_internal_or_irsa)])
async def claim_job(tenant: str, job_id: str, body: ClaimInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    actor, job, children = await owned_job(db, request, tenant, job_id)
    await enabled(db, tenant)
    now = utcnow()
    key = fingerprint({"claim": body.claim_key})
    if _aware(job.expires_at) <= now or job.state not in ("pending", "running"):
        raise HTTPException(409, detail={"code": "collection_retired"})
    if job.state == "running" and _aware(job.lease_until) > now:
        if job.request.get("claim_key") != key:
            raise HTTPException(409, detail={"code": "collection_leased"})
        if not isinstance(job.request.get("attempt_started_at"), str):
            raise HTTPException(409, detail={"code": "collection_attempt_start_unavailable"})
    else:
        if job.attempt_count >= 10:
            await retire_job(db, job, children, "failed", None)
            await db.commit()
            raise HTTPException(409, detail={"code": "collection_attempts_exhausted"})
        job.lease_owner, job.lease_until = new_uuid(), min(now + LEASE, _aware(job.expires_at))
        job.attempt_count += 1
        job.state, job.request = (
            "running",
            {
                **job.request,
                "claim_key": key,
                "attempt_started_at": now.isoformat(),
                **({"story_nested_reserved": 0} if job.request.get("story_history") else {}),
            },
        )
        for child, delegation in children:
            if delegation is None:
                raise HTTPException(409, detail={"code": "stale_collection_work"})
            child.state, child.lease_owner, child.lease_until, child.attempt_count = "running", job.lease_owner, job.lease_until, job.attempt_count
            delegation.attempt_id, delegation.lease_fence = job.lease_owner, job.attempt_count
            delegation.revision = job.attempt_count
            child.request = {**child.request, "delegation_revision": delegation.revision, "read_count": 0}
            await db.execute(
                update(ConnectorOperationContext)
                .where(ConnectorOperationContext.tenant_id == tenant, ConnectorOperationContext.operation_id == child.id)
                .values(revoked_at=now)
            )
        await db.flush()
    await authorize_children(db, actor, job, children)
    result = {
        "job_id": job.id,
        "tenant_id": tenant,
        "attempt_id": job.lease_owner,
        "attempt_started_at": job.request["attempt_started_at"],
        "lease_fence": job.attempt_count,
        "expires_at": _aware(job.lease_until).isoformat(),
        "cutoff": job.request["cutoff"],
        "window_end": _aware(job.created_at).isoformat(),
        "page_size": job.request["page_size"],
        "page_limit": job.request["page_limit"],
        "source_refresh": job.request.get("source_refresh", False),
        "continuation_cursor": job.request.get("continuation_cursor"),
        "story_history": job.request.get("story_history", False),
        **feed_identity(job),
        "contexts": [source_request(job, child, delegation).model_dump() for child, delegation in children],
    }
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return result


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/renew", dependencies=[Depends(verify_internal_or_irsa)])
async def renew_job(tenant: str, job_id: str, body: LeaseInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    actor, job, children = await owned_job(db, request, tenant, job_id)
    await enabled(db, tenant)
    lease_current(job, body)
    await authorize_children(db, actor, job, children)
    job.lease_until = min(utcnow() + LEASE, _aware(job.expires_at))
    for child, _ in children:
        child.lease_until = job.lease_until
        await db.execute(
            update(ConnectorOperationContext)
            .where(
                ConnectorOperationContext.tenant_id == tenant,
                ConnectorOperationContext.operation_id == child.id,
                ConnectorOperationContext.attempt_id == job.lease_owner,
                ConnectorOperationContext.revoked_at.is_(None),
            )
            .values(expires_at=job.lease_until)
        )
    await db.commit()
    response.headers["Cache-Control"] = "no-store"
    return {"expires_at": _aware(job.lease_until).isoformat()}


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/finish", dependencies=[Depends(verify_internal_or_irsa)])
async def finish_job(tenant: str, job_id: str, body: FinishInput, request: Request, db: AsyncSession = Depends(get_db)):
    actor, job, children = await owned_job(db, request, tenant, job_id)
    if (
        (body.batch_id is None) != (body.items is None)
        or (body.batch_id is not None and body.state != "succeeded")
        or (body.batch_attempt_id is not None and body.batch_id is None)
        or (job.request.get("source_refresh") and body.state == "succeeded" and body.batch_id is None)
        or (body.continuation_cursor is not None and (body.state != "succeeded" or not job.request.get("source_refresh")))
    ):
        raise HTTPException(422, detail={"code": "invalid_collection_receipt"})
    receipt = {"content_digest": body.content_digest}
    if body.batch_id is not None:
        receipt.update(batch_id=body.batch_id, items=body.items)
    if body.batch_attempt_id is not None:
        digest = hashlib.sha256((job.id + "\x00" + body.batch_attempt_id).encode()).hexdigest()[:32]
        identity = f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:]}"
        if body.batch_attempt_id == body.attempt_id or body.batch_id != identity:
            raise HTTPException(422, detail={"code": "invalid_collection_receipt"})
        receipt["batch_attempt_id"] = body.batch_attempt_id
    if body.continuation_cursor is not None:
        receipt["continuation_cursor"] = body.continuation_cursor
    if job.lease_owner != body.attempt_id or job.attempt_count != body.lease_fence:
        raise HTTPException(409, detail={"code": "stale_collection_work"})
    if job.state == body.state and job.receipt == receipt:
        return {"state": job.state}
    if job.state != "running":
        raise HTTPException(409, detail={"code": "collection_retired"})
    if body.state == "succeeded":
        await enabled(db, tenant)
        lease_current(job, body)
        if body.content_digest is None:
            raise HTTPException(422, detail={"code": "sealed_digest_required"})
        await authorize_children(db, actor, job, children)
    await retire_job(db, job, children, body.state, body.content_digest)
    if body.continuation_cursor is not None and not incremental_batch_publication(job):
        job.request = {**job.request, "pipeline_publication_required": False, "story_publication_required": False, "jira_publication_required": False}
    job.receipt = receipt
    for child, _ in children:
        child.receipt = receipt
    await db.commit()
    return {"state": job.state}


def incremental_batch_publication(job):
    """Versioned run/deployment observations can publish before scan completion."""
    return job.request.get("source_refresh") is True and job.request.get("insights_admission", {}).get("mode") in (
        "pipeline.runs.v1", "repository.deployments.v1"
    )


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/export", dependencies=[Depends(verify_internal_or_irsa)])
async def export_continuation(tenant: str, job_id: str, body: LeaseInput, request: Request, response: Response, db: AsyncSession = Depends(get_db)):
    actor, job, children = await owned_job(db, request, tenant, job_id)
    await current_insights_policy(db, job)
    await enabled(db, tenant)
    now = utcnow()
    receipt = job.receipt if isinstance(job.receipt, dict) else {}
    if (
        job.state != "succeeded"
        or (receipt.get("continuation_cursor") is not None and not incremental_batch_publication(job))
        or job.lease_owner != body.attempt_id
        or job.attempt_count != body.lease_fence
        or _aware(job.expires_at) <= now
        or len(children) != len(job.request.get("grant_ids", []))
        or not isinstance(receipt.get("batch_id"), str)
        or not isinstance(receipt.get("content_digest"), str)
        or type(receipt.get("items")) is not int
        or not 0 <= receipt["items"] <= 100000
    ):
        raise HTTPException(409, detail={"code": "stale_export_work"})
    window_end = collection_window_end(job)
    export_children = job.request.get("export_children")
    if export_children is None:
        selected = []
        for child, _ in children:
            original = await db.get(ConnectorCollectionGrant, (tenant, child.request.get("grant_id")), populate_existing=True)
            if (
                original is None
                or original.purpose != "collection"
                or original.state != "active"
                or _aware(original.expires_at) <= now
                or original.binding_id != child.binding_id
            ):
                raise HTTPException(409, detail={"code": "stale_export_work"})
            candidates = (
                await db.scalars(
                    select(ConnectorCollectionGrant).where(
                        ConnectorCollectionGrant.tenant_id == tenant,
                        ConnectorCollectionGrant.project_id == job.project_id,
                        ConnectorCollectionGrant.binding_id == child.binding_id,
                        ConnectorCollectionGrant.purpose == "export",
                        ConnectorCollectionGrant.state == "active",
                    )
                )
            ).all()
            matches = [
                grant
                for grant in candidates
                if grant.granting_actor_id == job.actor_id
                and grant.cell_id == job.request["cell_id"]
                and grant.consumer == actor.agent_registry_id
                and grant.binding_generation == child.binding_generation
                and grant.policy_revision == original.policy_revision
                and grant.source_selections == [child.request["source_ref"]]
                and _aware(grant.expires_at) > now
            ]
            if not matches:
                raise HTTPException(409, detail={"code": "export_grant_required"})
            # Renewing the same owner's exact authority must not block export.
            # Pin one current grant; later retries continue to recheck that ID.
            selected.append((child, max(matches, key=lambda grant: (_aware(grant.expires_at), grant.id))))
        export_children = []
        for child, grant in selected:
            deadline = min(_aware(job.expires_at), _aware(grant.expires_at), now + timedelta(minutes=10))
            binding = await db.get(ProductSourceBinding, (tenant, child.binding_id), populate_existing=True)
            if binding is None or binding.generation != child.binding_generation:
                raise HTTPException(409, detail={"code": "stale_export_work"})
            operation_id, delegation_id = new_uuid(), new_uuid()
            delegation = CredentialServiceDelegation(
                id=delegation_id,
                tenant_id=tenant,
                credential_id=binding.credential_id,
                installation_id=binding.installation_id,
                managed_gitlab_product_id=binding.managed_gitlab_product_id,
                service_id=actor.agent_registry_id,
                product_id=job.product_id,
                project_id=job.project_id,
                created_by=job.actor_id,
                operations=["product:read", "source:read"],
                sources=[child.request["source_ref"]],
                capabilities=[],
                visibility="restricted",
                operation_id=operation_id,
                binding_generation=binding.generation,
                revision=job.attempt_count,
                attempt_id=job.lease_owner,
                lease_fence=job.attempt_count,
                expires_at=deadline,
            )
            export_child = ProductOperation(
                id=operation_id,
                tenant_id=tenant,
                product_id=job.product_id,
                project_id=job.project_id,
                actor_id=job.actor_id,
                operation="exportConnectorSource",
                key_hash=fingerprint({"export_job": job.id, "grant": grant.id}),
                request_hash=job.request_hash,
                state="running",
                binding_id=binding.id,
                binding_generation=binding.generation,
                lease_owner=job.lease_owner,
                lease_until=deadline,
                attempt_count=job.attempt_count,
                expires_at=deadline,
                request={
                    "job_id": job.id,
                    "consumer": actor.agent_registry_id,
                    "cell_id": job.request["cell_id"],
                    "grant_id": grant.id,
                    "collection_grant_id": child.request["grant_id"],
                    "delegation_id": delegation_id,
                    "delegation_revision": job.attempt_count,
                    "source_ref": child.request["source_ref"],
                },
            )
            db.add_all([delegation, export_child])
            export_children.append(operation_id)
        job.request = {**job.request, "export_children": export_children}
        await db.commit()
    if not isinstance(export_children, list) or len(export_children) != len(children) or len(set(export_children)) != len(children):
        raise HTTPException(409, detail={"code": "stale_export_work"})
    contexts = []
    for child_id in export_children:
        child = await db.get(ProductOperation, (tenant, child_id), populate_existing=True)
        delegation = await db.get(CredentialServiceDelegation, child.request.get("delegation_id"), populate_existing=True) if child else None
        if child is None or delegation is None:
            raise HTTPException(409, detail={"code": "stale_export_work"})
        if min(_aware(child.expires_at), _aware(child.lease_until), _aware(delegation.expires_at)) <= now:
            if delegation.revoked_at is not None or child.state != "running":
                raise HTTPException(409, detail={"code": "stale_export_work"})
            grant = await db.get(ConnectorCollectionGrant, (tenant, child.request.get("grant_id")), populate_existing=True)
            if grant is None or grant.state != "active" or _aware(grant.expires_at) <= now:
                raise HTTPException(409, detail={"code": "stale_export_work"})
            deadline = min(_aware(job.expires_at), _aware(grant.expires_at), now + timedelta(minutes=10))
            child.expires_at = child.lease_until = delegation.expires_at = deadline
            delegation.revision += 1
            await db.execute(
                update(ConnectorOperationContext)
                .where(
                    ConnectorOperationContext.tenant_id == tenant,
                    ConnectorOperationContext.operation_id == child.id,
                    ConnectorOperationContext.revoked_at.is_(None),
                )
                .values(revoked_at=now)
            )
            child.lease_owner = delegation.attempt_id = new_uuid()
            child.request = {**child.request, "delegation_revision": delegation.revision}
            await db.flush()
        await _authorize(db, actor, source_request(job, child, delegation), get_connector_work_authorizer(db))
        contexts.append(source_request(job, child, delegation).model_dump())
    response.headers["Cache-Control"] = "no-store"
    token = secrets.token_urlsafe(32)
    job.request = {**job.request, "publication_token_hash": hashlib.sha256(token.encode()).hexdigest()}
    await db.commit()
    return {
        "receipt": receipt,
        "cell_id": job.request["cell_id"],
        "window": [job.request["cutoff"], window_end],
        "contexts": contexts,
        **feed_identity(job),
        "publication_token": token,
        "publication_url": os.environ.get(
            "INSIGHTS_STORY_PUBLISH_URL"
            if job.request.get("story_publication_required")
            else "INSIGHTS_DEPLOYMENT_PUBLISH_URL"
            if job.request.get("insights_admission", {}).get("mode") == "repository.deployments.v1"
            else "INSIGHTS_JIRA_PUBLISH_URL"
            if job.request.get("jira_publication_required")
            else "INSIGHTS_PIPELINE_PUBLISH_URL",
            "",
        ),
    }


class PublishedInput(LeaseInput):
    dataset_version: str = Field(pattern=r"^[0-9a-f]{64}$")


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/published", dependencies=[Depends(verify_internal_or_irsa)])
async def published_job(tenant: str, job_id: str, body: PublishedInput, request: Request, db: AsyncSession = Depends(get_db)):
    _, job = await owned_operation(db, request, tenant, job_id)
    if (
        job.state != "succeeded"
        or job.lease_owner != body.attempt_id
        or job.attempt_count != body.lease_fence
        or not (
            job.request.get("pipeline_publication_required")
            or job.request.get("story_publication_required")
            or job.request.get("jira_publication_required")
        )
        or not job.request.get("publication_token_hash")
    ):
        raise HTTPException(409, detail={"code": "stale_export_work"})
    if job.request.get("published_version") not in (None, body.dataset_version):
        raise HTTPException(409, detail={"code": "publication_conflict"})
    job.request = {**job.request, "published_version": body.dataset_version}
    await db.commit()
    return {"dataset_version": body.dataset_version}


async def verify_publication_authority(tenant: str, job_id: str, db: AsyncSession, authorization: str | None):
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, detail={"code": "publication_unauthorized"})
    token = authorization[7:]
    if len(token) != 43:
        raise HTTPException(401, detail={"code": "publication_unauthorized"})
    await enabled(db, tenant)
    job = await db.get(ProductOperation, (tenant, job_id), populate_existing=True)
    expected = job.request.get("publication_token_hash") if job else None
    if (
        job is None
        or job.operation != "collectConnectorSources"
        or job.state != "succeeded"
        or not isinstance(expected, str)
        or not hmac.compare_digest(expected, hashlib.sha256(token.encode()).hexdigest())
        or _aware(job.expires_at) <= utcnow()
    ):
        raise HTTPException(401, detail={"code": "publication_unauthorized"})
    grant_ids = job.request.get("grant_ids")
    collection_children = job.request.get("children")
    export_children = job.request.get("export_children")
    if (
        not isinstance(grant_ids, list)
        or not 1 <= len(grant_ids) <= 20
        or any(not isinstance(grant_id, str) for grant_id in grant_ids)
        or len(set(grant_ids)) != len(grant_ids)
        or not isinstance(collection_children, list)
        or not isinstance(export_children, list)
        or len(collection_children) != len(grant_ids)
        or len(export_children) != len(grant_ids)
    ):
        raise HTTPException(403, detail={"code": "publication_revoked"})
    admitted = {}
    for child_id in collection_children:
        child = await db.get(ProductOperation, (tenant, child_id), populate_existing=True)
        if (
            child is None
            or child.operation != "collectConnectorSource"
            or child.state != "succeeded"
            or child.receipt != job.receipt
            or child.request.get("job_id") != job.id
            or child.request.get("grant_id") not in grant_ids
            or child.request["grant_id"] in admitted
        ):
            raise HTTPException(403, detail={"code": "publication_revoked"})
        admitted[child.request["grant_id"]] = child
    keys = []
    source_bindings = {}
    actor = TokenContext(
        user_id=job.request["consumer"],
        org_id=tenant,
        team_id="",
        department_id="",
        account_type="service",
        auth_source="iam",
        scope="internal",
        agent_registry_id=job.request["consumer"],
        expires_at=_aware(job.expires_at),
    )
    for child_id in export_children:
        child = await db.get(ProductOperation, (tenant, child_id), populate_existing=True)
        original_child = admitted.get(child.request.get("collection_grant_id")) if child is not None else None
        if (
            child is None
            or original_child is None
            or child.operation != "exportConnectorSource"
            or child.state != "running"
            or child.binding_id != original_child.binding_id
            or child.request.get("source_ref") != original_child.request.get("source_ref")
            or child.lease_until is None
            or min(_aware(child.expires_at), _aware(child.lease_until)) <= utcnow()
        ):
            raise HTTPException(403, detail={"code": "publication_revoked"})
        delegation = await db.get(CredentialServiceDelegation, child.request.get("delegation_id"), populate_existing=True)
        if delegation is None:
            raise HTTPException(403, detail={"code": "publication_revoked"})
        try:
            await _authorize(db, actor, source_request(job, child, delegation), get_connector_work_authorizer(db))
        except HTTPException as error:
            raise HTTPException(403, detail={"code": "publication_revoked"}) from error
        grant = await db.get(ConnectorCollectionGrant, (tenant, child.request.get("grant_id")), populate_existing=True)
        original = await db.get(ConnectorCollectionGrant, (tenant, child.request.get("collection_grant_id")), populate_existing=True)
        binding = await db.get(ProductSourceBinding, (tenant, child.binding_id), populate_existing=True)
        cell = await db.get(ConnectorCell, (tenant, job.request["cell_id"]), populate_existing=True)
        realm = (
            await db.get(ConnectorPolicyRealm, (tenant, job.project_id, cell.realm_id, cell.realm_revision), populate_existing=True) if cell else None
        )
        if (
            grant is None
            or original is None
            or binding is None
            or grant.purpose != "export"
            or original.purpose != "collection"
            or grant.state != "active"
            or original.state != "active"
            or min(_aware(grant.expires_at), _aware(original.expires_at)) <= utcnow()
            or binding.generation != child.binding_generation
            or binding.unlinked_at is not None
            or binding.project_id != job.project_id
            or binding_view(binding, True)["status"] != "healthy"
            or cell is None
            or cell.state != "active"
            or cell.project_id != job.project_id
            or cell.workload_id != job.request["consumer"]
            or realm is None
            or realm.state != "active"
            or grant.policy_revision != realm.revision
            or grant.binding_id != child.binding_id
            or original.binding_id != child.binding_id
            or grant.granting_actor_id != job.actor_id
            or grant.consumer != job.request["consumer"]
            or grant.cell_id != job.request["cell_id"]
            or grant.source_selections != [child.request["source_ref"]]
            or child.request["source_ref"].get("record_revision") != (binding.observed or {}).get("source_revision")
            or child.request.get("job_id") != job.id
        ):
            raise HTTPException(403, detail={"code": "publication_revoked"})
        reference = child.request["source_ref"]
        tool = "jira" if binding.provider == "atlassian-mcp" else binding.provider
        source_key = {
            "CellID": job.request["cell_id"],
            "TenantID": tenant,
            "ProjectID": job.project_id,
            "Tool": tool,
            "ConnectionID": reference["source_connection_id"],
            "Scope": reference["record_id"],
        }
        feed_mode = job.request.get("insights_admission", {}).get("mode")
        if feed_mode is not None:
            source_key["FeedMode"] = feed_mode
            source_key["BindingGeneration"] = original.binding_generation
        keys.append(json.dumps(source_key, separators=(",", ":")))
        source_bindings[keys[-1]] = {
            "id": original.binding_id,
            "generation": original.binding_generation,
            "revision": original_child.request.get("binding_revision", binding.revision),
        }
    if len(keys) != len(grant_ids) or len(set(keys)) != len(keys):
        raise HTTPException(403, detail={"code": "publication_revoked"})
    return {
        "receipt": job.receipt,
        "story_history": job.request.get("story_publication_required", False),
        "feed_mode": job.request.get("insights_admission", {}).get("mode"),
        "jira_snapshot": job.request.get("jira_publication_required", False),
        "product_id": job.product_id,
        "consumer": job.request["consumer"],
        "tenant_id": tenant,
        "project_id": job.project_id,
        "cell_id": job.request["cell_id"],
        "source_keys": keys,
        "source_bindings": source_bindings,
        "window": {"start": job.request["cutoff"], "end": collection_window_end(job)},
        "deployment_coverage": {
            "complete": (
                job.request.get("source_refresh") is True
                and job.request.get("continuation_cursor") is None
                and job.receipt.get("continuation_cursor") is None
            ),
            "policy_revision": str(realm.revision),
        }
        if feed_mode == "repository.deployments.v1"
        else None,
    }


@router.post("/internal/v1/collection-jobs/{tenant}/{job_id}/publication-authority")
async def publication_authority(tenant: str, job_id: str, db: AsyncSession = Depends(get_db), authorization: str | None = Header(default=None)):
    return await verify_publication_authority(tenant, job_id, db, authorization)
