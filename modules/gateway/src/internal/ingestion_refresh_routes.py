"""The named Kubernetes scheduler may requeue registered assets, never invent scope."""

import asyncio
import hashlib
import json
import os
from datetime import timedelta
from functools import lru_cache
from uuid import UUID, uuid5

import jwt
from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, ConfigDict
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from src.knowledge.dispatch import dispatch_ingestion
from src.knowledge.refresh_state import reconcile_expired
from src.products.models import Product, ProductOperation, ProductProjectBinding
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.models.base import utcnow

router = APIRouter(prefix="/internal/v1/knowledge-assets", tags=["ingestion-refresh"])


@lru_cache(maxsize=2)
def _keys(issuer):
    return jwt.PyJWKClient(issuer + "/keys", timeout=10)


async def verify_refresh_identity(authorization: str | None = Header(default=None)):
    issuer = os.environ.get("INGESTION_REFRESH_ISSUER", "").rstrip("/")
    subject = os.environ.get("INGESTION_REFRESH_SUBJECT", "")
    if not issuer.startswith("https://") or not subject:
        raise HTTPException(503, "Ingestion scheduler identity is not configured")
    if not authorization or not authorization.startswith("Bearer ") or len(authorization) > 16384:
        raise HTTPException(403, "Ingestion scheduler identity required")
    token = authorization[7:]
    try:
        key = await asyncio.to_thread(_keys(issuer).get_signing_key_from_jwt, token)
        claims = jwt.decode(
            token,
            key.key,
            algorithms=["RS256"],
            audience="adp-ingestion-refresh",
            issuer=issuer,
            options={"require": ["exp", "iat", "sub", "aud", "iss"]},
        )
        if claims["sub"] != subject:
            raise ValueError()
    except (jwt.PyJWTError, ValueError):
        raise HTTPException(403, "Ingestion scheduler identity required") from None


class RefreshRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    after: UUID | None = None


async def mark_source_incomplete(db, run_id, reason):
    await db.execute(
        text("""INSERT INTO index_runs (id,status,started_at,completed_at,error)
        VALUES (CAST(:run AS uuid),'incomplete',NOW(),NOW(),:reason)
        ON CONFLICT (id) DO NOTHING"""),
        {"run": run_id, "reason": reason},
    )


async def schedule_index_requests(db, gateway_db):
    from adp_platform_common.understanding import IndexRequest

    from src.knowledge.capability_configuration import load
    from src.knowledge.index_request_routes import require_project, require_sources

    if not await gateway_db.scalar(text("SELECT to_regclass('product_operations') IS NOT NULL")):
        return 0
    operations = (
        await gateway_db.scalars(
            select(ProductOperation)
            .where(
                ProductOperation.operation == "indexProductContext",
                ProductOperation.state.in_(("queued", "running")),
                (ProductOperation.state == "queued") | (ProductOperation.retry_at <= text("NOW()")),
            )
            .order_by(ProductOperation.created_at)
            .limit(25)
            .with_for_update(skip_locked=True)
        )
    ).all()
    queued = 0
    for operation in operations:
        if operation.retry_at and operation.retry_at <= utcnow():
            await reconcile_expired(db, operation)
            await db.commit()
            continue
        if operation.state == "running":
            continue
        request = IndexRequest.model_validate(operation.request)
        try:
            await require_project(gateway_db, operation.tenant_id, operation.product_id, request.project_id)
            revision, configuration = await load(db, operation.tenant_id, operation.product_id)
            if revision != request.configuration_revision:
                raise HTTPException(409, detail={"code": "configuration_revision_changed"})
        except HTTPException:
            operation.state = "failed"
            continue
        eligible = False
        pending = False
        for source in request.sources:
            run_id = operation.receipt["run_ids"][source.source_id]
            try:
                assets = await require_sources(
                    db,
                    gateway_db,
                    operation.tenant_id,
                    operation.product_id,
                    request.project_id,
                    [source],
                    configuration,
                )
                asset_id = assets[source.source_id]
                if str(uuid5(uuid5(UUID(operation.id), source.source_id), asset_id)) != run_id:
                    raise HTTPException(409, detail={"code": "source_configuration_changed"})
            except HTTPException:
                await mark_source_incomplete(db, run_id, "Product Context source is no longer authorized")
                continue
            row = (
                (
                    await db.execute(
                        text("""SELECT id, asset_type, source_ref, tenant_id, owner_sub,
                product_id, installation_id, status, refresh_enabled, metadata
                FROM knowledge_assets WHERE id=CAST(:asset AS uuid) AND tenant_id=:tenant
                AND product_id=:product FOR UPDATE"""),
                        {
                            "asset": asset_id,
                            "tenant": operation.tenant_id,
                            "product": operation.product_id,
                        },
                    )
                )
                .mappings()
                .first()
            )
            if row is None or row["status"] == "removed" or row["refresh_enabled"] is False:
                await mark_source_incomplete(db, run_id, "Product Context source is removed or refresh disabled")
                continue
            eligible = True
            attempt_id = str(uuid5(UUID(operation.id), source.source_id))
            prior = (row["metadata"] or {}).get("context_plan") or {}
            if await db.scalar(text("SELECT EXISTS (SELECT 1 FROM index_runs WHERE id=CAST(:run AS uuid))"), {"run": run_id}):
                continue
            if row["status"] in ("queued", "registered", "indexing", "complete", "partial") and prior.get("attempt_id") == attempt_id:
                continue
            reserved = await db.execute(
                text("""UPDATE knowledge_assets SET status='registered',
                ingestion_attempt_id=NULL,callback_grant_sha256=NULL,updated_at=NOW()
                WHERE id=CAST(:asset AS uuid) AND status IN ('complete','partial','failed','indexed')
                AND refresh_enabled IS DISTINCT FROM false RETURNING id"""),
                {"asset": asset_id},
            )
            if reserved.first() is None:
                pending = True
                continue
            plan = {
                "operation_id": operation.id,
                "source_id": source.source_id,
                "source_revision": source.native_revision,
                "binding_generation": source.binding_generation,
                "configuration_revision": revision,
                "configuration": configuration.model_dump(mode="json"),
                "run_id": operation.receipt["run_ids"][source.source_id],
            }
            ok = await dispatch_ingestion(
                asset_id,
                row["asset_type"],
                row["source_ref"],
                row["tenant_id"],
                row["owner_sub"],
                None,
                db,
                product_id=row["product_id"],
                installation_id=row["installation_id"],
                context_plan=plan,
                context_attempt_id=attempt_id,
            )
            if not ok:
                await gateway_db.commit()
                raise HTTPException(503, "Product Context dispatch failed; attempt retained for recovery")
            queued += 1
        operation.state = "queued" if pending else "running" if eligible else "failed"
    await gateway_db.commit()
    return queued


