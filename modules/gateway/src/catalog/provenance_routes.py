"""Authorized, immutable catalog change discovery and original-version readback."""

import hashlib
import json
from datetime import datetime

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from fastapi.routing import APIRoute
from sqlalchemy import and_, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.catalog.initiative_routes import NativeWorkRef, allowed_work_sources, initiative, initiative_view, scoped_project
from src.catalog.models import CatalogChange, ContributionVersion, InitiativeVersion, MembershipVersion, PortfolioVersion
from src.catalog.routes import (
    CATALOG_SOURCE,
    PRODUCT_SOURCE,
    RecordRef,
    fail,
    instant,
    member_for,
    membership_view,
    page_cursor,
    portfolio_view,
    read_cursor,
    scope_digest,
    visible_portfolio,
    visible_product,
    wire_time,
)
from src.products.models import ProductSourceBinding
from src.shared.database import get_db
from src.shared.models.base import utcnow
from src.shared.schemas.auth import TokenContext


class ProvenanceRoute(APIRoute):
    def get_route_handler(self):
        handler = super().get_route_handler()

        async def handle(request: Request):
            try:
                return await handler(request)
            except RequestValidationError:
                return JSONResponse(status_code=422, content={"detail": {"code": "invalid_request", "message": "Invalid request"}})

        return handle


router = APIRouter(prefix="/v1/catalog/changes", tags=["catalog"], route_class=ProvenanceRoute)


def qualified(project_id: str, source: str, kind: str, identifier: str, revision: str, tenant_id: str) -> dict:
    return {
        "tenant_id": tenant_id,
        "project_id": project_id,
        "source_connection_id": source,
        "record_type": kind,
        "record_id": identifier,
        "record_revision": revision,
    }


async def context(db: AsyncSession, actor: TokenContext, product_id: str, project_id: str):
    try:
        member = await member_for(db, actor)
        await scoped_project(db, actor, member, project_id)
    except HTTPException:
        fail(404, "not_found")
    if not await visible_product(db, member, actor.org_id, product_id, project_id, is_platform_admin=actor.is_admin):
        fail(404, "not_found")
    return member


async def authorize(db: AsyncSession, actor: TokenContext, member, change: CatalogChange, product_id: str, project_id: str, row):
    if change.source_connection_id != CATALOG_SOURCE or change.record_type not in {"portfolio", "portfolio_product", "initiative", "contribution"}:
        fail(404, "not_found")
    if change.record_type in {"portfolio", "portfolio_product"}:
        portfolio_id = row.portfolio_id if change.record_type == "portfolio_product" else row.id
        linked = await db.scalar(
            select(MembershipVersion.relationship_id)
            .where(
                MembershipVersion.tenant_id == actor.org_id,
                MembershipVersion.portfolio_id == portfolio_id,
                MembershipVersion.product_id == product_id,
                MembershipVersion.project_id == project_id,
            )
            .limit(1)
        )
        if not linked or (change.record_type == "portfolio_product" and (row.product_id, row.project_id) != (product_id, project_id)):
            fail(404, "not_found")
        await visible_portfolio(db, actor, portfolio_id, member)
    else:
        initiative_id = row.initiative_id if change.record_type == "contribution" else row.id
        linked = await db.scalar(
            select(ContributionVersion.id)
            .where(
                ContributionVersion.tenant_id == actor.org_id,
                ContributionVersion.initiative_id == initiative_id,
                ContributionVersion.product_id == product_id,
                ContributionVersion.project_id == project_id,
            )
            .limit(1)
        )
        if not linked or (change.record_type == "contribution" and (row.product_id, row.project_id) != (product_id, project_id)):
            fail(404, "not_found")
        await initiative(db, actor, initiative_id, member)

    references = list(change.source_refs)
    if isinstance(row, MembershipVersion):
        references.extend([membership_view(row)["portfolio_ref"], membership_view(row)["product_ref"]])
    if isinstance(row, ContributionVersion):
        references.extend([row.data["initiative_ref"], row.data["product_ref"], *(link["work_ref"] for link in row.work_links)])
    for raw in references:
        try:
            reference = (
                RecordRef.model_validate(raw)
                if raw["source_connection_id"] in {CATALOG_SOURCE, PRODUCT_SOURCE}
                else NativeWorkRef.model_validate(raw)
            )
        except (KeyError, ValueError):
            fail(404, "not_found")
        if (reference.tenant_id, reference.project_id) != (actor.org_id, project_id):
            fail(404, "not_found")
        if reference.source_connection_id == PRODUCT_SOURCE:
            if reference.record_type != "product" or reference.record_id != product_id:
                fail(404, "not_found")
            continue
        if reference.source_connection_id == CATALOG_SOURCE:
            if reference.record_type == "portfolio":
                await visible_portfolio(db, actor, reference.record_id, member)
            elif reference.record_type == "initiative":
                await initiative(db, actor, reference.record_id, member)
            else:
                fail(404, "not_found")
            continue
        if reference.source_connection_id not in allowed_work_sources(await scoped_project(db, actor, member, project_id), actor.org_id):
            fail(404, "not_found")
        from src.catalog import native_work

        verified = await native_work.authorize(actor, reference)
        if verified is None:
            fail(503, "dependency_unavailable")
        if not verified:
            fail(404, "not_found")


