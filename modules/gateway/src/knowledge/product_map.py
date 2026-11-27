"""Bounded architecture view of current, source-qualified Product publications."""

from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS
from fastapi import APIRouter, Depends, HTTPException, Response
from sqlalchemy import text

from src.auth.dependencies import get_current_user
from src.knowledge.architecture_inventory import inventory_window, validate_directory
from src.knowledge.product_access import require_product_access
from src.knowledge.product_sources import current_grant
from src.shared.database import get_db
from src.shared.database_agent_context import get_agent_context_db

router = APIRouter(prefix="/agent-context/products/{product_id}", tags=["product-context"])


def group_map(product_id, sources, *, max_nodes=200):
    """Project only admitted entity/edge records; never join on display names."""
    groups, components, edges, omissions, revisions = [], [], [], [], set()
    truncated = False
    for source in sorted(sources, key=lambda entry: entry["asset_id"]):
        asset_id = source["asset_id"]
        records = sorted(source["records"], key=lambda row: row["record_id"])
        truncated = truncated or source.get("truncated", False)
        qualified = {
            row["record_id"]: f"{asset_id}:{row['record_id']}"
            for row in records
            if row["kind"] == "entity" and row["payload"].get("type") in {"file", "symbol"}
        }
        group_id = f"repository:{asset_id}"
        groups.append(
            {
                "id": group_id,
                "source_id": asset_id,
                "name": source["name"],
                "analyzed_revision": source["source_revision"],
                "publication_id": source["publication_id"],
                "indexed_at": source.get("indexed_at"),
                **({"source_url": source["source_ref"]} if source.get("source_ref") else {}),
            }
        )
        revisions.add(source["source_revision"])
        for row in records:
            if row["record_id"] not in qualified:
                continue
            if len(components) >= max_nodes:
                truncated = True
                continue
            payload = row["payload"]
            label = payload.get("name") or payload.get("file")
            components.append(
                {
                    "id": qualified[row["record_id"]],
                    "group_id": group_id,
                    "source_id": asset_id,
                    "record_id": row["record_id"],
                    "type": payload["type"],
                    "name": label,
                    "file": payload.get("file"),
                    "line": payload.get("line"),
                    "responsibility": f"Defines {label} in {payload.get('file')}" if payload["type"] == "symbol" else f"Source file {label}",
                    "analyzed_revision": source["source_revision"],
                    "origin": row["origin"],
                    "coverage": row["coverage"],
                    "native_ref": row["native_ref"],
                    "evidence_refs": row["evidence_refs"],
                }
            )
        selected = {component["id"] for component in components}
        for row in records:
            if (
                row["kind"] != "edge"
                or row["relation_type"] != "calls"
                or qualified.get(row["from_id"]) not in selected
                or qualified.get(row["to_id"]) not in selected
            ):
                continue
            if len(edges) >= 200:
                truncated = True
                continue
            edges.append(
                {
                    "id": f"{asset_id}:{row['record_id']}",
                    "from_id": qualified[row["from_id"]],
                    "to_id": qualified[row["to_id"]],
                    "relation_type": "calls",
                    "source_id": asset_id,
                    "evidence_refs": row["evidence_refs"],
                    "analyzed_revision": source["source_revision"],
                }
            )
        if source.get("coverage", {}).get("status") != "complete":
            omissions.append("source_partial")
    if len(revisions) > 1:
        omissions.append("mixed_revisions")
    if any(row["coverage"].get("dynamic_calls") == "unknown" for source in sources for row in source["records"]):
        omissions.append("dynamic_calls_unknown")
    if not sources:
        omissions.append("no_current_publications")
    if truncated:
        omissions.append("truncated")
    return {
        "schema_version": 1,
        "product_id": product_id,
        "groups": groups,
        "components": components,
        "edges": edges,
        "coverage": {
            "status": "partial" if omissions else "complete",
            "omissions": sorted(set(omissions)),
            "source_count": len(sources),
            "analyzed_revisions": sorted(revisions),
            "max_nodes": max_nodes,
            "truncated": truncated,
        },
    }


MAP_SCOPE_FROM = """FROM understanding_publications AS p
            JOIN knowledge_assets AS asset ON asset.id=p.asset_id AND asset.tenant_id=p.tenant_id
              AND asset.product_id=p.product_id AND asset.ingestion_attempt_id=p.attempt_id
              AND asset.status IN ('complete', 'partial') AND asset.product_source IS NOT NULL
              AND (asset.product_source->>'binding_generation')::bigint=p.binding_generation
              AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
              AND (asset.metadata->'context_plan'->>'configuration_revision')::bigint=p.configuration_revision
"""
MAP_SCOPE_WHERE = """WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.asset_id=CAST(:asset AS uuid)
              AND p.state='current' AND p.producer='structure'"""

