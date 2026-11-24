"""Product-authorized read of current structural relationships."""

from collections import defaultdict
from typing import Annotated
from uuid import UUID

from adp_platform_common.product_trace import trace_product_records
from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS
from fastapi import APIRouter, Depends, HTTPException, Request, Response
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import text

from src.agentauth.product_knowledge import authorize_product_structure
from src.auth.dependencies import get_current_user
from src.knowledge.product_access import require_product_access
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db
from src.shared.schemas.auth import TokenContext

router = APIRouter(prefix="/agent-context/products/{product_id}", tags=["product-context"])


class TraceRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    target: str = Field(min_length=1, max_length=512)
    destination: str | None = Field(default=None, min_length=1, max_length=512)
    source_filters: list[Annotated[str, Field(min_length=36, max_length=36)]] = Field(default_factory=list, max_length=50)
    max_depth: int = Field(default=3, ge=0, le=8)
    max_nodes: int = Field(default=200, ge=1, le=200)


def qualified_source(record_id, actor, product_id):
    parts = record_id.split(":", 3)
    if len(parts) != 4 or parts[0] != actor.org_id or parts[1] != product_id or not parts[3]:
        raise HTTPException(422, "Product trace requires a qualified target")
    try:
        if str(UUID(parts[2])) != parts[2]:
            raise ValueError
    except ValueError:
        raise HTTPException(422, "Product trace requires a qualified target") from None
    return parts[2]


async def trace_product(body, context_db, gateway_db, actor, product_id):
    qualified_source(body.target, actor, product_id)
    if body.destination is not None:
        qualified_source(body.destination, actor, product_id)
    sources = body.source_filters or [qualified_source(body.target, actor, product_id)]
    for source in sources:
        try:
            if str(UUID(source)) != source:
                raise ValueError
        except ValueError:
            raise HTTPException(422, "Product trace requires qualified source filters") from None
    return await assemble_trace(
        context_db,
        gateway_db,
        actor,
        product_id,
        body.target,
        source_filters=sorted(set(sources)),
        destination=body.destination,
        max_depth=body.max_depth,
        max_nodes=body.max_nodes,
    )


@router.post("/trace")
async def trace_product_endpoint(
    product_id: str,
    body: TraceRequest,
    request: Request,
    response: Response,
    context_db=Depends(get_agent_context_db),
    gateway_db=Depends(get_db),
    actor: TokenContext = Depends(get_current_user),
):
    try:
        if str(UUID(product_id)) != product_id:
            raise ValueError
    except ValueError:
        raise HTTPException(404, "Product not found") from None
    if actor.account_type != "human":
        raise HTTPException(404, "Product not found")
    response.headers["Cache-Control"] = "no-store"
    return await trace_product(body, context_db, gateway_db, actor, product_id)


STRUCTURE_ROWS = """SELECT p.id::text AS publication_id, p.asset_id::text AS asset_id,
            p.source_revision, r.record_id, r.kind, r.native_ref, r.payload,
            r.evidence_refs, r.origin, r.coverage, r.from_id, r.to_id, r.relation_type
            FROM understanding_publications p
            JOIN knowledge_assets asset ON asset.id=p.asset_id AND asset.tenant_id=p.tenant_id
                AND asset.product_id=p.product_id AND asset.ingestion_attempt_id=p.attempt_id
                AND asset.status IN ('complete','partial') AND asset.product_source IS NOT NULL
                AND (asset.product_source->>'binding_generation')::bigint=p.binding_generation
                AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
                AND (asset.metadata->'context_plan'->>'configuration_revision')::bigint=p.configuration_revision
            JOIN understanding_records r ON r.publication_id=p.id AND r.kind IN ('entity','edge')
            WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.state='current'
                AND p.producer='structure' AND p.asset_id=ANY(CAST(:assets AS uuid[]))"""


async def assemble_trace(context_db, gateway_db, actor, product_id, target, *, source_filters, destination=None, max_depth=3, max_nodes=200):
    await require_product_access(gateway_db, actor, product_id, lock=True)
    rows = await context_db.execute(
        text(STRUCTURE_ROWS + " ORDER BY p.asset_id, r.record_id LIMIT :record_limit FOR SHARE OF p, asset"),
        {"tenant": actor.org_id, "product": product_id, "assets": source_filters, "record_limit": MAX_UNDERSTANDING_RECORDS + 1},
    )
    fetched = list(rows.mappings())
    window_truncated = False
    if len(fetched) > MAX_UNDERSTANDING_RECORDS:
        from src.knowledge.product_trace_window import bounded_trace_rows

        fetched, window_truncated = await bounded_trace_rows(
            context_db,
            STRUCTURE_ROWS,
            {"tenant": actor.org_id, "product": product_id, "assets": source_filters},
            target,
            max_nodes=max_nodes,
            max_depth=max_depth,
        )
    grouped = defaultdict(list)
    for row in fetched[:MAX_UNDERSTANDING_RECORDS]:
        grouped[row["asset_id"]].append(row)
    publications = []
    admitted_assets = []
    for asset_id, records in grouped.items():
        try:
            await authorize_product_structure(context_db, gateway_db, tenant_id=actor.org_id, product_id=product_id, asset_id=asset_id)
        except HTTPException as denied:
            if denied.status_code == 404:
                continue
            raise
        revisions = {(record["publication_id"], record["source_revision"]) for record in records}
        if len(revisions) != 1:
            continue
        publication_id, source_revision = revisions.pop()
        publications.append(
            {
                "publication_id": publication_id,
                "source_revision": source_revision,
                "records": [
                    {
                        key: record[key]
                        for key in (
                            "record_id",
                            "kind",
                            "native_ref",
                            "payload",
                            "evidence_refs",
                            "origin",
                            "coverage",
                            "from_id",
                            "to_id",
                            "relation_type",
                        )
                    }
                    for record in records
                ],
            }
        )
        admitted_assets.append(asset_id)
    result = trace_product_records(publications, target, destination=destination, max_depth=max_depth, max_nodes=max_nodes)
    if window_truncated or len(fetched) > MAX_UNDERSTANDING_RECORDS:
        result["truncated"] = True
    await require_product_access(gateway_db, actor, product_id, lock=True)
    for asset_id in admitted_assets:
        await authorize_product_structure(context_db, gateway_db, tenant_id=actor.org_id, product_id=product_id, asset_id=asset_id)
    return result