async def version(db: AsyncSession, change: CatalogChange):
    revision = change.relationship_revision if change.record_type == "portfolio_product" else change.native_record_revision
    if not revision or not str(revision).isdecimal() or int(revision) < 1:
        fail(404, "not_found")
    model = {
        "portfolio": PortfolioVersion,
        "portfolio_product": MembershipVersion,
        "initiative": InitiativeVersion,
        "contribution": ContributionVersion,
    }.get(change.record_type)
    if model is None:
        fail(404, "not_found")
    key = (
        (change.tenant_id, change.record_id, int(revision))
        if model is MembershipVersion
        else (change.tenant_id, CATALOG_SOURCE, change.record_id, int(revision))
    )
    row = await db.get(model, key)
    if row is None or row.recorded_at != change.recorded_at:
        fail(404, "not_found")
    return row


async def envelope(db, actor, member, change, product_id, project_id):
    row = await version(db, change)
    await authorize(db, actor, member, change, product_id, project_id, row)
    kind = change.record_type
    revision = str(change.relationship_revision if kind == "portfolio_product" else change.native_record_revision)
    subject = qualified(project_id, CATALOG_SOURCE, kind, change.record_id, revision, actor.org_id)
    if kind == "portfolio":
        snapshot = portfolio_view(row)
    elif kind == "portfolio_product":
        snapshot = membership_view(row)
    elif kind == "initiative":
        snapshot = initiative_view(row)
    else:
        snapshot = {
            "tenant_id": row.tenant_id,
            "source_connection_id": row.source_connection_id,
            "id": row.id,
            "revision": str(row.revision),
            "project_id": row.project_id,
            "recorded_at": wire_time(row.recorded_at),
            **({"supersedes_revision": str(row.supersedes_revision)} if row.supersedes_revision else {}),
            "data": {**row.data, "work_links": row.work_links},
        }
    event_time = wire_time(change.recorded_at)
    result = {
        "subject_ref": subject,
        "source_ref": qualified(project_id, CATALOG_SOURCE, "change", change.id, revision, actor.org_id),
        "source_revisions": [subject, *change.source_refs],
        "source_event_id": change.id,
        "source_event_time": event_time,
        "effective_at": wire_time(change.valid_from) if change.valid_from else event_time,
        "recorded_at": event_time,
        "record_type": "context_relationship" if kind in {"portfolio_product", "contribution"} else "context_record",
        "source_snapshot": snapshot,
        "mapping_version": change.mapping_version,
    }
    if kind in {"portfolio_product", "contribution"}:
        result["relationship_version"] = {
            "relationship_type": "portfolio_product" if kind == "portfolio_product" else "initiative_contribution",
            "relationship_id": change.record_id,
            "relationship_revision": revision,
            "source_connection_id": change.source_connection_id,
            "mapping_version": change.mapping_version,
            "recorded_at": event_time,
            "valid_from": wire_time(change.valid_from),
            **({"valid_to": wire_time(change.valid_to)} if change.valid_to else {}),
            "source_refs": change.source_refs,
        }
        if kind == "portfolio_product":
            result["relationship_version"].update(from_ref=snapshot["portfolio_ref"], to_ref=snapshot["product_ref"])
            result["source_revisions"].extend([snapshot["portfolio_ref"], snapshot["product_ref"]])
        else:
            result["relationship_version"].update(from_ref=row.data["initiative_ref"], to_ref=subject)
    return result


@router.get("/{change_id}/revision")
async def get_revision(
    change_id: str, product_id: str, project_id: str, db: AsyncSession = Depends(get_db), actor: TokenContext = Depends(get_current_user)
):
    member = await context(db, actor, product_id, project_id)
    change = await db.get(CatalogChange, (actor.org_id, change_id))
    if change is None:
        fail(404, "not_found")
    await envelope(db, actor, member, change, product_id, project_id)
    db.expire_all()
    member = await context(db, actor, product_id, project_id)
    change = await db.get(CatalogChange, (actor.org_id, change_id))
    if change is None:
        fail(404, "not_found")
    return await envelope(db, actor, member, change, product_id, project_id)


