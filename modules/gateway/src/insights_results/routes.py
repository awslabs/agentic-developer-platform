"""Authenticated gateway route for the Insights-owned business-context view."""

import base64
import hashlib
import json
import os
import re
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import get_args
from urllib.parse import urlsplit

import boto3
import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from sqlalchemy import String, and_, or_, select, text
from sqlalchemy.ext.asyncio import AsyncSession
from starlette.concurrency import run_in_threadpool

from contracts.insights import results
from src.auth.dependencies import get_current_user
from src.products.connector_policy import PolicyDependency, PolicyScopeError, derive_current_envelope, derive_policy_envelope
from src.products.models import (
    ConnectorCell,
    ConnectorCollectionGrant,
    ConnectorEvidenceDependency,
    ConnectorPolicyRealm,
    Product,
    ProductChange,
    ProductInsightsPolicy,
    ProductOperation,
    ProductProjectBinding,
    ProductSourceBinding,
    Project,
)
from src.products.routes import change_in_project, scoped_product
from src.products.source_routes import KINDS, binding_view, collection_connection_access, connection_access
from src.shared.config import get_settings
from src.shared.database import get_db
from src.shared.identity.product_scope import product_member, product_visibility_scope
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Organization, TeamMembership, User
from src.shared.models.vault import (
    ChannelTenantMap,
    CredentialServiceDelegation,
    InstallationOwnershipConflict,
    InstallationRevocation,
    UserCredential,
    UserIdentity,
)
from src.shared.schemas.auth import TokenContext

router = APIRouter(tags=["insights"])
SNAPSHOT_LIMIT = 2 * 1024 * 1024
POLICY_LIMIT = 256 * 1024
IDENTIFIER = re.compile(r"[A-Za-z0-9_-]{1,255}\Z")
AUTHORITY_MODELS = (
    ChannelTenantMap,
    CredentialServiceDelegation,
    ConnectorCell,
    ConnectorEvidenceDependency,
    ConnectorPolicyRealm,
    InstallationOwnershipConflict,
    InstallationRevocation,
    Organization,
    Product,
    ProductChange,
    ProductInsightsPolicy,
    ProductProjectBinding,
    ProductSourceBinding,
    Project,
    TeamMembership,
    TenantMembership,
    User,
    UserCredential,
    UserIdentity,
)
PREPARATION_AUTHORITY_MODELS = AUTHORITY_MODELS + (ConnectorCollectionGrant, ProductOperation)


@asynccontextmanager
async def release_authority(db: AsyncSession, models=AUTHORITY_MODELS):
    """Guard the final decision, including inserted revocations and dependency versions.

    Storage I/O precedes this short read-only critical section. Shared table locks
    permit concurrent readers but fail closed on writers without waiting. Row locks
    alone cannot protect absent revocations or newly inserted policy revisions.
    """
    await db.rollback()
    try:
        dialect = db.get_bind().dialect.name
        if dialect == "postgresql":
            await db.connection(execution_options={"isolation_level": "READ COMMITTED"})
            tables = ", ".join(sorted(model.__table__.name for model in models))
            await db.execute(text(f"LOCK TABLE {tables} IN SHARE MODE NOWAIT"))
        elif dialect == "sqlite":
            await db.execute(text("BEGIN IMMEDIATE"))
        else:
            raise results.ReadError(409, "projection_incomplete")
        yield
    finally:
        await db.rollback()


def _read_document(tenant_id: str, project_id: str, suffix: str, limit: int, *, expected_sha256: str | None = None) -> dict | None:
    bucket = os.environ.get("BG_INSIGHTS_RESULTS_BUCKET", "")
    if not bucket or not IDENTIFIER.fullmatch(tenant_id) or not IDENTIFIER.fullmatch(project_id):
        return None
    key = f"results/v1/{tenant_id}/{project_id}/{suffix}"
    try:
        response = boto3.client("s3").get_object(Bucket=bucket, Key=key)
        body = response["Body"].read(limit + 1)
        if len(body) > limit or (expected_sha256 is not None and hashlib.sha256(body).hexdigest() != expected_sha256):
            raise results.ReadError(409, "projection_incomplete")
        document = json.loads(body)
        if not isinstance(document, dict):
            raise ValueError("invalid published document")
        return document
    except ClientError as error:
        if error.response.get("Error", {}).get("Code") in ("NoSuchKey", "404"):
            return None
        raise results.ReadError(409, "projection_incomplete") from None
    except (BotoCoreError, OSError, ValueError, UnicodeError, KeyError, TypeError, RecursionError):
        raise results.ReadError(409, "projection_incomplete") from None


def _versioned(tenant_id: str, project_id: str, pointer: dict, kind: str, limit: int) -> dict:
    if set(pointer) != {"schema_version", "dataset_version", "snapshot_sha256", "policy_sha256", "quality_sha256"}:
        raise results.ReadError(409, "projection_incomplete")
    version = pointer["dataset_version"]
    digest = pointer[{"snapshots": "snapshot_sha256", "policies": "policy_sha256"}[kind]]
    if (
        not isinstance(version, str)
        or not IDENTIFIER.fullmatch(version)
        or not all(isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) for field, value in pointer.items() if field.endswith("_sha256"))
    ):
        raise results.ReadError(409, "projection_incomplete")
    document = _read_document(tenant_id, project_id, f"datasets/{version}/{kind}/{digest}.json", limit, expected_sha256=digest)
    if document is None:
        raise results.ReadError(409, "projection_incomplete")
    return document


def read_snapshot(tenant_id: str, project_id: str) -> dict | None:
    if not IDENTIFIER.fullmatch(tenant_id) or not IDENTIFIER.fullmatch(project_id):
        raise results.ReadError(409, "projection_incomplete")
    published = _read_document(tenant_id, project_id, "published.json", SNAPSHOT_LIMIT)
    if published and published.get("schema_version") == "results-publication/1.0":
        return _versioned(tenant_id, project_id, published, "snapshots", SNAPSHOT_LIMIT)
    return published


def read_policy(tenant_id: str, project_id: str) -> dict | None:
    if not IDENTIFIER.fullmatch(tenant_id) or not IDENTIFIER.fullmatch(project_id):
        return None
    published = _read_document(tenant_id, project_id, "published.json", SNAPSHOT_LIMIT)
    if published and published.get("schema_version") == "results-publication/1.0":
        return _versioned(tenant_id, project_id, published, "policies", POLICY_LIMIT)
    return _read_document(tenant_id, project_id, "policy.json", POLICY_LIMIT)


async def current_project_access(db: AsyncSession, actor: TokenContext, project_id: str) -> bool:
    if not IDENTIFIER.fullmatch(project_id):
        return False
    member = await product_member(
        db,
        user_id=actor.user_id,
        org_id=actor.org_id,
        username=actor.cognito_username,
        account_type=actor.account_type,
        is_platform_admin=actor.is_admin,
    )
    if member is None:
        return False
    rows = await db.scalars(
        select(Project.id)
        .outerjoin(
            ProductProjectBinding,
            and_(
                Project.tenant_id == ProductProjectBinding.tenant_id,
                Project.id == ProductProjectBinding.project_id,
                ProductProjectBinding.valid_to.is_(None),
            ),
        )
        .outerjoin(Product, and_(Product.tenant_id == ProductProjectBinding.tenant_id, Product.id == ProductProjectBinding.product_id))
        .where(
            Project.tenant_id == actor.org_id,
            Project.id == project_id,
            Project.archived_at.is_(None),
            or_(
                and_(ProductProjectBinding.id.is_(None), Project.owner_user_id == member.id),
                and_(Product.archived_at.is_(None), product_visibility_scope(member, actor.org_id, is_platform_admin=actor.is_admin)),
            ),
        )
        .limit(2)
    )
    return project_id in rows.all()


