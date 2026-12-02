"""Read current, source-backed Product guide sections under current authority."""

import uuid

from fastapi import APIRouter, Depends, HTTPException, Query, Response
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from src.auth.dependencies import get_current_user
from src.knowledge.product_access import require_product_access
from src.knowledge.product_sources import current_grant
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}/guides", tags=["product-context"])


async def read_guides(context_db, gateway_db, actor, product_id, *, guide_id=None, source=None, role=None, objective=None, lock=False):
    await require_product_access(gateway_db, actor, product_id)
    filters = []
    parameters = {"tenant": actor.org_id, "product": product_id, "guide": guide_id}
    if source:
        filters.append("(asset.product_source->>'binding_id'=:source OR p.asset_id::text=:source)")
        parameters["source"] = source
    if role:
        filters.append("r.payload->>'role'=:role")
        parameters["role"] = role
    if objective:
        filters.append("r.payload->>'objective'=:objective")
        parameters["objective"] = objective
    query = """SELECT p.id::text AS guide_id, p.asset_id::text AS asset_id,
        p.source_revision, p.producer_version, p.configuration_revision, p.binding_generation,
        p.created_at AS indexed_at, asset.display_name, asset.source_ref,
        r.record_id, r.payload, r.evidence_refs, r.coverage, asset.product_source
        FROM understanding_publications p
        JOIN understanding_records r ON r.publication_id=p.id AND r.kind='item'
        JOIN knowledge_assets asset ON asset.id=p.asset_id AND asset.tenant_id=p.tenant_id
          AND asset.product_id=p.product_id AND asset.ingestion_attempt_id=p.attempt_id
          AND asset.status IN ('complete','partial')
          AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
        WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.producer='documentation'
          AND p.state='current' AND (CAST(:guide AS uuid) IS NULL OR p.id=CAST(:guide AS uuid))"""
    if filters:
        query += " AND " + " AND ".join(filters)
    guides = {}
    checked_bindings = {}
    section_count = 0
    truncated = False
    while True:
        cursor = " AND (p.id, r.record_id) > (CAST(:after_guide AS uuid), :after_record)" if "after_guide" in parameters else ""
        row_lock = " FOR SHARE OF p, asset" if lock else ""
        result = await context_db.execute(text(query + cursor + " ORDER BY p.id, r.record_id LIMIT 1001" + row_lock), parameters)
        rows = list(result.mappings())
        for row in rows:
            binding = row["product_source"]
            source_id = binding["binding_id"] if binding else row["asset_id"]
            if source and source not in (source_id, row["asset_id"]):
                continue
            if binding:
                if row["asset_id"] not in checked_bindings:
                    try:
                        current = await current_grant(gateway_db, actor.org_id, product_id, binding, lock=lock)
                        checked_bindings[row["asset_id"]] = current.binding.generation
                    except HTTPException:
                        checked_bindings[row["asset_id"]] = None
                if checked_bindings[row["asset_id"]] != row["binding_generation"]:
                    continue
            section = row["payload"]
            if not isinstance(section, dict) or (role and section.get("role") != role) or (objective and section.get("objective") != objective):
                continue
            if section_count == 1000:
                truncated = True
                break
            guide = guides.setdefault(
                row["guide_id"],
                {
                    "guide_id": row["guide_id"],
                    "source_id": source_id,
                    "asset_id": row["asset_id"],
                    "source_url": row.get("source_ref"),
                    "source_name": row.get("display_name") or row.get("source_ref") or "Repository",
                    "indexed_at": row["indexed_at"].isoformat() if row.get("indexed_at") else None,
                    "analyzed_revision": row["source_revision"],
                    "producer": "documentation",
                    "producer_version": row["producer_version"],
                    "configuration_revision": row["configuration_revision"],
                    "coverage": row["coverage"],
                    "sections": [],
                },
            )
            guide["sections"].append(
                {
                    **section,
                    "guide_id": row["guide_id"],
                    "record_id": row["record_id"],
                    "citations": row["evidence_refs"],
                    "coverage": row["coverage"],
                }
            )
            section_count += 1
        if truncated or len(rows) < 1001:
            break
        parameters.update(after_guide=rows[-1]["guide_id"], after_record=rows[-1]["record_id"])
    for guide in guides.values():
        guide["sections"].sort(key=lambda section: section["order"])
        if truncated:
            guide["coverage"] = {**guide["coverage"], "status": "partial", "truncated": True}
    return list(guides.values())


