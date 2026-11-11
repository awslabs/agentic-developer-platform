"""Versioned Product indexing admission and independently authorized readback."""

import hashlib
import json
import re
import uuid
from datetime import timedelta

from adp_platform_common.understanding import IndexReceipt, IndexRequest
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge.capability_configuration import load
from src.knowledge.product_access import require_product_access
from src.knowledge.product_sources import current_grant
from src.products.models import ProductOperation, ProductProjectBinding, Project
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.models.base import utcnow
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}/index-requests", tags=["product-context"])
KEY_PATTERN = re.compile(r"^[A-Za-z0-9_-]{16,128}$")


def operation_query(tenant_id, actor_id, key_hash):
    return select(ProductOperation).where(
        ProductOperation.tenant_id == tenant_id,
        ProductOperation.actor_id == actor_id,
        ProductOperation.operation == "indexProductContext",
        ProductOperation.key_hash == key_hash,
    )


def receipt_for(operation):
    return IndexReceipt.model_validate(operation.receipt).model_dump(mode="json")


def new_index_operation(tenant_id, product_id, actor_id, body, assets):
    operation_id = str(uuid.uuid4())
    document = body.model_dump(mode="json")
    receipt = IndexReceipt(
        operation_id=operation_id,
        project_id=body.project_id,
        profile_revision=body.profile_revision,
        sources=body.sources,
        configuration_revision=body.configuration_revision,
        run_ids={
            source.source_id: str(uuid.uuid5(uuid.uuid5(uuid.UUID(operation_id), source.source_id), assets[source.source_id]))
            for source in body.sources
        },
        state="queued",
        status_url=f"/agent-context/products/{product_id}/index-requests/{operation_id}",
    ).model_dump(mode="json")
    return ProductOperation(
        id=operation_id,
        tenant_id=tenant_id,
        actor_id=actor_id,
        operation="indexProductContext",
        key_hash=hashlib.sha256(body.idempotency_key.encode()).hexdigest(),
        request_hash=hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        request=document,
        receipt=receipt,
        product_id=product_id,
        project_id=body.project_id,
        state="queued",
        retry_at=utcnow() + timedelta(minutes=85),
        expires_at=utcnow() + timedelta(days=1),
    )


async def require_project(gateway_db, tenant_id, product_id, project_id):
    active = await gateway_db.scalar(
        select(Project.id)
        .join(
            ProductProjectBinding,
            (ProductProjectBinding.tenant_id == Project.tenant_id) & (ProductProjectBinding.project_id == Project.id),
        )
        .where(
            Project.tenant_id == tenant_id,
            Project.id == project_id,
            Project.archived_at.is_(None),
            ProductProjectBinding.product_id == product_id,
            ProductProjectBinding.valid_to.is_(None),
        )
    )
    if active is None:
        raise HTTPException(404, detail={"code": "not_found"})