async def current_profile_access(db: AsyncSession, actor: TokenContext, project_id: str, identities: list[dict]) -> bool:
    member = await product_member(
        db,
        user_id=actor.user_id,
        org_id=actor.org_id,
        username=actor.cognito_username,
        account_type=actor.account_type,
        is_platform_admin=actor.is_admin,
    )
    if member is None:
        return False
    pairs = (
        await db.execute(
            select(Product.id, ProductProjectBinding.id)
            .join(
                ProductProjectBinding,
                and_(
                    ProductProjectBinding.tenant_id == Product.tenant_id,
                    ProductProjectBinding.product_id == Product.id,
                ),
            )
            .join(Project, and_(Project.tenant_id == ProductProjectBinding.tenant_id, Project.id == ProductProjectBinding.project_id))
            .where(
                product_visibility_scope(member, actor.org_id, is_platform_admin=actor.is_admin),
                Project.id == project_id,
                Project.archived_at.is_(None),
                Product.archived_at.is_(None),
                ProductProjectBinding.valid_to.is_(None),
            )
            .limit(2)
        )
    ).all()
    if len(pairs) != 1:
        return False
    product_id, binding_id = pairs[0]
    for identity in identities:
        kind, identifier = identity["record_type"], identity["record_id"]
        if kind in ("product", "project"):
            if identifier != {"product": product_id, "project": project_id}[kind]:
                return False
        elif kind == "relationship":
            if identifier != binding_id and not await db.scalar(
                select(ProductProjectBinding.id).where(
                    ProductProjectBinding.tenant_id == actor.org_id,
                    ProductProjectBinding.product_id == product_id,
                    ProductProjectBinding.project_id == project_id,
                    ProductProjectBinding.id == identifier,
                )
            ):
                return False
        elif kind == "change":
            if not await db.scalar(
                select(ProductChange.id).where(
                    ProductChange.tenant_id == actor.org_id,
                    ProductChange.product_id == product_id,
                    ProductChange.id == identifier,
                    change_in_project(project_id),
                )
            ):
                return False
        else:
            return False
    return True