@router.get("")
async def list_changes(
    product_id: str,
    project_id: str,
    limit: int = Query(default=100, ge=1, le=500),
    cursor: str | None = None,
    db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    member = await context(db, actor, product_id, project_id)
    project = await scoped_project(db, actor, member, project_id)
    bindings = (
        await db.execute(
            select(ProductSourceBinding.id, ProductSourceBinding.generation, ProductSourceBinding.revision, ProductSourceBinding.status)
            .where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project_id,
                ProductSourceBinding.unlinked_at.is_(None),
            )
            .order_by(ProductSourceBinding.id)
        )
    ).all()
    digest = hashlib.sha256(
        json.dumps(
            [await scope_digest(db, actor, member, False), sorted(allowed_work_sources(project, actor.org_id)), list(map(tuple, bindings))],
            default=str,
        ).encode()
    ).hexdigest()
    route = f"changes:{project_id}:{product_id}"
    try:
        watermark, last = read_cursor(cursor, actor, route, limit, digest) if cursor else (utcnow(), "")
    except HTTPException:
        fail(409, "snapshot_invalidated")
    memberships = select(MembershipVersion.portfolio_id).where(
        MembershipVersion.tenant_id == actor.org_id,
        MembershipVersion.project_id == project_id,
        MembershipVersion.product_id == product_id,
        MembershipVersion.recorded_at <= watermark,
    )
    contributions = select(ContributionVersion.initiative_id).where(
        ContributionVersion.tenant_id == actor.org_id,
        ContributionVersion.project_id == project_id,
        ContributionVersion.product_id == product_id,
        ContributionVersion.recorded_at <= watermark,
    )
    eligible = or_(
        and_(
            CatalogChange.record_type == "portfolio_product",
            CatalogChange.record_id.in_(
                select(MembershipVersion.relationship_id).where(
                    MembershipVersion.tenant_id == actor.org_id,
                    MembershipVersion.project_id == project_id,
                    MembershipVersion.product_id == product_id,
                    MembershipVersion.recorded_at <= watermark,
                )
            ),
        ),
        and_(CatalogChange.record_type == "portfolio", CatalogChange.record_id.in_(memberships)),
        and_(
            CatalogChange.record_type == "contribution",
            CatalogChange.record_id.in_(
                select(ContributionVersion.id).where(
                    ContributionVersion.tenant_id == actor.org_id,
                    ContributionVersion.project_id == project_id,
                    ContributionVersion.product_id == product_id,
                    ContributionVersion.recorded_at <= watermark,
                )
            ),
        ),
        and_(CatalogChange.record_type == "initiative", CatalogChange.record_id.in_(contributions)),
    )
    query = (
        select(CatalogChange)
        .where(
            CatalogChange.tenant_id == actor.org_id,
            CatalogChange.recorded_at <= watermark,
            eligible,
        )
        .order_by(CatalogChange.recorded_at, CatalogChange.id)
        .limit(limit + 1)
    )
    if last:
        try:
            recorded, identifier = json.loads(last)
            previous = instant(datetime.fromisoformat(recorded))
        except (ValueError, TypeError):
            fail(409, "snapshot_invalidated")
        query = query.where(or_(CatalogChange.recorded_at > previous, and_(CatalogChange.recorded_at == previous, CatalogChange.id > identifier)))
    rows = (await db.scalars(query)).all()
    items = []
    for change in rows[:limit]:
        result = await envelope(db, actor, member, change, product_id, project_id)
        items.append(
            {"change_id": change.id, "subject_ref": result["subject_ref"], "record_type": change.record_type, "recorded_at": result["recorded_at"]}
        )
    more = len(rows) > limit
    result = {"items": items, "high_watermark": wire_time(watermark), "complete": not more, "next_cursor": None}
    if more:
        tail = rows[limit - 1]
        result["next_cursor"] = page_cursor(actor, route, limit, digest, watermark, json.dumps([wire_time(tail.recorded_at), tail.id]))
    db.expire_all()
    member = await context(db, actor, product_id, project_id)
    for item in items:
        change = await db.get(CatalogChange, (actor.org_id, item["change_id"]))
        if change is None:
            fail(404, "not_found")
        await envelope(db, actor, member, change, product_id, project_id)
    return result