async def require_sources(context_db, gateway_db, tenant_id, product_id, project_id, sources, configuration):
    configured = {source.id: source.kind for source in configuration.sources}
    assets = {}
    if len({source.source_id for source in sources}) != len(sources) or len(sources) > 250:
        raise HTTPException(422, detail={"code": "invalid_sources"})
    for source in sources:
        kind = configured.get(source.source_id)
        if kind is None:
            raise HTTPException(409, detail={"code": "source_configuration_changed"})
        query = """SELECT id, status, product_source, source_object_version, metadata
            FROM knowledge_assets WHERE tenant_id=:tenant AND product_id=:product
            AND status!='removed' AND """
        if kind == "binding":
            query += "product_source->>'binding_id'=:source"
        else:
            query += "id=CAST(:source AS uuid)"
        row = (
            (
                await context_db.execute(
                    text(query),
                    {
                        "tenant": tenant_id,
                        "product": product_id,
                        "source": source.source_id,
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            raise HTTPException(409, detail={"code": "source_unavailable"})
        if row["product_source"]:
            binding = await current_grant(gateway_db, tenant_id, product_id, row["product_source"])
            if binding.project.id != project_id:
                raise HTTPException(404, detail={"code": "not_found"})
            generation = binding.binding.generation
            revision = (binding.binding.observed or {}).get("source_revision")
        else:
            if kind == "binding":
                raise HTTPException(409, detail={"code": "source_unavailable"})
            generation = 1
            revision = row["source_object_version"] or (row["metadata"] or {}).get("source_revision")
        if generation != source.binding_generation or not revision or revision != source.native_revision:
            raise HTTPException(409, detail={"code": "source_revision_changed"})
        assets[source.source_id] = str(row["id"])
    return assets


@router.post("", status_code=202)
async def create_index_request(
    product_id: str,
    body: IndexRequest,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    access = await require_product_access(gateway_db, actor, product_id, write=True, lock=True)
    document = body.model_dump(mode="json")
    digest = hashlib.sha256(json.dumps(document, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    if not KEY_PATTERN.fullmatch(body.idempotency_key):
        raise HTTPException(422, detail={"code": "invalid_idempotency_key"})
    key_hash = hashlib.sha256(body.idempotency_key.encode()).hexdigest()
    query = operation_query(actor.org_id, access.member_id, key_hash)

    def replay(operation):
        if operation.product_id != product_id or operation.request_hash != digest:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        return receipt_for(operation)

    previous = await gateway_db.scalar(query)
    if previous is not None:
        response.headers["Cache-Control"] = "no-store"
        return replay(previous)

    if body.profile_revision not in (str(access.product.revision), f"r{access.product.revision}"):
        raise HTTPException(409, detail={"code": "profile_revision_changed"})
    await require_project(gateway_db, actor.org_id, product_id, body.project_id)
    revision, configuration = await load(context_db, actor.org_id, product_id)
    if revision != body.configuration_revision:
        raise HTTPException(409, detail={"code": "configuration_revision_changed"})
    assets = await require_sources(context_db, gateway_db, actor.org_id, product_id, body.project_id, body.sources, configuration)

    operation = new_index_operation(actor.org_id, product_id, access.member_id, body, assets)
    receipt = operation.receipt
    gateway_db.add(operation)
    try:
        await gateway_db.commit()
    except IntegrityError:
        await gateway_db.rollback()
        previous = await gateway_db.scalar(query)
        if previous is None:
            raise
        receipt = replay(previous)
    response.headers["Cache-Control"] = "no-store"
    response.headers["Location"] = receipt["status_url"]
    return receipt


@router.get("/{operation_id}")
async def get_index_request(
    product_id: str,
    operation_id: str,
    response: Response,
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    await require_product_access(gateway_db, actor, product_id)
    operation = await gateway_db.scalar(
        select(ProductOperation).where(
            ProductOperation.tenant_id == actor.org_id,
            ProductOperation.product_id == product_id,
            ProductOperation.id == operation_id,
            ProductOperation.operation == "indexProductContext",
        )
    )
    if operation is None:
        raise HTTPException(404, detail={"code": "not_found"})
    receipt = receipt_for(operation)
    await require_project(gateway_db, actor.org_id, product_id, receipt["project_id"])
    rows = (
        await context_db.execute(
            text("""SELECT id, status FROM index_runs
        WHERE id = ANY(CAST(:ids AS uuid[]))"""),
            {"ids": list(receipt["run_ids"].values())},
        )
    ).all()
    states = {str(row.id): row.status for row in rows}
    receipt["source_states"] = {source: states.get(run_id, "queued") for source, run_id in receipt["run_ids"].items()}
    if operation.state in {"failed", "partial"}:
        receipt["source_states"] = {source: "failed" if state == "queued" else state for source, state in receipt["source_states"].items()}
    current = set(receipt["source_states"].values())
    receipt["state"] = (
        "complete"
        if current == {"complete"}
        else "failed"
        if current <= {"failed", "incomplete"}
        else "partial"
        if current & {"failed", "partial", "incomplete"}
        else "running"
        if "running" in current
        else "queued"
    )
    receipt["deadline_at"] = operation.retry_at.isoformat() if operation.retry_at else None
    response.headers["Cache-Control"] = "no-store"
    return receipt