async def current_policy_access(db: AsyncSession, actor: TokenContext, project_id: str, policy: dict) -> bool:
    try:
        dependency_keys = results.policy_dependencies(policy, actor.org_id, project_id)
    except results.ReadError:
        return False
    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.tenant_id == actor.org_id,
                ConnectorCell.project_id == project_id,
                ConnectorCell.state == "active",
                ConnectorCell.audience == "shared",
                ConnectorCell.routing_revision == policy["policy_epoch"],
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(cells) != 1:
        return False
    cell = cells[0]
    realm = await db.get(ConnectorPolicyRealm, (actor.org_id, project_id, cell.realm_id, cell.realm_revision), populate_existing=True)
    if realm is None or realm.state != "active":
        return False
    if not isinstance(realm.descriptor, dict) or realm.descriptor.get("audience_expression") != "current:project-readers":
        return False
    rows = (
        await db.scalars(
            select(ConnectorEvidenceDependency)
            .where(
                ConnectorEvidenceDependency.tenant_id == actor.org_id,
                ConnectorEvidenceDependency.project_id == project_id,
                ConnectorEvidenceDependency.cell_id == cell.id,
            )
            .order_by(ConnectorEvidenceDependency.identity_hash, ConnectorEvidenceDependency.revision.desc())
            .limit(101)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(rows) > 100:
        return False
    latest = {}
    for row in rows:
        if row.identity_hash not in latest:
            latest[row.identity_hash] = row
    for envelope in policy["envelopes"]:
        if (envelope["realm_id"], envelope["realm_revision"], envelope["descriptor_digest"]) != (realm.id, realm.revision, realm.descriptor_digest):
            return False
        try:
            current = derive_current_envelope(realm, envelope["identity"], latest, "shared")
        except (PolicyScopeError, KeyError, ValueError):
            return False
        if current != envelope:
            return False
    identities = [dict(zip(results.projection.REFERENCE_FIELDS, key)) for key in dependency_keys]
    return await current_dependency_access(db, actor, project_id, identities)


async def current_dependency_access(
    db: AsyncSession, actor: TokenContext, project_id: str, identities: list[dict], *, include_managed=False, selection_identities=None
) -> bool:
    profile_identities = [identity for identity in identities if identity["source_connection_id"] == "adp.profile"]
    if profile_identities and not await current_profile_access(db, actor, project_id, profile_identities):
        return False
    sources = {identity["source_connection_id"] for identity in identities} - {"adp.profile"}
    if not sources and profile_identities:
        return True
    if not sources or len(sources) > 100:
        return False
    bindings = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.unlinked_at.is_(None),
                or_(
                    ProductSourceBinding.installation_id.in_(sources),
                    ProductSourceBinding.credential_id.in_(sources),
                    ProductSourceBinding.managed_gitlab_product_id.in_(sources) if include_managed else False,
                ),
            )
            .limit(101)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(bindings) > 100:
        return False
    for source in sources:
        matching = [
            binding
            for binding in bindings
            if (binding.installation_id or binding.credential_id or (binding.managed_gitlab_product_id if include_managed else None)) == source
        ]
        if not matching:
            return False
        selections = {
            (identity["record_type"], identity["record_id"])
            for identity in identities
            if selection_identities is None or identity in selection_identities
            if identity["source_connection_id"] == source and identity["record_type"] in get_args(KINDS)
        }
        if selections:
            matching = [binding for binding in matching if (binding.kind, binding.native_id) in selections]
            if selections != {(binding.kind, binding.native_id) for binding in matching}:
                return False
        for binding in matching:
            if binding_view(binding, True)["status"] != "healthy" or await connection_access(db, actor, binding) is None:
                return False
    return True


async def pipeline_policy_access(
    db: AsyncSession, actor: TokenContext, project_id: str, cell: ConnectorCell, bindings, references, *, product_id: str
) -> bool:
    realm = await db.get(ConnectorPolicyRealm, (actor.org_id, project_id, cell.realm_id, cell.realm_revision), populate_existing=True)
    expression = {"shared": "current:project-readers", "private": f"product:{product_id}:project:{project_id}"}.get(cell.audience)
    if expression is None or realm is None or not isinstance(realm.descriptor, dict) or realm.descriptor.get("audience_expression") != expression:
        return False
    from src.internal.connector_context_routes import _latest_dependencies

    try:
        # Provider attempt metadata is display provenance; policy identities
        # retain the complete canonical record ID and immutable revision.
        references = [{field: reference[field] for field in results.projection.REFERENCE_FIELDS} for reference in references]
    except (KeyError, TypeError):
        return False
    connections = {binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id for binding in bindings}
    roots = [
        {
            "tenant_id": actor.org_id,
            "project_id": project_id,
            "source_connection_id": binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id,
            "record_type": binding.kind,
            "record_id": binding.native_id,
            "record_revision": (binding.observed or {}).get("source_revision") or str(binding.revision),
        }
        for binding in bindings
    ]
    try:
        latest = await _latest_dependencies(db, actor.org_id, project_id, cell.id, [*roots, *references])
    except HTTPException:
        return False
    identities = {}
    try:
        for binding in bindings:
            identity = {
                "tenant_id": actor.org_id,
                "project_id": project_id,
                "source_connection_id": binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id,
                "record_type": binding.kind,
                "record_id": binding.native_id,
                "record_revision": str(binding.revision),
            }
            derive_policy_envelope(realm, identity, [PolicyDependency(identity, ())], asserted_audience=cell.audience)
        # Legacy selections may have no registered binding root. Returned
        # evidence must always have a complete, current dependency graph.
        from src.products.connector_policy import descriptor_digest

        registered_roots = [root for root in roots if descriptor_digest(root) in latest]
        for root in [*registered_roots, *references]:
            if root["source_connection_id"] not in connections:
                return False
            # Enforce the dependency limit for each record's reachable graph,
            # rather than counting unrelated records on the same result page.
            reachable = {}
            pending = [root]
            while pending:
                key = descriptor_digest(pending.pop())
                if key in reachable or key not in latest:
                    continue
                row = reachable[key] = latest[key]
                if not isinstance(row.depends_on, list):
                    return False
                pending.extend(row.depends_on)
            envelope = derive_current_envelope(realm, root, reachable, cell.audience)
            for identity in envelope["dependency_identities"]:
                identities[tuple(identity[field] for field in results.projection.REFERENCE_FIELDS)] = identity
    except (PolicyScopeError, KeyError, TypeError, ValueError):
        return False
    # Native GitLab pipeline records are derived evidence, although "pipeline"
    # is also a selectable source kind. Check source bindings at graph leaves;
    # every contributing connection still requires current access.
    selections = [identity for identity in identities.values() if not latest[descriptor_digest(identity)].depends_on]
    return not identities or await current_dependency_access(
        db, actor, project_id, list(identities.values()), include_managed=True, selection_identities=selections
    )


class PipelineSelectionRequiredError(Exception):
    pass


async def pipeline_sources(
    db: AsyncSession, actor: TokenContext, product_id: str, project_id: str, *, binding_ids: list[str] | None = None, references=()
) -> list[str] | None:
    if actor.account_type != "human":
        return None
    try:
        _, product, project = await scoped_product(db, actor, product_id, project_id)
    except Exception:
        return None
    if product.archived_at is not None or project.archived_at is not None:
        return None
    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.tenant_id == actor.org_id,
                ConnectorCell.project_id == project_id,
                ConnectorCell.state == "active",
                ConnectorCell.audience.in_(("shared", "private")),
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(cells) != 1:
        return None
    query = select(ProductSourceBinding).where(
        ProductSourceBinding.tenant_id == actor.org_id,
        ProductSourceBinding.project_id == project_id,
        ProductSourceBinding.provider.in_(("gitlab", "jenkins") if binding_ids is None else ("gitlab", "jenkins", "github")),
        ProductSourceBinding.unlinked_at.is_(None),
    )
    if binding_ids is not None:
        query = query.where(ProductSourceBinding.id.in_(binding_ids))
    bindings = (await db.scalars(query.limit(3 if binding_ids is None else 21).execution_options(populate_existing=True))).all()
    if binding_ids is None:
        if bindings and (len(bindings) != 2 or {binding.provider for binding in bindings} != {"gitlab", "jenkins"}):
            raise PipelineSelectionRequiredError
    elif len(bindings) != len(binding_ids):
        return None
    if not bindings or any(binding.status == "revoked" for binding in bindings):
        return None
    if not await pipeline_policy_access(db, actor, project_id, cells[0], bindings, references, product_id=product_id):
        return None
    policy = await db.get(ProductInsightsPolicy, (actor.org_id, product_id, project_id), populate_existing=True)
    feeds = policy.feeds if policy is not None else []
    if not isinstance(feeds, list) or any(not isinstance(feed, dict) for feed in feeds):
        return None
    sources = []
    for binding in bindings:
        if binding_view(binding, True)["status"] != "healthy" or await connection_access(db, actor, binding) is None:
            return None
        connection_id = binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id
        if not connection_id:
            return None
        enrolled = [feed for feed in feeds if feed.get("binding_id") == binding.id and feed.get("mode") == "pipeline.runs.v1"]
        if enrolled and (
            len(enrolled) != 1 or enrolled[0].get("feed") != binding.provider or enrolled[0].get("binding_generation") != binding.generation
        ):
            return None
        sources.append(
            json.dumps(
                {
                    "CellID": cells[0].id,
                    "TenantID": actor.org_id,
                    "ProjectID": project_id,
                    "Tool": binding.provider,
                    "ConnectionID": connection_id,
                    "Scope": binding.native_id,
                    **({"FeedMode": "pipeline.runs.v1", "BindingGeneration": binding.generation} if enrolled else {}),
                },
                separators=(",", ":"),
                ensure_ascii=False,
                allow_nan=False,
            )
            .replace("&", "\\u0026")
            .replace("<", "\\u003c")
            .replace(">", "\\u003e")
            .replace("\u2028", "\\u2028")
            .replace("\u2029", "\\u2029")
        )
    return sorted(sources)


def pipeline_response_scoped(body: bytes, actor: TokenContext, product_id: str, project_id: str, sources: list[str], start: str, end: str) -> bool:
    try:
        result = json.loads(body)
        expected = {(item["Tool"], item["ConnectionID"]) for item in map(json.loads, sources)}
        return (
            isinstance(result, dict)
            and result["schema_version"] == "pipeline-history/1.0"
            and result["product_id"] == product_id
            and result["project_id"] == project_id
            and result["window"] == {"start": start, "end": end}
            and sorted(result["coverage"]["sources"]) == sources
            and isinstance(result["items"], list)
            and len(result["items"]) <= 100
            and all(
                (item["provider"], item["source_ref"]["source_connection_id"]) in expected
                and item["source_ref"]["tenant_id"] == actor.org_id
                and item["source_ref"]["project_id"] == project_id
                for item in result["items"]
            )
        )
    except (KeyError, ValueError, TypeError, AttributeError):
        return False


async def pipeline_history_response(db: AsyncSession, actor: TokenContext, project_id: str, body: bytes) -> bytes:
    result = json.loads(body)
    coverage = result["coverage"]
    pins = coverage.pop("source_bindings", None)
    receipts = coverage.pop("input_receipts", [])
    if pins is not None and (
        not isinstance(pins, dict)
        or set(pins) != set(coverage["sources"])
        or not isinstance(receipts, list)
        or not receipts
        or any(
            not isinstance(receipt, dict)
            or not isinstance(receipt.get("content_digest"), str)
            or not re.fullmatch(r"[0-9a-f]{64}", receipt["content_digest"])
            or not isinstance(receipt.get("batch_id"), str)
            or not receipt["batch_id"]
            for receipt in receipts
        )
    ):
        raise ValueError("invalid immutable pipeline coverage")
    bindings = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.provider.in_(("gitlab", "jenkins", "github")),
                ProductSourceBinding.unlinked_at.is_(None),
                or_(
                    *(
                        and_(
                            ProductSourceBinding.provider == source["Tool"],
                            ProductSourceBinding.native_id == source["Scope"],
                            or_(
                                ProductSourceBinding.installation_id == source["ConnectionID"],
                                ProductSourceBinding.credential_id == source["ConnectionID"],
                                ProductSourceBinding.managed_gitlab_product_id == source["ConnectionID"],
                            ),
                        )
                        for source in map(json.loads, coverage["sources"])
                    )
                ),
            )
            .limit(21)
            .execution_options(populate_existing=True)
        )
    ).all()
    sources = []
    for encoded in coverage["sources"]:
        source = json.loads(encoded)
        matches = [
            binding
            for binding in bindings
            if (binding.provider, binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id, binding.native_id)
            == (source["Tool"], source["ConnectionID"], source["Scope"])
        ]
        if len(matches) != 1:
            raise ValueError("pipeline binding changed")
        binding = matches[0]
        pin = pins[encoded] if pins is not None else None
        if pins is not None and (
            not isinstance(pin, dict)
            or set(pin) != {"id", "generation", "revision"}
            or pin["id"] != binding.id
            or any(type(pin[field]) is not int or pin[field] < 1 for field in ("generation", "revision"))
        ):
            raise ValueError("pipeline binding differs from immutable coverage")
        sources.append(
            {
                "provider": source["Tool"],
                "connection_id": source["ConnectionID"],
                "scope": source["Scope"],
                "binding_id": binding.id,
                "binding_generation": pin["generation"] if pin is not None else None,
                "binding_revision": pin["revision"] if pin is not None else None,
                "input_receipts": receipts if pin is not None else [],
            }
        )
    coverage["sources"] = sources
    return json.dumps(result, separators=(",", ":")).encode()