async def plan_periodic_refresh(db, gateway_db, row):
    from adp_platform_common.understanding import IndexRequest

    from src.knowledge.capability_configuration import load
    from src.knowledge.index_request_routes import new_index_operation, operation_query, require_project, require_sources
    from src.knowledge.product_sources import current_grant, indexing_revision

    if not row["product_id"] or not await db.scalar(text("SELECT to_regclass('product_context_configurations') IS NOT NULL")):
        return False
    revision, configuration = await load(db, row["tenant_id"], row["product_id"])
    if revision == 0:
        return False
    source = next(
        (
            choice
            for choice in configuration.sources
            if (choice.kind == "asset" and choice.id == str(row["id"]))
            or (choice.kind == "binding" and choice.id == (row["product_source"] or {}).get("binding_id"))
        ),
        None,
    )
    if (row["product_source"] or {}).get("profile_managed"):
        if (
            not configuration.profile_sources.enabled
            or (row["product_source"] or {}).get("binding_id") in configuration.profile_sources.excluded_binding_ids
        ):
            return True
        # Search-only profile sources keep their ordinary refresh behavior.
        # A configured or previously indexed Context source must retain its
        # native plan: a legacy embedding refresh would replace the attempt
        # and make its current guides and structure unreadable.
        if source is None and not (row["metadata"] or {}).get("context_plan"):
            return False
    if source is None or not configuration.refresh.enabled:
        return True
    if row["updated_at"] > utcnow() - timedelta(minutes=configuration.refresh.interval_minutes):
        return True
    product = await gateway_db.scalar(
        select(Product).where(
            Product.tenant_id == row["tenant_id"], Product.id == row["product_id"], Product.archived_at.is_(None), Product.team_id.is_not(None)
        )
    )
    if product is None:
        raise HTTPException(409, "Product Context is no longer available for ingestion")
    if row["product_source"]:
        grant = await current_grant(gateway_db, row["tenant_id"], row["product_id"], row["product_source"])
        project_id = grant.project.id
        generation = grant.binding.generation
        source_revision = await indexing_revision(grant)
    else:
        project_id = await gateway_db.scalar(
            select(ProductProjectBinding.project_id)
            .where(
                ProductProjectBinding.tenant_id == row["tenant_id"],
                ProductProjectBinding.product_id == row["product_id"],
                ProductProjectBinding.valid_to.is_(None),
            )
            .order_by(ProductProjectBinding.project_id)
            .limit(1)
        )
        generation = 1
        source_revision = row["source_object_version"] or (row["metadata"] or {}).get("source_revision")
    await require_project(gateway_db, row["tenant_id"], row["product_id"], project_id)
    if not source_revision:
        raise HTTPException(409, "Product Context source revision is unavailable")
    frozen_request = {
        "project_id": project_id,
        "profile_revision": str(product.revision),
        "configuration_revision": revision,
        "sources": [{"source_id": source.id, "binding_generation": generation, "native_revision": source_revision}],
    }
    key = hashlib.sha256(
        json.dumps(
            {"asset_id": str(row["id"]), "updated_at": row["updated_at"].isoformat(), "source_kind": source.kind, **frozen_request},
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    request = IndexRequest(**frozen_request, idempotency_key=key)
    assets = await require_sources(db, gateway_db, row["tenant_id"], row["product_id"], project_id, request.sources, configuration)
    operation = new_index_operation(row["tenant_id"], row["product_id"], "ingestion-refresh", request, assets)
    if await gateway_db.scalar(operation_query(operation.tenant_id, operation.actor_id, operation.key_hash)) is None:
        gateway_db.add(operation)
        await gateway_db.flush()
    return True


@router.post("/refresh", dependencies=[Depends(verify_refresh_identity)])
async def refresh_registered(body: RefreshRequest, db: AsyncSession = Depends(get_agent_context_db), gateway_db: AsyncSession = Depends(get_db)):
    # No body-controlled source, identity, installation, role or output prefix.
    from src.knowledge.profile_source_sync import reconcile_enabled_products

    if body.after is None:
        await reconcile_enabled_products(db, gateway_db)
    index_queued = await schedule_index_requests(db, gateway_db)
    rows = (
        (
            await db.execute(
                text("""SELECT id,asset_type,source_ref,tenant_id,owner_sub,
        project_id,product_id,installation_id,updated_at,metadata,
        to_jsonb(knowledge_assets)->>'source_object_version' AS source_object_version,
        to_jsonb(knowledge_assets)->'product_source' AS product_source FROM knowledge_assets
        WHERE status IN ('complete','partial') AND asset_type IN ('repo','url','doc')
          AND (CAST(:after AS text) IS NULL OR id::text > CAST(:after AS text))
          AND updated_at < NOW() - INTERVAL '20 hours'
          AND (to_jsonb(knowledge_assets)->>'refresh_enabled') IS DISTINCT FROM 'false'
        ORDER BY id::text LIMIT 100 FOR UPDATE SKIP LOCKED"""),
                {"after": str(body.after) if body.after else None},
            )
        )
        .mappings()
        .all()
    )
    queued = 0
    blocked = 0
    for row in rows:
        from src.knowledge import product_storage

        if row.get("product_id") and product_storage.configured():
            try:
                await product_storage.require_service_product(gateway_db, row["tenant_id"], row["product_id"])
            except HTTPException:
                await db.execute(
                    text("UPDATE knowledge_assets SET refresh_error=:error WHERE id=:id"),
                    {"id": row["id"], "error": "Product Context is no longer available for ingestion"},
                )
                blocked += 1
                continue
        if row.get("product_source"):
            from src.knowledge.product_sources import current_grant
            from src.knowledge.routes import _require_scoped_imports

            try:
                _require_scoped_imports()
                await current_grant(gateway_db, row["tenant_id"], row["product_id"], row["product_source"])
            except HTTPException as exc:
                message = exc.detail.get("message", "Product source refresh unavailable") if isinstance(exc.detail, dict) else str(exc.detail)
                await db.execute(text("UPDATE knowledge_assets SET refresh_error=:error WHERE id=:id"), {"id": row["id"], "error": message})
                blocked += 1
                continue
        try:
            if await plan_periodic_refresh(db, gateway_db, row):
                continue
        except HTTPException as exc:
            await db.execute(text("UPDATE knowledge_assets SET refresh_error=:error WHERE id=:id"), {"id": row["id"], "error": str(exc.detail)})
            blocked += 1
            continue
        reserved = await db.execute(
            text("""UPDATE knowledge_assets SET status='registered',
            ingestion_attempt_id=NULL,callback_grant_sha256=NULL,updated_at=NOW() WHERE id=:id
            AND status IN ('complete','partial') AND updated_at < NOW() - INTERVAL '20 hours'
            AND (to_jsonb(knowledge_assets)->>'refresh_enabled') IS DISTINCT FROM 'false'
            RETURNING id"""),
            {"id": row["id"]},
        )
        if reserved.first() is None:
            continue
        ok = await dispatch_ingestion(
            str(row["id"]),
            row["asset_type"],
            row["source_ref"],
            row["tenant_id"],
            row["owner_sub"],
            str(row["project_id"]) if row["project_id"] else None,
            db,
            product_id=row["product_id"],
            installation_id=row["installation_id"],
        )
        if not ok:
            # dispatch retains an uncertain attempt rather than replaying it.
            await db.commit()
            raise HTTPException(503, "Registered ingestion dispatch failed")
        queued += 1
    await db.commit()
    await gateway_db.commit()
    index_queued += await schedule_index_requests(db, gateway_db)
    await db.commit()
    return {"queued": queued + index_queued, "blocked": blocked, "after": str(rows[-1]["id"]) if len(rows) == 100 else None}