async def unavailable_guide_stages(context_db, gateway_db, actor, product_id, source):
    assets = await context_db.execute(
        text("""SELECT id::text AS asset_id,
        ingestion_attempt_id::text AS attempt_id, product_source,
        metadata->'context_plan'->>'binding_generation' AS generation
        FROM knowledge_assets WHERE tenant_id=:tenant AND product_id=:product
          AND status IN ('complete','partial')
          AND metadata->'context_plan'->'configuration'->'capabilities'->>'documentation'='true'
        LIMIT 1000"""),
        {"tenant": actor.org_id, "product": product_id},
    )
    stage_ids = {}
    for asset in assets.mappings():
        binding = asset["product_source"]
        source_id = binding["binding_id"] if binding else asset["asset_id"]
        if source and source not in (source_id, asset["asset_id"]):
            continue
        if binding:
            try:
                current = await current_grant(gateway_db, actor.org_id, product_id, binding, lock=False)
            except HTTPException:
                continue
            if str(current.binding.generation) != asset["generation"]:
                continue
        run_id = uuid.uuid5(uuid.UUID(asset["attempt_id"]), asset["asset_id"])
        for stage, name in (("deepwiki", "documentation"), ("graphrag", "optional_map")):
            stage_ids[uuid.uuid5(run_id, stage)] = name
    if not stage_ids:
        return []
    failed = await context_db.execute(
        text("""SELECT id::text AS stage_id FROM index_run_stages
        WHERE id = ANY(CAST(:stage_ids AS uuid[])) AND status='failed'"""),
        {"stage_ids": list(stage_ids)},
    )
    return sorted({stage_ids[uuid.UUID(row["stage_id"])] for row in failed.mappings()})


@router.get("")
async def list_guides(
    product_id: str,
    response: Response,
    source: str | None = Query(None, max_length=128),
    role: str | None = Query(None, max_length=128),
    objective: str | None = Query(None, max_length=128),
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    guides = await read_guides(context_db, gateway_db, actor, product_id, source=source, role=role, objective=objective)
    unavailable = await unavailable_guide_stages(context_db, gateway_db, actor, product_id, source)
    if unavailable:
        for guide in guides:
            guide["coverage"] = {**guide["coverage"], "status": "partial", "unavailable_stages": unavailable}
        return {"guides": guides, "coverage": {"status": "partial", "unavailable_stages": unavailable}}
    return {"guides": guides}


@router.get("/{guide_id}")
async def get_guide(
    product_id: str,
    guide_id: str,
    response: Response,
    source: str | None = Query(None, max_length=128),
    role: str | None = Query(None, max_length=128),
    objective: str | None = Query(None, max_length=128),
    context_db: AsyncSession = Depends(get_agent_context_db),
    gateway_db: AsyncSession = Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    try:
        identifier = str(uuid.UUID(guide_id))
    except ValueError:
        raise HTTPException(404, "Guide not found") from None
    guides = await read_guides(context_db, gateway_db, actor, product_id, guide_id=identifier, source=source, role=role, objective=objective)
    if not guides:
        raise HTTPException(404, "Guide not found")
    unavailable = await unavailable_guide_stages(context_db, gateway_db, actor, product_id, guides[0]["source_id"])
    if unavailable:
        guides[0]["coverage"] = {**guides[0]["coverage"], "status": "partial", "unavailable_stages": unavailable}
    return guides[0]