def pipeline_worker_error(answer: httpx.Response) -> tuple[int, str]:
    codes = {
        404: {"not_found": "not_found"},
        409: {"cursor_invalidated": "snapshot_invalidated", "snapshot_incomplete": "snapshot_incomplete"},
        422: {"invalid_request": "invalid_query", "query_limit": "query_limit_exceeded"},
        429: {"worker_capacity": "query_capacity_exceeded"},
        503: {
            "reader_deadline": "query_timeout",
            "reader_memory": "query_memory_exceeded",
            "feature_disabled": "service_unavailable",
            "dataset_unavailable": "service_unavailable",
            "reader_unavailable": "service_unavailable",
        },
    }
    status = answer.status_code if answer.status_code in codes else 503
    try:
        detail = answer.json()["detail"]
    except (ValueError, KeyError, TypeError):
        detail = None
    defaults = {404: "not_found", 409: "snapshot_incomplete", 422: "invalid_query", 429: "query_capacity_exceeded", 503: "service_unavailable"}
    return status, codes[status].get(detail, defaults[status]) if isinstance(detail, str) else defaults[status]


async def pipeline_preparation(db: AsyncSession, actor: TokenContext, product_id: str, project_id: str, binding_ids: list[str]) -> dict:
    if actor.account_type != "human":
        raise HTTPException(404)
    db.expire_all()
    member, product, project = await scoped_product(db, actor, product_id, project_id)
    if product.archived_at is not None or project.archived_at is not None:
        raise HTTPException(404)
    bindings = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.id.in_(binding_ids),
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(bindings) != len(binding_ids) or any(binding.status == "revoked" for binding in bindings):
        raise HTTPException(404)
    if any(
        binding.provider not in ("gitlab", "jenkins", "github")
        or binding.provider == "github"
        and not re.fullmatch(r"[1-9][0-9]*", binding.native_id)
        for binding in bindings
    ):
        raise HTTPException(422)
    bindings.sort(key=lambda binding: (binding.provider != "gitlab", binding.id))
    now = datetime.now(UTC)
    for binding in bindings:
        if await collection_connection_access(db, actor, binding, product_id) is None:
            raise HTTPException(404)
    cells = (
        await db.scalars(
            select(ConnectorCell)
            .where(
                ConnectorCell.tenant_id == actor.org_id,
                ConnectorCell.project_id == project_id,
                ConnectorCell.state == "active",
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    cell = cells[0] if len(cells) == 1 else None
    realm = (
        await db.get(ConnectorPolicyRealm, (actor.org_id, project_id, cell.realm_id, cell.realm_revision), populate_existing=True)
        if cell is not None
        else None
    )
    if realm is None or realm.state != "active":
        cell = None
    sources = []
    for binding in bindings:
        status = "healthy" if binding_view(binding, True, now)["status"] == "healthy" else "stale"
        consent = "absent"
        grant = None
        if cell is not None:
            grant = await db.scalar(
                select(ConnectorCollectionGrant)
                .where(
                    ConnectorCollectionGrant.tenant_id == actor.org_id,
                    ConnectorCollectionGrant.project_id == project_id,
                    ConnectorCollectionGrant.binding_id == binding.id,
                    ConnectorCollectionGrant.cell_id == cell.id,
                    ConnectorCollectionGrant.consumer == cell.workload_id,
                    ConnectorCollectionGrant.purpose == "collection",
                    ConnectorCollectionGrant.granting_actor_id == member.id,
                )
                .order_by(ConnectorCollectionGrant.created_at.desc(), ConnectorCollectionGrant.id.desc())
                .limit(1)
                .execution_options(populate_existing=True)
            )
            if grant is not None:
                operation = await db.scalar(
                    select(ProductOperation)
                    .where(
                        ProductOperation.tenant_id == actor.org_id,
                        ProductOperation.product_id == product_id,
                        ProductOperation.project_id == project_id,
                        ProductOperation.binding_id == binding.id,
                        ProductOperation.actor_id == member.id,
                        ProductOperation.operation == "createCollectionGrant",
                        ProductOperation.receipt["grant_id"].as_string() == grant.id,
                    )
                    .limit(1)
                    .execution_options(populate_existing=True)
                )
                expected_source = {
                    "tenant_id": actor.org_id,
                    "project_id": project_id,
                    "source_connection_id": binding.installation_id or binding.credential_id or binding.managed_gitlab_product_id,
                    "record_type": binding.kind,
                    "record_id": binding.native_id,
                    "record_revision": (binding.observed or {}).get("source_revision"),
                }
                if grant.state == "revoked":
                    consent = "revoked"
                elif (
                    operation is None
                    or operation.state != "succeeded"
                    or not isinstance(operation.request, dict)
                    or not isinstance(operation.request.get("selection"), dict)
                    or operation.request["selection"].get("binding_revision") != binding.revision
                    or operation.request.get("expected_revision") != product.revision
                    or operation.request["selection"].get("binding_generation") != binding.generation
                    or operation.request["selection"].get("cell_id") != cell.id
                    or operation.request["selection"].get("consumer") != cell.workload_id
                    or operation.request["selection"].get("purpose") != "collection"
                    or grant.policy_revision != realm.revision
                    or grant.binding_generation != binding.generation
                    or grant.source_selections != [expected_source]
                    or not expected_source["record_revision"]
                ):
                    consent = "stale"
                elif grant.expires_at.replace(tzinfo=UTC) <= now:
                    consent = "expired"
                else:
                    consent = "usable"
        if status == "stale" and consent == "usable":
            consent = "stale"
        sources.append(
            {
                "provider": binding.provider,
                "label": (
                    binding.desired.get("display_name")
                    if isinstance(binding.desired, dict) and isinstance(binding.desired.get("display_name"), str) and binding.desired["display_name"]
                    else f"{binding.namespace}/{binding.native_id}"
                ),
                "binding_id": binding.id,
                "binding_generation": binding.generation,
                "binding_revision": binding.revision,
                "status": status,
                "consent": {
                    "state": consent,
                    "grant_id": grant.id if consent == "usable" else None,
                    "expires_at": grant.expires_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z") if consent == "usable" else None,
                },
            }
        )
    if os.environ.get("INSIGHTS_PIPELINE_ENABLED", "true") != "true":
        state, reason = "blocked", "disabled"
    elif cell is None:
        state, reason = "blocked", "runtime_unavailable"
    elif any(source["status"] == "stale" or source["consent"]["state"] == "stale" for source in sources):
        state, reason = "blocked", "stale_source_or_profile"
    elif any(source["consent"]["state"] == "revoked" for source in sources):
        state, reason = "blocked", "consent_revoked"
    elif any(source["consent"]["state"] in ("absent", "expired") for source in sources):
        state, reason = "consent_required", "collection_consent_required"
    else:
        state, reason = "ready", None
    return {
        "schema_version": "pipeline-preparation-v1",
        "product_id": product_id,
        "project_id": project_id,
        "profile_revision": product.revision,
        "generated_at": now.isoformat().replace("+00:00", "Z"),
        "cell": {"id": cell.id, "consumer": cell.workload_id} if cell is not None else None,
        "sources": sources,
        "refresh": {"state": state, "reason": reason},
    }


@router.get("/engineering-insights/v1/projects/{project_id}/pipeline-sources", operation_id="preparePipelineSources")
async def prepare_pipeline_sources(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    def denied(code: str, status: int):
        return Response(
            content=json.dumps({"error": {"code": code, "message": "Pipeline unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    params = request.query_params
    binding_ids = params.getlist("binding_id")
    if (
        set(params) != {"product_id", "binding_id"}
        or len(params.getlist("product_id")) != 1
        or not IDENTIFIER.fullmatch(params["product_id"])
        or not 1 <= len(binding_ids) <= 20
        or len(set(binding_ids)) != len(binding_ids)
        or any(not IDENTIFIER.fullmatch(identifier) for identifier in binding_ids)
    ):
        return denied("invalid_query", 422)
    try:
        prepared = await pipeline_preparation(db, actor, params["product_id"], project_id, binding_ids)
        async with release_authority(db, PREPARATION_AUTHORITY_MODELS):
            checked = await pipeline_preparation(db, actor, params["product_id"], project_id, binding_ids)
            if {key: value for key, value in prepared.items() if key != "generated_at"} != {
                key: value for key, value in checked.items() if key != "generated_at"
            }:
                return denied("not_found", 404)
            return Response(content=json.dumps(checked), media_type="application/json", headers={"Cache-Control": "no-store"})
    except HTTPException as error:
        if error.status_code == 422:
            return denied("invalid_query", 422)
        return denied("not_found" if error.status_code == 404 else "service_unavailable", 404 if error.status_code == 404 else 503)
    except Exception:
        return denied("service_unavailable", 503)


async def native_delivery_access(db: AsyncSession, actor: TokenContext, product_id: str, project_id: str, source: str = "adp.delivery") -> bool:
    from src.products.insights_native_policy import native_read_access

    if await native_read_access(db, actor, product_id, project_id, source):
        return True
    grants = (
        await db.scalars(
            select(CredentialServiceDelegation)
            .where(
                CredentialServiceDelegation.tenant_id == actor.org_id,
                CredentialServiceDelegation.product_id == product_id,
                CredentialServiceDelegation.project_id == project_id,
                CredentialServiceDelegation.sources.cast(String).contains(json.dumps(source)),
                CredentialServiceDelegation.operations.cast(String).contains('"product:read"'),
                CredentialServiceDelegation.revoked_at.is_(None),
                CredentialServiceDelegation.expires_at > datetime.now(UTC),
            )
            .limit(101)
            .execution_options(populate_existing=True)
        )
    ).all()
    return len(grants) <= 100 and any(source in grant.sources and "product:read" in grant.operations for grant in grants)


async def current_repository_instance(db, actor, product_id, project_id, source_id, source_scope):
    bindings = (
        await db.scalars(
            select(ProductSourceBinding)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.kind == "repository",
                ProductSourceBinding.provider == "gitlab",
                ProductSourceBinding.native_id == source_scope,
                ProductSourceBinding.unlinked_at.is_(None),
                or_(ProductSourceBinding.credential_id == source_id, ProductSourceBinding.managed_gitlab_product_id == source_id),
            )
            .limit(2)
            .execution_options(populate_existing=True)
        )
    ).all()
    if len(bindings) != 1 or binding_view(bindings[0], True)["status"] != "healthy":
        return None
    connection = await connection_access(db, actor, bindings[0], refresh=True)
    if connection is None:
        return None
    instance = getattr(connection, "instance_url", None) or (getattr(connection, "scopes", None) or {}).get("instance")
    if not instance:
        return None
    from src.orchestration.repository_connection import canonical_instance

    try:
        return canonical_instance(instance)
    except ValueError:
        return None


@router.get("/engineering-insights/v2/projects/{project_id}/repository-instance-authority")
async def repository_instance_authority(
    project_id: str,
    product_id: str,
    source_connection_id: str,
    source_scope: str,
    response: Response,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    if (
        actor.account_type != "human"
        or not IDENTIFIER.fullmatch(project_id)
        or not IDENTIFIER.fullmatch(product_id)
        or not IDENTIFIER.fullmatch(source_connection_id)
        or not re.fullmatch(r"[1-9][0-9]*", source_scope)
    ):
        raise HTTPException(403, detail="access_denied")
    reference = {
        "tenant_id": actor.org_id,
        "project_id": project_id,
        "source_connection_id": source_connection_id,
        "record_type": "repository",
        "record_id": source_scope,
        "record_revision": "selected",
    }
    async with release_authority(db):
        try:
            await scoped_product(db, actor, product_id, project_id)
            if not await current_dependency_access(db, actor, project_id, [reference], include_managed=True):
                raise HTTPException(403)
            instance = await current_repository_instance(db, actor, product_id, project_id, source_connection_id, source_scope)
            if instance is None:
                raise HTTPException(403)
        except HTTPException:
            raise HTTPException(403, detail="access_denied") from None
        response.headers["Cache-Control"] = "no-store"
        return {"instance": instance}


@router.get("/engineering-insights/v2/projects/{project_id}/native-lineage-authority", operation_id="nativeLineageAuthority")
async def native_lineage_authority(
    project_id: str,
    product_id: str,
    response: Response,
    source: str = "adp.delivery",
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    if (
        actor.account_type != "human"
        or not IDENTIFIER.fullmatch(product_id)
        or not IDENTIFIER.fullmatch(project_id)
        or source not in ("adp.delivery", "adp.usage")
    ):
        raise HTTPException(403, detail="access_denied")
    try:
        await scoped_product(db, actor, product_id, project_id)
        if not await native_delivery_access(db, actor, product_id, project_id, source):
            raise HTTPException(403, detail="access_denied")
    except HTTPException:
        raise HTTPException(403, detail="access_denied") from None
    response.headers["Cache-Control"] = "no-store"
    return {"authorized": True}


async def story_dependency_access(db, actor, product_id, project_id, sources, identities):
    if not isinstance(identities, list) or not identities:
        return False
    for identity in identities:
        if (
            not isinstance(identity, dict)
            or not all(isinstance(identity.get(field), str) and identity[field] for field in results.projection.REFERENCE_FIELDS)
            or identity["tenant_id"] != actor.org_id
            or identity["project_id"] != project_id
            or identity["source_connection_id"] not in sources
            or (identity["source_connection_id"] not in ("adp.delivery", "adp.usage") and identity["record_type"] not in get_args(KINDS))
        ):
            return False
    for source in sources:
        if source in ("adp.delivery", "adp.usage") and not await native_delivery_access(db, actor, product_id, project_id, source):
            return False
    return await current_dependency_access(
        db,
        actor,
        project_id,
        [identity for identity in identities if identity["source_connection_id"] not in ("adp.delivery", "adp.usage")]
        + [
            {
                "tenant_id": actor.org_id,
                "project_id": project_id,
                "source_connection_id": source,
                "record_type": "source",
                "record_id": source,
                "record_revision": "current",
            }
            for source in sources
            if source not in ("adp.delivery", "adp.usage")
        ],
        include_managed=True,
    )


@router.get("/engineering-insights/v2/projects/{project_id}/stories/{story_ref_token}/trace", operation_id="readProductStoryTrace")
async def read_product_story_trace(
    project_id: str,
    story_ref_token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    def denied(code: str, status: int):
        return Response(
            content=json.dumps({"error": {"code": code, "message": "Story trace unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    entered = time.monotonic()
    params = request.query_params
    try:
        if (
            not IDENTIFIER.fullmatch(project_id)
            or not set(params) <= {"product_id", "start", "end", "limit", "cursor"}
            or not {"product_id", "start", "end"} <= set(params)
            or any(len(params.getlist(key)) != 1 for key in params)
            or not IDENTIFIER.fullmatch(params["product_id"])
            or not 1 <= int(params.get("limit", "25")) <= 100
            or not re.fullmatch(r"[A-Za-z0-9_-]{1,1024}", story_ref_token)
        ):
            raise ValueError
        selected = json.loads(base64.urlsafe_b64decode(story_ref_token + "=" * (-len(story_ref_token) % 4)))
        if (
            not isinstance(selected, dict)
            or set(selected) != {"source_connection_id", "source_system", "source_scope", "native_number"}
            or selected["source_system"] not in ("github", "gitlab")
            or not isinstance(selected["source_connection_id"], str)
            or not IDENTIFIER.fullmatch(selected["source_connection_id"])
            or any(
                not isinstance(selected[field], str) or not re.fullmatch(r"[1-9][0-9]*", selected[field])
                for field in ("source_scope", "native_number")
            )
        ):
            raise ValueError
        start_at, end_at = [datetime.fromisoformat(params[key].replace("Z", "+00:00")) for key in ("start", "end")]
        if start_at.utcoffset() is None or end_at.utcoffset() is None or not timedelta(0) < end_at - start_at <= timedelta(days=30):
            raise ValueError
    except (ValueError, TypeError, UnicodeError, KeyError, OverflowError):
        return denied("invalid_query", 422)
    product_id = params["product_id"]
    target = {
        "tenant_id": actor.org_id,
        "project_id": project_id,
        "source_connection_id": selected["source_connection_id"],
        "record_type": "repository",
        "record_id": selected["source_scope"],
        "record_revision": "selected",
    }

    async def authorized(dependencies, identities=()):
        if actor.account_type != "human":
            return False
        try:
            await scoped_product(db, actor, product_id, project_id)
        except Exception:
            return False
        return await story_dependency_access(
            db,
            actor,
            product_id,
            project_id,
            [selected["source_connection_id"], *dependencies],
            [target, *identities],
        )

    async def selected_instance():
        if selected["source_system"] == "github":
            return "https://github.com"
        return await current_repository_instance(db, actor, product_id, project_id, selected["source_connection_id"], selected["source_scope"])

    async def authority_revision():
        bindings = (
            await db.scalars(
                select(ProductSourceBinding)
                .where(
                    ProductSourceBinding.tenant_id == actor.org_id,
                    ProductSourceBinding.project_id == project_id,
                    ProductSourceBinding.unlinked_at.is_(None),
                )
                .limit(101)
                .execution_options(populate_existing=True)
            )
        ).all()
        if len(bindings) > 100:
            raise HTTPException(429, detail="query_capacity_exceeded")
        credential_ids = {binding.credential_id for binding in bindings if binding.credential_id}
        mapping_ids = {binding.installation_id for binding in bindings if binding.installation_id}
        mappings = (
            await db.scalars(select(ChannelTenantMap).where(ChannelTenantMap.org_id == actor.org_id, ChannelTenantMap.id.in_(mapping_ids)).limit(101))
        ).all()
        installation_ids = {mapping.installation_id for mapping in mappings if mapping.installation_id}
        revisions = []
        for model in (
            Product,
            Project,
            ProductProjectBinding,
            ProductSourceBinding,
            UserCredential,
            CredentialServiceDelegation,
            ChannelTenantMap,
            InstallationRevocation,
            TenantMembership,
            TeamMembership,
        ):
            columns = model.__table__.c
            selected_columns = [
                column
                for column in columns
                if column.primary_key
                or column.name
                in (
                    "revision",
                    "relationship_revision",
                    "realm_revision",
                    "routing_revision",
                    "policy_revision",
                    "generation",
                    "status",
                    "state",
                    "updated_at",
                    "revoked_at",
                    "unlinked_at",
                    "valid_to",
                    "expires_at",
                    "active",
                    "is_active",
                    "is_primary",
                    "role",
                    "credential_id",
                    "installation_id",
                    "source_connection_id",
                    "operations",
                    "sources",
                    "ownership_disputed",
                    "realm_id",
                    "descriptor_digest",
                    "installed_by_user_id",
                    "provider_revoked",
                    "restored_at",
                )
            ]
            statement = select(*selected_columns)
            if "tenant_id" in columns:
                statement = statement.where(columns.tenant_id == actor.org_id)
            elif "org_id" in columns:
                statement = statement.where(columns.org_id == actor.org_id)
            if "project_id" in columns:
                statement = statement.where(columns.project_id == project_id)
            if "product_id" in columns and model is not UserCredential:
                statement = statement.where(columns.product_id == product_id)
            if model is Product:
                statement = statement.where(columns.id == product_id)
            if model is Project:
                statement = statement.where(columns.id == project_id)
            if model is UserCredential:
                statement = statement.where(columns.id.in_(credential_ids))
            if model is CredentialServiceDelegation:
                # Human story access uses only native lineage/usage read grants.
                # Collector leases must not invalidate a reader or exhaust its bound.
                statement = statement.where(
                    columns.operations.cast(String).contains('"product:read"'),
                    or_(columns.sources.cast(String).contains('"adp.delivery"'), columns.sources.cast(String).contains('"adp.usage"')),
                )
            if model is ProductProjectBinding:
                statement = statement.where(columns.valid_to.is_(None))
            if model is ProductSourceBinding:
                statement = statement.where(columns.unlinked_at.is_(None))
            if model is ChannelTenantMap:
                statement = statement.where(columns.id.in_(mapping_ids))
            if model is InstallationRevocation:
                statement = statement.where(columns.installation_id.in_(installation_ids))
            if model is TenantMembership:
                statement = statement.where(columns.tenant_id == actor.org_id)
            if model is TeamMembership:
                statement = statement.where(columns.org_id == actor.org_id)
            if "user_id" in columns and model is not UserCredential:
                statement = statement.where(columns.user_id == actor.user_id)
            rows = (await db.execute(statement.limit(101))).all()
            if len(rows) > 100:
                raise HTTPException(429, detail="query_capacity_exceeded")
            revisions.append((model.__tablename__, sorted(tuple(str(value) for value in row) for row in rows)))
        return hashlib.sha256(json.dumps((actor.user_id, revisions), separators=(",", ":")).encode()).hexdigest()

    if os.environ.get("INSIGHTS_STORY_TRACE_ENABLED") != "true":
        return denied("feature_disabled", 503)
    if not await authorized([]):
        return denied("access_denied", 403)
    endpoint = os.environ.get("INSIGHTS_STORY_TRACE_READ_URL", "")
    parsed = urlsplit(endpoint)
    if (
        not (
            parsed.scheme == "https"
            or parsed.scheme == "http"
            and parsed.hostname == "insights-worker.adp-insights.svc.cluster.local"
            and parsed.port == 8080
        )
        or not parsed.netloc
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path != "/internal/v2/stories"
    ):
        return denied("service_unavailable", 503)
    query = {key: params[key] for key in params}
    query.update(tenant_id=actor.org_id, project_id=project_id)
    try:
        async with release_authority(db):
            if not await authorized([]):
                return denied("access_denied", 403)
            instance = await selected_instance()
            revision = await authority_revision()
        query["authority_revision"] = revision
        if instance:
            query["repository_instance"] = instance
        async with httpx.AsyncClient(timeout=25) as client:
            answer = await client.get(
                endpoint + "/" + story_ref_token + "/trace", params=query, headers={"Authorization": request.headers.get("Authorization", "")}
            )
        if answer.status_code != 200:
            worker_code = None
            if answer.status_code in (409, 503):
                try:
                    worker_code = answer.json().get("detail")
                except (ValueError, TypeError, AttributeError):
                    pass
            return denied(
                worker_code
                if (
                    answer.status_code == 409
                    and worker_code in ("snapshot_pending", "stale_cursor")
                    or answer.status_code == 503
                    and worker_code == "reader_deadline"
                )
                else {401: "unauthorized", 403: "access_denied", 409: "snapshot_pending", 422: "invalid_query", 429: "capacity_exceeded"}.get(
                    answer.status_code, "service_unavailable"
                ),
                answer.status_code if answer.status_code in (401, 403, 409, 422, 429) else 503,
            )
        if len(answer.content) > 2 * 1024 * 1024:
            return denied("capacity_exceeded", 429)
        trace = answer.json()
        dependencies = trace["dependencies"]
        identities = trace["dependency_identities"]
        if (
            trace["schema_version"] != "story-trace/1.0"
            or trace["project_id"] != project_id
            or trace["product_id"] != product_id
            or trace["subject_ref"] != selected
            or not isinstance(dependencies, list)
            or not 1 <= len(dependencies) <= 100
            or len(set(dependencies)) != len(dependencies)
            or selected["source_connection_id"] not in dependencies
            or not isinstance(identities, list)
            or not identities
            or not isinstance(trace["nodes"], list)
            or len(trace["nodes"]) > 100
            or any(
                node["tenant_id"] != actor.org_id or node["project_id"] != project_id or node["source_connection_id"] not in dependencies
                for node in trace["nodes"]
            )
        ):
            return denied("access_denied", 403)
        for node in trace["nodes"]:
            if isinstance(node.get("report"), dict) and re.fullmatch(r"[0-9a-f]{64}", node["report"].get("sha256", "")):
                reference = {
                    field: node[field] for field in ("tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")
                }
                reference.update(dataset_version=trace["dataset_version"], report_sha256=node["report"]["sha256"])
                node["evidence_token"] = base64.urlsafe_b64encode(json.dumps(reference, sort_keys=True).encode()).decode().rstrip("=")
        async with release_authority(db):
            if (
                not await authorized(dependencies, identities)
                or await selected_instance() != instance
                or any(
                    node.get("record_type", "").startswith("native_")
                    and (
                        instance is None
                        or (
                            node.get("record_type") == "native_node"
                            and node.get("payload", {}).get("repository_connection", {}).get("instance") != instance
                        )
                    )
                    for node in trace["nodes"]
                    if selected["source_system"] == "gitlab"
                )
            ):
                return denied("access_denied", 403)
            if time.monotonic() - entered >= 30:
                return denied("reader_deadline", 503)
            if await authority_revision() != revision:
                return denied("stale_cursor" if "cursor" in params else "access_denied", 409 if "cursor" in params else 403)
            trace["authority_revision"] = revision
            trace["repository_instance"] = instance
            output = json.dumps(trace)
            if len(output.encode()) > 2 * 1024 * 1024:
                return denied("capacity_exceeded", 429)
            return Response(content=output, media_type="application/json", headers={"Cache-Control": "no-store"})
    except HTTPException as error:
        return denied("capacity_exceeded" if error.status_code == 429 else "access_denied", error.status_code if error.status_code == 429 else 403)
    except (httpx.HTTPError, OSError):
        return denied("service_unavailable", 503)
    except Exception:
        return denied("access_denied", 403)


@router.get("/engineering-insights/v2/projects/{project_id}/stories/{story_ref_token}/evidence/{record_token}")
async def read_product_story_evidence(
    project_id: str,
    story_ref_token: str,
    record_token: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    def denied(status):
        return Response(
            content=json.dumps({"error": {"code": "access_denied", "message": "Evidence unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    if not re.fullmatch(r"[A-Za-z0-9_-]{1,4096}", record_token):
        return denied(422)
    trace_response = await read_product_story_trace(project_id, story_ref_token, request, db, actor)
    if trace_response.status_code != 200:
        return trace_response
    try:
        reference = json.loads(base64.urlsafe_b64decode(record_token + "=" * (-len(record_token) % 4)))
        trace = json.loads(trace_response.body)
        matches = [node for node in trace["nodes"] if node.get("evidence_token") == record_token]
        if len(matches) != 1 or not isinstance(reference, dict) or reference.get("dataset_version") != trace["dataset_version"]:
            return denied(403)
        endpoint = os.environ.get("INSIGHTS_STORY_TRACE_READ_URL", "")
        query = {key: request.query_params[key] for key in request.query_params}
        query.update(tenant_id=actor.org_id, project_id=project_id, authority_revision=trace["authority_revision"])
        if trace.get("repository_instance"):
            query["repository_instance"] = trace["repository_instance"]
        async with httpx.AsyncClient(timeout=10) as client:
            evidence = await client.get(
                endpoint + "/" + story_ref_token + "/evidence/" + record_token,
                params=query,
                headers={"Authorization": request.headers.get("Authorization", "")},
            )
        if evidence.status_code != 200 or len(evidence.content) > 2 * 1024 * 1024:
            return denied(403)
        if hashlib.sha256(evidence.content).hexdigest() != matches[0]["report"]["sha256"]:
            return denied(403)
        checked = await read_product_story_trace(project_id, story_ref_token, request, db, actor)
        if checked.status_code != 200 or json.loads(checked.body)["authority_revision"] != trace["authority_revision"]:
            return denied(403)
        async with release_authority(db):
            await scoped_product(db, actor, request.query_params["product_id"], project_id)
            selected_ref = {
                "tenant_id": actor.org_id,
                "project_id": project_id,
                "source_connection_id": trace["subject_ref"]["source_connection_id"],
                "record_type": "repository",
                "record_id": trace["subject_ref"]["source_scope"],
                "record_revision": "selected",
            }
            if not await story_dependency_access(
                db,
                actor,
                request.query_params["product_id"],
                project_id,
                trace["dependencies"],
                [selected_ref, *trace["dependency_identities"]],
            ):
                return denied(403)
            if (
                trace["subject_ref"]["source_system"] == "gitlab"
                and await current_repository_instance(
                    db, actor, request.query_params["product_id"], project_id, selected_ref["source_connection_id"], selected_ref["record_id"]
                )
                != trace["repository_instance"]
            ):
                return denied(403)
            return Response(
                content=evidence.content,
                media_type=evidence.headers.get("content-type", "application/octet-stream"),
                headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff"},
            )
    except (ValueError, TypeError, KeyError, UnicodeError, HTTPException, httpx.HTTPError, OSError):
        return denied(403)


@router.get("/engineering-insights/v1/projects/{project_id}/pipelines", operation_id="readPipelineHistory")
async def read_pipeline_history(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    def denied(code, status):
        return Response(
            content=json.dumps({"error": {"code": code, "message": "Pipeline unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    entered = time.monotonic()
    params = request.query_params
    binding_ids = params.getlist("binding_id") if "binding_id" in params else None
    if (
        (not {"product_id", "start", "end"} <= set(params) or set(params) - {"product_id", "start", "end", "limit", "cursor", "binding_id"})
        or any(len(params.getlist(key)) != 1 for key in params if key != "binding_id")
        or (
            binding_ids is not None
            and (
                not 1 <= len(binding_ids) <= 20
                or len(set(binding_ids)) != len(binding_ids)
                or any(not IDENTIFIER.fullmatch(identifier) for identifier in binding_ids)
            )
        )
    ):
        return denied("invalid_query", 422)
    try:
        limit = int(params.get("limit", "25"))
        if not 1 <= limit <= 100 or str(limit) != params.get("limit", "25"):
            raise ValueError
        if any(not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d{1,6})?Z", params[field]) for field in ("start", "end")):
            raise ValueError
        start = datetime.fromisoformat(params["start"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(params["end"].replace("Z", "+00:00"))
        if start.tzinfo != UTC or not start < end <= start + timedelta(days=30):
            raise ValueError
        if "cursor" in params and not re.fullmatch(r"[A-Za-z0-9_-]{1,450}\.[0-9a-f]{64}", params["cursor"]):
            raise ValueError
    except (ValueError, OverflowError):
        return denied("invalid_query", 422)
    product_id = params["product_id"]
    try:
        sources = await pipeline_sources(db, actor, product_id, project_id, binding_ids=binding_ids)
    except PipelineSelectionRequiredError:
        return denied("pipeline_selection_required", 409)
    except Exception:
        return denied("not_found", 404)
    if sources is None:
        return denied("not_found", 404)
    if os.environ.get("INSIGHTS_PIPELINE_ENABLED", "true") != "true":
        return denied("service_unavailable", 503)
    remaining = 30 - (time.monotonic() - entered)
    if remaining <= 0:
        return denied("query_timeout", 503)
    endpoint = os.environ.get("INSIGHTS_PIPELINE_READ_URL", "")
    url = urlsplit(endpoint)
    if (
        not (
            url.scheme == "https" or (url.scheme == "http" and url.hostname == "insights-worker.adp-insights.svc.cluster.local" and url.port == 8080)
        )
        or not url.netloc
        or url.username
        or url.password
        or url.query
        or url.fragment
        or url.path != "/internal/v1/pipelines/read"
    ):
        return denied("service_unavailable", 503)
    query = [
        ("tenant_id", actor.org_id),
        ("project_id", project_id),
        ("product_id", product_id),
        ("start", params["start"]),
        ("end", params["end"]),
        ("limit", limit),
    ]
    query.extend(("source", source) for source in sources)
    if "cursor" in params:
        query.append(("cursor", params["cursor"]))
    try:
        async with httpx.AsyncClient(timeout=remaining) as client:
            answer = await client.get(endpoint, params=query, headers={"Authorization": request.headers.get("Authorization", "")})
        if answer.status_code != 200:
            status, code = pipeline_worker_error(answer)
            return denied(code, status)
        body = answer.content
        if len(body) > 1 << 20:
            return denied("query_limit_exceeded", 422)
        if not pipeline_response_scoped(body, actor, product_id, project_id, sources, params["start"], params["end"]):
            return denied("not_found", 404)
        async with release_authority(db):
            if time.monotonic() - entered >= 30:
                return denied("query_timeout", 503)
            references = [item["source_ref"] for item in json.loads(body)["items"]]
            if await pipeline_sources(db, actor, product_id, project_id, binding_ids=binding_ids, references=references) != sources:
                return denied("not_found", 404)
            body = await pipeline_history_response(db, actor, project_id, body)
            if len(body) > 1 << 20:
                return denied("query_limit_exceeded", 422)
            if time.monotonic() - entered >= 30:
                return denied("query_timeout", 503)
            return Response(content=body, media_type="application/json", headers={"Cache-Control": "no-store"})
    except (httpx.HTTPError, OSError):
        return denied("query_timeout" if time.monotonic() - entered >= 30 else "service_unavailable", 503)
    except Exception:
        return denied("not_found", 404)


@router.get("/engineering-insights/v1/projects/{project_id}/results", operation_id="readBusinessContextResults")
async def read_business_context_results(
    project_id: str,
    request: Request,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    def denied(code, status):
        return Response(
            content=json.dumps({"error": {"code": code, "message": "Result unavailable"}}),
            status_code=status,
            media_type="application/json",
            headers={"Cache-Control": "no-store"},
        )

    try:
        project_allowed = await current_project_access(db, actor, project_id)
        if not project_allowed:
            return denied("not_found", 404)
        policy = await run_in_threadpool(read_policy, actor.org_id, project_id)
        policy_allowed = policy is not None and await current_policy_access(db, actor, project_id, policy)
    except Exception:
        return denied("projection_incomplete", 409)
    reader = results.ResultsReader(
        read_snapshot,
        lambda tenant, project, viewer: tenant == actor.org_id and viewer == actor.user_id and project == project_id and project_allowed,
        get_settings().token_secret_key,
        read_policy=lambda tenant, project: policy,
        can_read_policy=lambda tenant, project, viewer, descriptor: (
            tenant == actor.org_id and project == project_id and viewer == actor.user_id and descriptor == policy and policy_allowed
        ),
    )
    adapter = results.ResultsApp(reader, lambda environ: (actor.org_id, actor.user_id))
    status = []
    headers = []

    def start_response(value, extra):
        status.append(value)
        headers.extend(extra)

    body = await run_in_threadpool(
        lambda: b"".join(
            adapter({"PATH_INFO": request.url.path, "QUERY_STRING": request.url.query, "REQUEST_METHOD": request.method}, start_response)
        )
    )
    if status[0].startswith("200"):
        try:
            latest_policy = await run_in_threadpool(read_policy, actor.org_id, project_id)
            if latest_policy != policy:
                return denied("not_found", 404)
            async with release_authority(db):
                if not await current_project_access(db, actor, project_id):
                    return denied("not_found", 404)
                if not await current_policy_access(db, actor, project_id, policy):
                    return denied("not_found", 404)
                return Response(content=body, status_code=200, headers=dict(headers))
        except Exception:
            return denied("projection_incomplete", 409)
    return Response(content=body, status_code=int(status[0].split(" ", 1)[0]), headers=dict(headers))