MAP_ROWS = (
    """SELECT p.id::text AS publication_id, p.source_revision, p.created_at AS indexed_at,
            p.artifact_manifest, r.record_id, r.kind, r.native_ref, r.payload, r.evidence_refs,
            r.origin, r.coverage, r.from_id, r.to_id, r.relation_type
"""
    + MAP_SCOPE_FROM
    + " JOIN understanding_records AS r ON r.publication_id=p.id "
    + MAP_SCOPE_WHERE
    + " AND r.kind!='annotation'"
)


async def map_record_window(db, scope, max_nodes, directory=None):
    # Resolve the current, authorized publication before touching its records.
    # A fixed publication ID lets PostgreSQL use the ordered map index rather
    # than sorting the entire graph across an otherwise unbounded join.
    publications = list(
        (
            await db.execute(
                text("SELECT p.id::text AS publication_id " + MAP_SCOPE_FROM + MAP_SCOPE_WHERE + " LIMIT 2"),
                scope,
            )
        )
        .mappings()
        .all()
    )
    if not publications:
        return [], False
    if len(publications) != 1:
        return [], True
    scope = {**scope, "publication": publications[0]["publication_id"]}
    directory_filter = ""
    if directory:
        scope = {**scope, "directory_prefix": directory + "/"}
        directory_filter = " AND starts_with(r.payload->>'file',:directory_prefix) "
    rows = list(
        (
            await db.execute(
                text(
                    MAP_ROWS
                    + directory_filter
                    + """
        AND p.id=CAST(:publication AS uuid)
        ORDER BY (r.kind='edge' AND r.relation_type='calls') DESC NULLS LAST,
          CASE WHEN r.payload->>'type'='file' THEN 0 ELSE 1 END,
          r.payload->>'file', r.record_id LIMIT :record_limit"""
                ),
                {**scope, "record_limit": MAX_UNDERSTANDING_RECORDS + 1},
            )
        )
        .mappings()
        .all()
    )
    window_truncated = len(rows) > MAX_UNDERSTANDING_RECORDS or sum(row["kind"] == "entity" for row in rows) > max_nodes
    if not directory and not window_truncated:
        return rows, False
    if len({row["publication_id"] for row in rows}) != 1:
        return [], True
    # A large file inventory must not crowd every call out of the diagram.
    # Keep a bounded connected sample, with every endpoint still read through
    # the original Product/current-publication predicate.
    all_calls = [row for row in rows if row["kind"] == "edge" and row["relation_type"] == "calls"]
    calls = all_calls[: max(1, max_nodes // 2)]
    if not calls:
        return rows[:MAX_UNDERSTANDING_RECORDS], window_truncated
    ids = sorted({row[key] for row in calls for key in ("from_id", "to_id")})[:max_nodes]
    nodes = list(
        (
            await db.execute(
                text(
                    MAP_ROWS
                    + """
        AND p.id=CAST(:publication AS uuid) AND r.kind='entity'
        AND r.record_id=ANY(CAST(:ids AS text[])) ORDER BY r.record_id"""
                ),
                {**scope, "publication": rows[0]["publication_id"], "ids": ids},
            )
        )
        .mappings()
        .all()
    )
    selected = {row["record_id"] for row in nodes}
    files = []
    if directory and len(nodes) < max_nodes:
        files = list(
            (
                await db.execute(
                    text(
                        MAP_ROWS
                        + """ AND p.id=CAST(:publication AS uuid)
            AND r.kind='entity' AND r.payload->>'type'='file'
            AND r.payload->>'file'=ANY(CAST(:files AS text[])) ORDER BY r.record_id LIMIT :file_limit"""
                    ),
                    {
                        **scope,
                        "files": sorted({row["payload"].get("file") for row in nodes if row["payload"].get("file")}),
                        "file_limit": max_nodes - len(nodes),
                    },
                )
            )
            .mappings()
            .all()
        )
    files = [row for row in files if row["record_id"] not in selected]
    return [*files, *nodes, *[row for row in calls if row["from_id"] in selected and row["to_id"] in selected]], window_truncated or len(
        all_calls
    ) > len(calls)


async def read_product_map(context_db, gateway_db, actor, product_id, *, max_nodes=200, overview=False, directory="", source_id=None):
    if type(max_nodes) is not int or not 1 <= max_nodes <= 200:
        raise HTTPException(422, "Invalid map bounds")
    validate_directory(directory)
    await require_product_access(gateway_db, actor, product_id, lock=True)
    candidates = (
        (
            await context_db.execute(
                text("""SELECT id::text AS asset_id, product_source, metadata, status, display_name, source_ref
        FROM knowledge_assets WHERE tenant_id=:tenant AND product_id=:product
        AND status!='removed' AND product_source IS NOT NULL
        ORDER BY id LIMIT 51"""),
                {"tenant": actor.org_id, "product": product_id},
            )
        )
        .mappings()
        .all()
    )
    sources = []
    omitted = 0
    for candidate in candidates[:50]:
        if source_id is not None and candidate["asset_id"] != source_id:
            continue
        try:
            grant = await current_grant(gateway_db, actor.org_id, product_id, candidate["product_source"], lock=True)
        except HTTPException:
            omitted += 1
            continue
        if candidate["status"] not in {"complete", "partial"}:
            omitted += 1
            continue
        plan = (candidate["metadata"] or {}).get("context_plan") or {}
        if plan.get("binding_generation") != grant.binding.generation or plan.get("source_revision") != (grant.binding.observed or {}).get(
            "source_revision"
        ):
            omitted += 1
            continue
        scope = {"tenant": actor.org_id, "product": product_id, "asset": candidate["asset_id"]}
        inventory = []
        if overview:
            rows, truncated, inventory = await inventory_window(context_db, scope, max_nodes, directory, MAP_SCOPE_FROM, MAP_SCOPE_WHERE, MAP_ROWS)
        else:
            rows, truncated = (
                await map_record_window(context_db, scope, max_nodes, directory)
                if directory
                else await map_record_window(context_db, scope, max_nodes)
            )
        if not rows:
            omitted += 1
            continue
        if len({row["publication_id"] for row in rows}) != 1:
            omitted += 1
            continue
        manifest = rows[0]["artifact_manifest"]
        artifacts = (
            {tuple(ref.get(key) for key in ("bucket", "object_key", "version_id", "sha256")) for ref in manifest if isinstance(ref, dict)}
            if isinstance(manifest, list) and 0 < len(manifest) <= 128
            else set()
        )
        if (
            not artifacts
            or len(artifacts) != len(manifest)
            or any(
                not isinstance(row["native_ref"], dict)
                or not isinstance(row["payload"], dict)
                or not isinstance(row["coverage"], dict)
                or row["native_ref"].get("tenant_id") != actor.org_id
                or row["native_ref"].get("product_id") != product_id
                or row["native_ref"].get("source_id") != candidate["asset_id"]
                or row["native_ref"].get("native_revision") != row["source_revision"]
                or not isinstance(row["evidence_refs"], list)
                or not row["evidence_refs"]
                or any(
                    not isinstance(ref, dict)
                    or tuple(ref.get(key) for key in ("bucket", "object_key", "version_id", "sha256")) not in artifacts
                    or type(ref.get("start")) is not int
                    or type(ref.get("end")) is not int
                    or ref["start"] < 0
                    or ref["end"] <= ref["start"]
                    for ref in row["evidence_refs"]
                )
                for row in rows
            )
        ):
            omitted += 1
            continue
        sources.append(
            {
                "asset_id": candidate["asset_id"],
                "source_ref": candidate.get("source_ref"),
                "name": candidate.get("display_name")
                or candidate["product_source"].get("name")
                or candidate.get("source_ref")
                or candidate["asset_id"],
                "publication_id": rows[0]["publication_id"],
                "indexed_at": rows[0]["indexed_at"].isoformat(),
                "source_revision": rows[0]["source_revision"],
                "records": rows,
                "inventory": inventory,
                "truncated": truncated,
                "coverage": {
                    "status": "partial"
                    if candidate["status"] == "partial" or any(row["coverage"].get("status") == "partial" for row in rows)
                    else "complete"
                },
            }
        )
    result = group_map(product_id, sources, max_nodes=max_nodes)
    if overview:
        result["inventory"] = [
            {**entry, "source_id": source["asset_id"], "component_id": f"{source['asset_id']}:{entry['record_id']}"}
            for source in sources
            for entry in source["inventory"]
            if any(component["id"] == f"{source['asset_id']}:{entry['record_id']}" for component in result["components"])
        ]
        result["directory"] = directory
        result["coverage"]["omissions"] = [item for item in result["coverage"]["omissions"] if item != "dynamic_calls_unknown"]
        result["coverage"]["status"] = "partial" if result["coverage"]["omissions"] else "complete"
    if omitted or len(candidates) > 50:
        result["coverage"]["status"] = "partial"
        result["coverage"]["omissions"] = sorted(
            set(result["coverage"]["omissions"] + (["unavailable_sources"] if omitted else []) + (["source_limit"] if len(candidates) > 50 else []))
        )
        result["coverage"]["truncated"] = result["coverage"]["truncated"] or len(candidates) > 50
    return result


@router.get("/map")
async def get_product_map(
    product_id: str,
    response: Response,
    max_nodes: int = 200,
    overview: bool = False,
    directory: str = "",
    source_id: str | None = None,
    context_db=Depends(get_agent_context_db),
    gateway_db=Depends(get_db),
    actor=Depends(get_current_user),
):
    response.headers["Cache-Control"] = "no-store"
    return await read_product_map(
        context_db, gateway_db, actor, product_id, max_nodes=max_nodes, overview=overview, directory=directory, source_id=source_id
    )
