"""Structural backend — read side for code-index.json (understand + impact verbs).

Primary path: Neptune openCypher queries (bounded transitive call-graph for impact,
symbol neighborhood for understand). Falls back to code-index.json from S3 when
Neptune is unreachable or disabled.

This module provides importable functions (not welded to the server) so it can
later route through the AgentCore Gateway as a packaging change.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
from typing import Any

from adp_platform_common.product_trace import trace_product_records
from adp_platform_common.understanding import MAX_UNDERSTANDING_RECORDS
from fastapi import HTTPException

from .acl import SearchHit, _normalize_repo_name
from .tracing import get_tracer

log = logging.getLogger(__name__)

_structural_tracer = get_tracer("knowledge-layer.door.structural")


def trace_product_structure(publications: list[dict], target: str, *, destination: str | None = None,
                            max_depth: int = 3, max_nodes: int = 200) -> dict:
    """Trace only records returned by the graph-disabled Product reader."""
    return trace_product_records(publications, target, destination=destination,
                                 max_depth=max_depth, max_nodes=max_nodes)


def read_product_structure(
    pool,
    acl_store,
    principal,
    product_id: str,
    asset_id: str,
    *,
    s3_client,
    bucket: str,
    source_revision: str | None = None,
    target: str | list[str] | None = None,
    max_nodes: int = 200,
    max_depth: int = 3,
) -> dict:
    """Read one current Product publication without consulting Neptune or legacy S3."""
    if (principal is None or not principal.is_resolved or not principal.run_bound
            or not principal.tenant_id or principal.product_id != product_id
            or not isinstance(asset_id, str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", asset_id)):
        raise HTTPException(404, "Product structure not found")
    if pool is None or acl_store is None or s3_client is None or not bucket:
        raise HTTPException(503, "Product structure storage unavailable")
    if source_revision is not None and (not isinstance(source_revision, str) or not 0 < len(source_revision) <= 128):
        raise HTTPException(422, "Invalid source revision")
    try:
        permitted = acl_store.get_allowed_product_assets(principal, {asset_id})
    except Exception:
        raise HTTPException(503, "Product structure authority unavailable") from None
    attempt_id = permitted.get(asset_id)
    if not attempt_id:
        raise HTTPException(404, "Product structure not found")
    window_truncated = False
    windowed = False
    publication_seed = None
    try:
        connection = pool.getconn()
    except Exception:
        raise HTTPException(503, "Product structure storage unavailable") from None
    try:
        with connection.cursor() as cursor:
            archive = source_revision is not None
            attempt_column = "p.attempt_id::text AS artifact_attempt," if archive else ""
            current_join = "" if archive else """AND asset.ingestion_attempt_id=p.attempt_id
                  AND asset.metadata->'context_plan'->>'source_revision'=p.source_revision
                  AND (asset.metadata->'context_plan'->>'configuration_revision')::bigint=p.configuration_revision"""
            revision_clause = ("AND p.source_revision=%s AND p.state IN ('current','superseded')"
                               if archive else "AND p.attempt_id=%s::uuid AND p.state='current'")
            cursor.execute(f"""SELECT p.id::text, p.source_revision, p.source_hash, p.producer_version,
                p.configuration_revision, p.binding_generation, p.artifact_manifest,
                {attempt_column}
                r.record_id, r.kind, r.native_ref, r.payload, r.evidence_refs,
                r.origin, r.coverage, r.from_id, r.to_id, r.relation_type
                FROM understanding_publications AS p
                JOIN knowledge_assets AS asset ON asset.id=p.asset_id
                  AND asset.tenant_id=p.tenant_id AND asset.product_id=p.product_id
                  {current_join}
                  AND asset.status IN ('complete', 'partial')
                  AND asset.product_source IS NOT NULL
                  AND (asset.product_source->>'binding_generation')::bigint=p.binding_generation
                JOIN understanding_records AS r ON r.publication_id=p.id
                WHERE p.tenant_id=%s AND p.product_id=%s AND p.asset_id=%s::uuid
                  {revision_clause} AND p.producer='structure' AND r.kind!='annotation'
                ORDER BY r.record_id LIMIT %s""",
                (principal.tenant_id, product_id, asset_id, source_revision if archive else attempt_id, MAX_UNDERSTANDING_RECORDS + 1))
            columns = [column.name for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
            publication_seed = rows[0] if rows else None
            if len(rows) > MAX_UNDERSTANDING_RECORDS and target is not None:
                from door.product_neighborhood import neighborhood

                targets = target if isinstance(target, list) else [target]
                if (
                    not 0 < len(targets) <= 32
                    or any(
                        not isinstance(value, str) or not 0 < len(value) <= 512 for value in targets
                    )
                    or type(max_nodes) is not int
                    or type(max_depth) is not int
                    or not 1 <= max_nodes <= 200
                    or not 0 <= max_depth <= 8
                ):
                    raise ValueError("Invalid structural neighborhood")
                if len({row["id"] for row in rows}) != 1:
                    raise ValueError("Ambiguous publication")
                rows, window_truncated = neighborhood(
                    cursor, rows[0], target, max_nodes=max_nodes, max_depth=max_depth
                )
                windowed = True
    except Exception:
        raise HTTPException(503, "Product structure storage unavailable") from None
    finally:
        pool.putconn(connection)
    if not rows and not windowed:
        raise HTTPException(404, "Product structure not found")
    if (len(rows) > MAX_UNDERSTANDING_RECORDS and not windowed) or (
        rows and len({row["id"] for row in rows}) != 1
    ):
        raise HTTPException(503, "Product structure publication exceeds limits")
    publication = rows[0] if rows else publication_seed
    # Cache checkpoints attach an immutable publication to the new active
    # attempt. Its versioned evidence retains the original attempt path.
    owned_prefix = (
        f"tenants/{principal.tenant_id}/products/{product_id}/content/assets/{asset_id}/attempts/"
    )
    origin_pattern = (
        re.escape(owned_prefix) + r"([a-f0-9]{8}(?:-[a-f0-9]{4}){3}-[a-f0-9]{12})/structure/"
    )
    manifest = publication["artifact_manifest"]
    if (
        not isinstance(manifest, list)
        or not 0 < len(manifest) <= 128
        or not all(isinstance(ref, dict) for ref in manifest)
    ):
        raise HTTPException(503, "Product structure artifact unavailable")
    origin = re.match(origin_pattern, str(manifest[0].get("object_key", "")))
    if origin is None:
        raise HTTPException(503, "Product structure artifact unavailable")
    expected_prefix = origin.group(0)
    artifacts = {}
    for artifact in manifest:
        key = (
            artifact.get("bucket"),
            artifact.get("object_key"),
            artifact.get("version_id"),
            artifact.get("sha256"),
        )
        if (
            not all(isinstance(value, str) and value for value in key)
            or key[0] != bucket
            or not key[1].startswith(expected_prefix)
            or not (
                key[1] == expected_prefix + publication["source_hash"] + ".bin"
                or re.fullmatch(
                    re.escape(expected_prefix + publication["source_hash"]) + r"/[0-9]{4}\.bin",
                    key[1],
                )
            )
            or not re.fullmatch(r"[a-f0-9]{64}", key[3])
            or key in artifacts
        ):
            raise HTTPException(503, "Product structure artifact unavailable")
        artifacts[key] = artifact
    wanted = set()
    for row in rows:
        if not isinstance(row.get("evidence_refs"), list) or not row["evidence_refs"]:
            raise HTTPException(503, "Product structure artifact unavailable")
        for ref in row["evidence_refs"]:
            if not isinstance(ref, dict):
                raise HTTPException(503, "Product structure artifact unavailable")
            key = tuple(ref.get(name) for name in ("bucket", "object_key", "version_id", "sha256"))
            if (
                not all(isinstance(value, str) for value in key)
                or key not in artifacts
                or type(ref.get("start")) is not int
                or type(ref.get("end")) is not int
                or not 0 <= ref["start"] < ref["end"] <= 4 * 1024 * 1024
            ):
                raise HTTPException(503, "Product structure artifact unavailable")
            wanted.add(key)
    bodies = {}
    try:
        for key in sorted(wanted):
            response = s3_client.get_object(Bucket=bucket, Key=key[1], VersionId=key[2])
            try:
                content = response["Body"].read(4 * 1024 * 1024 + 1)
            finally:
                response["Body"].close()
            if (
                len(content) > 4 * 1024 * 1024
                or response.get("VersionId") != key[2]
                or hashlib.sha256(content).hexdigest() != key[3]
            ):
                raise ValueError("Evidence object differs")
            bodies[key] = content
        if any(
            ref["end"]
            > len(
                bodies[
                    tuple(ref[name] for name in ("bucket", "object_key", "version_id", "sha256"))
                ]
            )
            for row in rows
            for ref in row["evidence_refs"]
        ):
            raise ValueError("Evidence span exceeds object")
    except Exception:
        raise HTTPException(503, "Product structure artifact unavailable") from None
    try:
        if acl_store.get_allowed_product_assets(principal, {asset_id}).get(asset_id) != attempt_id:
            raise HTTPException(404, "Product structure not found")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(503, "Product structure authority unavailable") from None
    result = {
        "publication_id": publication["id"],
        "source_revision": publication["source_revision"],
        "source_hash": publication["source_hash"],
        "producer_version": publication["producer_version"],
        "configuration_revision": publication["configuration_revision"],
        "binding_generation": publication["binding_generation"],
        "artifacts": publication["artifact_manifest"],
        "source_window_truncated": window_truncated,
        "records": [
            {
                key: row[key]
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
            for row in rows
        ],
    }
    if source_revision is not None:
        result["source_bytes"] = next(iter(bodies.values())) if len(bodies) == 1 else bodies
    return result


def understand_product_structure(
    publication: dict, target: str, *, max_depth: int = 3, max_nodes: int = 200
) -> dict:
    """Resolve an exact Product symbol or file and walk only admitted local calls."""
    if (not isinstance(target, str) or not 0 < len(target) <= 512
            or type(max_depth) is not int or not 0 <= max_depth <= 8
            or type(max_nodes) is not int or not 1 <= max_nodes <= 200):
        raise ValueError("Invalid Product structural target or traversal bounds")
    records = publication["records"]
    entities = {record["record_id"]: record for record in records if record["kind"] == "entity"}
    symbols = {record_id: record for record_id, record in entities.items()
               if record["payload"].get("type") == "symbol"}
    files = {record["payload"]["file"]: record for record in entities.values()
             if record["payload"].get("type") == "file"}
    path, separator, name = target.partition("::")
    matches = sorted((record for record in symbols.values()
                      if (record["record_id"] == target or record["payload"].get("symbol") == target
                          or (record["payload"].get("name") == (name if separator else target)
                              and (not separator or record["payload"].get("file") == path)))),
                     key=lambda record: record["record_id"])
    result = {
        "target": target,
        "source_revision": publication["source_revision"],
        "producer_version": publication["producer_version"],
        "publication_id": publication["publication_id"],
        "coverage": {"dynamic_calls": "unknown", "max_depth": max_depth, "max_nodes": max_nodes},
        "truncated": publication.get("source_window_truncated", False),
        "definitions": [],
        "calls": [],
        "imports": [],
    }
    if not matches and target in files:
        matches = sorted((record for record in symbols.values() if record["payload"].get("file") == target),
                         key=lambda record: record["record_id"])
        result["definitions"] = [_product_definition(files[target])]
    elif len(matches) > 1:
        result["status"] = "ambiguous"
        result["candidates"] = [_product_definition(record) for record in matches[:max_nodes]]
        result["total_candidates"] = len(matches)
        result["truncated"] = result["truncated"] or len(matches) > max_nodes
        return result
    elif not matches:
        result["status"] = "not_found"
        return result

    roots = [record["record_id"] for record in matches]
    if len(roots) > max_nodes:
        result["truncated"] = True
    selected = set(roots[:max_nodes])
    edges = sorted((record for record in records if record["kind"] == "edge"
                    and record["relation_type"] == "calls"
                    and record["from_id"] in symbols and record["to_id"] in symbols),
                   key=lambda record: record["record_id"])
    frontier = set(selected)
    for depth in range(max_depth + 1):
        neighbors = {edge["to_id"] if edge["from_id"] in frontier else edge["from_id"]
                     for edge in edges if edge["from_id"] in frontier or edge["to_id"] in frontier}
        candidates = sorted(neighbors - selected)
        if not candidates:
            break
        if depth == max_depth:
            result["truncated"] = True
            break
        free = max_nodes - len(selected)
        selected.update(candidates[:free])
        if len(candidates) > free:
            result["truncated"] = True
        frontier = set(candidates[:free])
        if not frontier:
            break
    result["definitions"] += [_product_definition(symbols[record_id]) for record_id in sorted(selected)]
    included_edges = [edge for edge in edges if edge["from_id"] in selected and edge["to_id"] in selected]
    result["calls"] = [{"from_id": edge["from_id"], "to_id": edge["to_id"],
                        "file": edge["payload"]["file"], "line": edge["payload"].get("line"),
                        "evidence_refs": edge["evidence_refs"]} for edge in included_edges[:200]]
    if len(included_edges) > 200:
        result["truncated"] = True
    selected_files = {symbols[record_id]["payload"]["file"] for record_id in selected}
    if target in files:
        selected_files.add(target)
    imports = sorted((record for record in entities.values() if record["payload"].get("type") == "import"
                      and record["payload"].get("file") in selected_files), key=lambda record: record["record_id"])
    result["imports"] = [_product_definition(record) for record in imports[:max_nodes]]
    if len(imports) > max_nodes:
        result["truncated"] = True
    result["status"] = "ok"
    return result


def _product_definition(record: dict) -> dict:
    return {"record_id": record["record_id"], "native_ref": record["native_ref"],
            "evidence_refs": record["evidence_refs"], "origin": record["origin"],
            "coverage": record["coverage"], **record["payload"]}


def read_product_impact_publications(
    pool,
    acl_store,
    principal,
    product_id: str,
    source_binding_id: str,
    base_revision: str,
    head_revision: str,
    *,
    s3_client,
    bucket: str,
    paths: list[str] | None = None,
    max_nodes=200,
    max_depth=3,
) -> tuple[dict, dict]:
    """Resolve a binding only through its current authorized asset, then read exact revisions."""
    if (principal is None or not principal.is_resolved or not principal.run_bound
            or not principal.tenant_id or principal.product_id != product_id
            or not isinstance(source_binding_id, str)
            or not re.fullmatch(r"[a-fA-F0-9]{8}(?:-[a-fA-F0-9]{4}){3}-[a-fA-F0-9]{12}", source_binding_id)):
        raise HTTPException(404, "Product structure not found")
    if pool is None or acl_store is None:
        raise HTTPException(503, "Product structure storage unavailable")
    try:
        connection = pool.getconn()
        try:
            with connection.cursor() as cursor:
                cursor.execute("""SELECT id::text, ingestion_attempt_id::text
                    FROM knowledge_assets WHERE tenant_id=%s AND product_id=%s
                    AND product_source->>'binding_id'=%s
                    AND status IN ('complete','partial') AND product_source IS NOT NULL
                    ORDER BY id LIMIT 2""", (principal.tenant_id, product_id, source_binding_id))
                rows = cursor.fetchall()
        finally:
            pool.putconn(connection)
    except Exception:
        raise HTTPException(503, "Product structure storage unavailable") from None
    if len(rows) != 1:
        raise HTTPException(404, "Product structure not found")
    asset_id, attempt_id = rows[0]
    try:
        permitted = acl_store.get_allowed_product_assets(principal, {asset_id})
    except Exception:
        raise HTTPException(503, "Product structure authority unavailable") from None
    if permitted.get(asset_id) != attempt_id:
        raise HTTPException(404, "Product structure not found")
    base = read_product_structure(
        pool,
        acl_store,
        principal,
        product_id,
        asset_id,
        s3_client=s3_client,
        bucket=bucket,
        source_revision=base_revision,
        target=paths,
        max_nodes=max_nodes,
        max_depth=max_depth,
    )
    head = read_product_structure(
        pool,
        acl_store,
        principal,
        product_id,
        asset_id,
        s3_client=s3_client,
        bucket=bucket,
        source_revision=head_revision,
        target=paths,
        max_nodes=max_nodes,
        max_depth=max_depth,
    )
    if base["binding_generation"] != head["binding_generation"]:
        raise HTTPException(404, "Product structure not found")
    for publication in (base, head):
        revision = publication["source_revision"]
        records = publication["records"]
        publication["records"] = [record for record in records
                                  if isinstance(record.get("native_ref"), dict)
                                  and all(record["native_ref"].get(key) == value for key, value in (
                                      ("tenant_id", principal.tenant_id), ("product_id", product_id),
                                      ("source_id", asset_id), ("native_revision", revision)))]
        publication["excluded_cross_source"] = len(publication["records"]) != len(records)
    return base, head


def _normalize_repo_id(repo_id: str) -> str:
    """Normalize repo_id for S3 key lookup (org/repo → org-repo)."""
    return repo_id.replace("/", "-")


def _normalize_symbol(defn: dict) -> dict:
    """Normalize a symbol entry to canonical field names.

    The code-index JSON uses 'name'/'type' but our code expects 'symbol'/'kind'.
    This bridges the gap so both formats work. Strips whitespace from string
    fields to handle production indexes with trailing spaces (Bug #2405).
    """
    symbol = (defn.get("symbol") or defn.get("name", "")).strip()
    kind = (defn.get("kind") or defn.get("type", "")).strip()
    file_path = defn.get("file", "").strip()
    return {
        "symbol": symbol,
        "kind": kind,
        "file": file_path,
        "line": defn.get("line", 0),
        "signature": defn.get("signature", "").strip(),
    }


def index_provenance(index: dict, requested_repo_id: str) -> str:
    """Use only identities written by the index producer, never a caller label.

    Older fixtures use repo_id; current ingestion writes repo. Both are supported,
    but contradictory declarations and absent provenance are refused.
    """
    declarations = [value.strip() for key in ("repo_id", "repo")
                    if isinstance(value := index.get(key), str) and value.strip()]
    if not declarations:
        return ""
    identities = {_normalize_repo_name(value.casefold()) for value in declarations}
    return declarations[0] if len(identities) == 1 else ""


async def load_code_index(repo_id: str, *, s3_client: Any, bucket: str, prefix: str) -> dict:
    """Load exact artifact names and verify the producer's repository identity.

    Scoped and existing shared layouts remain readable for the same catalogued
    repository. A short/suffix scan cannot select a different repository. Missing
    or conflicting index provenance never inherits the requested repository.
    """
    canonical = _normalize_repo_name(repo_id.casefold())
    if len(canonical.split("/")) != 2 or any(part in {"", ".", ".."} for part in canonical.split("/")):
        return {}
    safe_name = _normalize_repo_id(_normalize_repo_name(repo_id))
    keys = list(dict.fromkeys([
        f"{prefix.rstrip('/')}/{safe_name}.json",
        f"code-indexes/{safe_name}.json",
        f"{prefix.rstrip('/')}/{safe_name}/code-index.json",
    ]))
    for key in keys:
        try:
            response = s3_client.get_object(Bucket=bucket, Key=key)
            data = json.loads(response["Body"].read())
            if not isinstance(data, dict):
                continue
            origin = index_provenance(data, repo_id)
            if origin and _normalize_repo_name(origin.casefold()) == canonical:
                return data
            log.warning("Refusing structural index with missing or mismatched provenance")
        except s3_client.exceptions.NoSuchKey:
            pass
        except Exception:
            log.warning("Unable to load code index for %s", repo_id, exc_info=True)
    return {}


async def understand(
    target: str,
    *,
    s3_client: Any,
    bucket: str,
    prefix: str,
    depth: str = "overview",
    zoekt_backend: Any | None = None,
    resolved_repo: str | None = None,
) -> list[SearchHit]:
    """Understand a symbol, file, or module from the structural index.

    Primary path: Neptune openCypher (symbol neighborhood, module topology).
    Fallback: code-index.json from S3 when Neptune is unreachable or disabled.

    Parameters
    ----------
    target:
        Symbol or file path to understand. Format: "repo_id/path" or "repo_id::symbol".
    s3_client:
        boto3 S3 client.
    bucket:
        S3 bucket name.
    prefix:
        S3 key prefix for code-indexes.
    depth:
        Level of detail: "overview" (default) or "detailed".

    Returns
    -------
    List of SearchHit with structural information (definitions, callers, callees).
    """
    # Parse target: "org/repo/file" or "org/repo::symbol"
    repo_id, query_target = _parse_resolved_target(target, resolved_repo)
    if not repo_id:
        return []

    # --- Neptune path (primary) ---
    neptune_results = await _understand_via_neptune(repo_id, query_target, depth)
    if neptune_results is not None:
        # For symbol queries: if Neptune's best result is NOT an exact-case name
        # match, also check the code index — it may have the correct symbol that
        # Neptune's graph lacks (e.g., Go symbols not indexed by SCIP). (#3450)
        symbol_name = _extract_symbol_name(query_target)
        if symbol_name and neptune_results:
            top_score = _symbol_match_score(
                symbol_name,
                neptune_results[0].data.get("symbol", ""),
                neptune_results[0].data.get("file", ""),
            )
            if top_score < 200:
                # Neptune's best is not exact — check code index for exact match
                code_index_results = await _check_code_index_for_exact_match(
                    repo_id,
                    query_target,
                    symbol_name,
                    depth,
                    s3_client=s3_client,
                    bucket=bucket,
                    prefix=prefix,
                )
                if code_index_results:
                    return code_index_results
        return neptune_results

    # --- Fallback: code-index.json from S3 ---
    return await _understand_via_code_index(
        repo_id,
        query_target,
        target,
        depth,
        s3_client=s3_client,
        bucket=bucket,
        prefix=prefix,
        zoekt_backend=zoekt_backend,
    )


async def _understand_via_neptune(
    repo_id: str, query_target: str, depth: str
) -> list[SearchHit] | None:
    """Attempt understand via Neptune. Returns None if Neptune unavailable.

    Returns a list of SearchHit on success, or None to signal fallback.
    None means "Neptune doesn't have this data, try S3 fallback."
    Empty list [] means "Neptune handled it but found nothing" (no fallback needed).

    Catches NeptuneQueryError and falls back to S3 (returns None) so that
    query failures don't crash the verb handler. Bug #1611.
    """
    from . import neptune_client
    from .neptune_client import NeptuneQueryError

    if not neptune_client.neptune_enabled():
        return None

    if not neptune_client.neptune_available():
        return None

    # Resolve short repo name to full org/repo format for Neptune queries
    repo_id = neptune_client.resolve_repo_name(repo_id)

    try:
        return _understand_neptune_inner(neptune_client, repo_id, query_target, depth)
    except NeptuneQueryError:
        log.error(
            "Neptune understand query error for %s / %s — falling back to S3",
            repo_id,
            query_target,
        )
        return None


def _understand_neptune_inner(
    neptune_client: Any, repo_id: str, query_target: str, depth: str
) -> list[SearchHit] | None:
    """Inner logic for _understand_via_neptune (separated for NeptuneQueryError handling)."""

    results: list[SearchHit] = []

    # Determine target type: repo-level, file, directory, or symbol
    if not query_target:
        # Repo-level target (e.g., understand("codegraph"))
        records = neptune_client.query_repo_topology(repo_id)
        if not records:
            return None  # Fall back if Neptune has no data for this repo
        for rec in records:
            data: dict[str, Any] = {
                "repo_id": repo_id,
                "module": rec.get("module_path", ""),
                "files": rec.get("files", []),
                "symbol_count": rec.get("symbol_count", 0),
                "kind": "module",
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=repo_id, data=data))
        return results

    # Symbol reference (contains ::)
    if "::" in query_target:
        file_part, symbol_name = query_target.rsplit("::", 1)
        file_path = file_part if file_part else ""
        records = neptune_client.query_understand(repo_id, file_path, symbol_name)
        if not records:
            # Try symbol resolution before giving up
            resolved = neptune_client.resolve_symbol(repo_id, symbol_name)
            if resolved:
                # Re-query with the resolved file
                records = neptune_client.query_understand(
                    repo_id, resolved[0]["file"], resolved[0]["name"]
                )
        if not records:
            return None  # Fall back
        for rec in records:
            # Filter out null entries from collect() aggregations
            callees = _filter_null_collect(rec.get("callees", []))
            callers = _filter_null_collect(rec.get("callers", []))
            parents = _filter_null_collect(rec.get("parents", []))
            owners = _filter_null_collect(rec.get("owners", []))
            data = {
                "repo_id": repo_id,
                "file": rec.get("symbol_file", file_path),
                "symbol": rec.get("symbol_name", symbol_name),
                "kind": rec.get("symbol_kind", ""),
                "signature": rec.get("signature", ""),
                "callers": callers if depth == "detailed" else callers[:3],
                "callees": callees if depth == "detailed" else callees[:3],
                "parents": parents,
                "owners": owners,
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=repo_id, data=data))
        # Rank: exact-case matches first, demote generated files (#3374)
        return _rank_understand_results(symbol_name, results)

    # File path target
    if "." in query_target.split("/")[-1] if "/" in query_target else False:
        records = neptune_client.query_file_symbols(repo_id, query_target)
        if not records:
            return None  # Fall back
        for rec in records:
            data = {
                "repo_id": repo_id,
                "file": query_target,
                "symbol": rec.get("name", ""),
                "kind": rec.get("kind", ""),
                "line": rec.get("line", 0),
                "signature": rec.get("signature", ""),
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=repo_id, data=data))
        return results

    # Directory path target (contains / but no file extension in last part)
    if "/" in query_target:
        records = neptune_client.query_dir_symbols(repo_id, query_target)
        if not records:
            # Try interpreting as module-path symbol (e.g. "cli/main")
            resolved = neptune_client.resolve_symbol(repo_id, query_target)
            if resolved:
                records = neptune_client.query_understand(
                    repo_id, resolved[0]["file"], resolved[0]["name"]
                )
                if records:
                    for rec in records:
                        callees = _filter_null_collect(rec.get("callees", []))
                        callers = _filter_null_collect(rec.get("callers", []))
                        parents = _filter_null_collect(rec.get("parents", []))
                        owners = _filter_null_collect(rec.get("owners", []))
                        data = {
                            "repo_id": repo_id,
                            "file": rec.get("symbol_file", ""),
                            "symbol": rec.get("symbol_name", ""),
                            "kind": rec.get("symbol_kind", ""),
                            "signature": rec.get("signature", ""),
                            "callers": callers if depth == "detailed" else callers[:3],
                            "callees": callees if depth == "detailed" else callees[:3],
                            "parents": parents,
                            "owners": owners,
                            "source": "neptune",
                        }
                        results.append(SearchHit(repo_name=repo_id, data=data))
                    return results
            return None  # Fall back
        for rec in records:
            data = {
                "repo_id": repo_id,
                "file": rec.get("file", ""),
                "symbol": rec.get("name", ""),
                "kind": rec.get("kind", ""),
                "line": rec.get("line", 0),
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=repo_id, data=data))
        return results

    # Bare symbol name (no :: separator, no path separators)
    # With empty file, query_understand now correctly omits file from MATCH (#1587)
    records = neptune_client.query_understand(repo_id, "", query_target)
    if records:
        for rec in records:
            callees = _filter_null_collect(rec.get("callees", []))
            callers = _filter_null_collect(rec.get("callers", []))
            parents = _filter_null_collect(rec.get("parents", []))
            owners = _filter_null_collect(rec.get("owners", []))
            data = {
                "repo_id": repo_id,
                "file": rec.get("symbol_file", ""),
                "symbol": rec.get("symbol_name", query_target),
                "kind": rec.get("symbol_kind", ""),
                "signature": rec.get("signature", ""),
                "callers": callers if depth == "detailed" else callers[:3],
                "callees": callees if depth == "detailed" else callees[:3],
                "parents": parents,
                "owners": owners,
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=repo_id, data=data))
        # Rank: exact-case matches first, demote generated files (#3374)
        return _rank_understand_results(query_target, results)

    # Last resort: try resolve_symbol for fuzzy/module-path targets
    resolved = neptune_client.resolve_symbol(repo_id, query_target)
    if resolved:
        records = neptune_client.query_understand(repo_id, resolved[0]["file"], resolved[0]["name"])
        if records:
            for rec in records:
                callees = _filter_null_collect(rec.get("callees", []))
                callers = _filter_null_collect(rec.get("callers", []))
                parents = _filter_null_collect(rec.get("parents", []))
                owners = _filter_null_collect(rec.get("owners", []))
                data = {
                    "repo_id": repo_id,
                    "file": rec.get("symbol_file", ""),
                    "symbol": rec.get("symbol_name", query_target),
                    "kind": rec.get("symbol_kind", ""),
                    "signature": rec.get("signature", ""),
                    "callers": callers if depth == "detailed" else callers[:3],
                    "callees": callees if depth == "detailed" else callees[:3],
                    "parents": parents,
                    "owners": owners,
                    "source": "neptune",
                }
                results.append(SearchHit(repo_name=repo_id, data=data))
            return results

    return None  # Fall back


# ---------------------------------------------------------------------------
# Neptune-to-code-index fallthrough helpers (#3450)
# ---------------------------------------------------------------------------


def _extract_symbol_name(query_target: str) -> str:
    """Extract the symbol name from a query_target if it's a symbol reference.

    Returns the symbol name for '::'-separated targets and bare symbol targets
    (no '/' separator). Returns empty string for file/directory targets where
    code-index fallthrough doesn't apply.
    """
    if "::" in query_target:
        return query_target.rsplit("::", 1)[1]
    if "/" not in query_target:
        # Bare symbol (no file path separators)
        return query_target
    return ""


async def _check_code_index_for_exact_match(
    repo_id: str,
    query_target: str,
    symbol_name: str,
    depth: str,
    *,
    s3_client: Any,
    bucket: str,
    prefix: str,
) -> list[SearchHit] | None:
    """Check the code index for an exact-case match on symbol_name.

    Called when Neptune's best result is not an exact match. If the code index
    has an exact-case match (score >= 200), returns those results; otherwise
    returns None to signal "keep Neptune's results."

    This prevents Neptune's fuzzy/substring matches from blocking the code-index
    path when Neptune's graph lacks the correct symbols (e.g., Go symbols not in
    SCIP index). (#3450)
    """
    index = await load_code_index(repo_id, s3_client=s3_client, bucket=bucket, prefix=prefix)
    if not index:
        return None

    # Provenance from the index, not from the caller's target spelling (#5658).
    origin_repo = index_provenance(index, repo_id)

    raw_definitions = index.get("symbols", []) or index.get("definitions", [])
    definitions = [_normalize_symbol(d) for d in raw_definitions]
    call_graph = index.get("call_graph", {})

    # Find exact-case name matches in the code index
    exact_matches: list[SearchHit] = []
    for defn in definitions:
        symbol = defn["symbol"]
        if symbol == symbol_name:
            # Exact-case name match — build a SearchHit
            file_path = defn["file"]
            full_key = f"{file_path}::{symbol}"
            callees = call_graph.get(full_key, [])
            callers = _find_callers(full_key, call_graph)

            data: dict[str, Any] = {
                "repo_id": origin_repo,
                "file": file_path,
                "line": defn["line"],
                "symbol": symbol,
                "kind": defn["kind"],
                "signature": defn["signature"],
                "callers": callers if depth == "detailed" else callers[:3],
                "callees": callees if depth == "detailed" else callees[:3],
                "source": "code-index-fallback",
            }
            exact_matches.append(SearchHit(repo_name=origin_repo, data=data))

    if exact_matches:
        # Rank among exact matches (demote generated files)
        return _rank_understand_results(symbol_name, exact_matches)

    return None


async def _understand_via_code_index(
    repo_id: str,
    query_target: str,
    target: str,
    depth: str,
    *,
    s3_client: Any,
    bucket: str,
    prefix: str,
    zoekt_backend: Any | None = None,
) -> list[SearchHit]:
    """Understand via code-index.json fallback (original implementation)."""
    index = await load_code_index(repo_id, s3_client=s3_client, bucket=bucket, prefix=prefix)
    if not index:
        return []

    # Provenance from the index, not from the caller's target spelling (#5658).
    origin_repo = index_provenance(index, repo_id)

    raw_definitions = index.get("symbols", []) or index.get("definitions", [])
    definitions = [_normalize_symbol(d) for d in raw_definitions]
    call_graph = index.get("call_graph", {})

    results: list[SearchHit] = []

    # FIX: Repo-level target (empty query_target) — return all definitions as overview
    if not query_target:
        for defn in definitions[:50]:  # Cap at 50 for overview
            data: dict[str, Any] = {
                "repo_id": origin_repo,
                "file": defn["file"],
                "line": defn["line"],
                "symbol": defn["symbol"],
                "kind": defn["kind"],
                "signature": defn["signature"],
                "source": "code-index-fallback",
            }
            results.append(SearchHit(repo_name=origin_repo, data=data))
        return results

    # Search definitions matching the target
    for defn in definitions:
        symbol = defn["symbol"]
        file_path = defn["file"]

        if _matches_target(query_target, symbol, file_path):
            # Find callers and callees for this symbol
            full_key = f"{file_path}::{symbol}"
            callees = call_graph.get(full_key, [])
            callers = _find_callers(full_key, call_graph)

            data = {
                "repo_id": origin_repo,
                "file": file_path,
                "line": defn["line"],
                "symbol": symbol,
                "kind": defn["kind"],
                "signature": defn["signature"],
                "callers": callers if depth == "detailed" else callers[:3],
                "callees": callees if depth == "detailed" else callees[:3],
                "source": "code-index-fallback",
            }
            results.append(SearchHit(repo_name=origin_repo, data=data))

    # If target is a file/directory path, also return all definitions in that path
    if "/" in query_target and not results:
        file_defs = [
            d
            for d in definitions
            if d["file"] == query_target
            or d["file"].startswith(query_target + "/")
            or d["file"].endswith("/" + query_target)
        ]
        for defn in file_defs:
            data = {
                "repo_id": origin_repo,
                "file": defn["file"],
                "line": defn["line"],
                "symbol": defn["symbol"],
                "kind": defn["kind"],
                "signature": defn["signature"],
                "source": "code-index-fallback",
            }
            results.append(SearchHit(repo_name=origin_repo, data=data))

    # Fallback: if code-index had no match, use Zoekt to find definitions
    if not results and zoekt_backend:
        repo_lower = repo_id.lower()
        seen_files: set[str] = set()

        # Strategy A: For file/directory paths, search WITHIN the target using Zoekt file: filter
        if "/" in query_target:
            # Use Zoekt file: filter to find content within the target path
            # Use "." (any char) as content match to get representative lines from files
            file_query = f"file:{query_target} ."
            try:
                zoekt_hits = await zoekt_backend.search(file_query, limit=30)
                for hit in zoekt_hits:
                    if repo_lower not in hit.repo_name.lower():
                        continue
                    hit_file = hit.data.get("file", "")
                    if not hit_file or hit_file in seen_files:
                        continue
                    seen_files.add(hit_file)
                    hit.data["repo_id"] = repo_id
                    hit.data["symbol"] = hit.data.get("symbol", "")
                    hit.data["kind"] = hit.data.get("kind", "definition")
                    results.append(hit)
                    if len(results) >= 10:
                        break
            except Exception:
                log.debug("Zoekt file-filtered search failed for %s", target, exc_info=True)

        # Strategy B: Search for the target name across all files (symbol or filename)
        if not results:
            search_term = (
                query_target.split("::")[-1]
                if "::" in query_target
                else query_target.split("/")[-1]
            )
            if "." in search_term and "/" not in search_term:
                search_term = search_term.rsplit(".", 1)[0]
            try:
                zoekt_hits = await zoekt_backend.search(search_term, limit=30)
                for hit in zoekt_hits:
                    if repo_lower not in hit.repo_name.lower():
                        continue
                    hit_file = hit.data.get("file", "")
                    if not hit_file or hit_file in seen_files:
                        continue
                    seen_files.add(hit_file)
                    hit.data["repo_id"] = repo_id
                    hit.data["symbol"] = hit.data.get("symbol", search_term)
                    hit.data["kind"] = hit.data.get("kind", "reference")
                    results.append(hit)
                    if len(results) >= 10:
                        break
            except Exception:
                log.debug("Zoekt fallback failed for understand %s", target, exc_info=True)

    # Rank results: exact-case matches first, generated files demoted (#3374)
    if results and query_target:
        results = _rank_understand_results(query_target, results)

    return results


async def impact(
    target: str,
    *,
    s3_client: Any,
    bucket: str,
    prefix: str,
    cross_repo: bool = False,
    zoekt_backend: Any | None = None,
    resolved_repo: str | None = None,
) -> list[SearchHit]:
    """Analyse what would be affected by changing a symbol, file, or pattern.

    Primary path: Neptune openCypher (transitive callers via [:CALLS*1..4]).
    Fallback: code-index.json from S3 when Neptune is unreachable or disabled.

    Parameters
    ----------
    target:
        Symbol or file to analyze impact for. Format: "repo_id/path" or "repo_id::symbol".
    s3_client:
        boto3 S3 client.
    bucket:
        S3 bucket name.
    prefix:
        S3 key prefix for code-indexes.
    cross_repo:
        If True, also search for cross-repo references via Zoekt.
    zoekt_backend:
        Optional ZoektSearchBackend for cross-repo search.

    Returns
    -------
    List of SearchHit representing callers/dependents of the target.
    """
    repo_id, query_target = _parse_resolved_target(target, resolved_repo)
    if not repo_id:
        return []

    # --- Neptune path (primary) ---
    neptune_results = await _impact_via_neptune(repo_id, query_target, cross_repo=cross_repo)
    if neptune_results is not None:
        return neptune_results

    # --- Fallback: code-index.json from S3 ---
    return await _impact_via_code_index(
        repo_id,
        query_target,
        target,
        s3_client=s3_client,
        bucket=bucket,
        prefix=prefix,
        cross_repo=cross_repo,
        zoekt_backend=zoekt_backend,
    )


async def _impact_via_neptune(
    repo_id: str, query_target: str, *, cross_repo: bool = False
) -> list[SearchHit] | None:
    """Attempt impact analysis via Neptune. Returns None if Neptune unavailable.

    Return semantics (Bug #1587 Fix — distinguish lookup miss from no callers):
    - None: Neptune not available OR symbol not found in Neptune → trigger S3 fallback
    - [] (empty list): symbol EXISTS in Neptune but has zero callers → true negative,
      do NOT fall back. Response should report source="neptune", verdict="no_callers".

    Catches NeptuneQueryError and falls back to S3 (returns None) so that
    query failures don't crash the verb handler. Bug #1611.
    """
    from . import neptune_client
    from .neptune_client import NeptuneQueryError

    if not neptune_client.neptune_enabled():
        return None

    if not neptune_client.neptune_available():
        return None

    # Resolve short repo name to full org/repo format for Neptune queries
    repo_id = neptune_client.resolve_repo_name(repo_id)

    try:
        return _impact_neptune_inner(neptune_client, repo_id, query_target, cross_repo=cross_repo)
    except NeptuneQueryError:
        log.error(
            "Neptune impact query error for %s / %s — falling back to S3",
            repo_id,
            query_target,
        )
        return None


def _impact_neptune_inner(
    neptune_client: Any,
    repo_id: str,
    query_target: str,
    *,
    cross_repo: bool = False,
) -> list[SearchHit] | None:
    """Inner logic for _impact_via_neptune (separated for NeptuneQueryError handling)."""

    # Parse symbol reference
    if "::" in query_target:
        file_part, symbol_name = query_target.rsplit("::", 1)
    elif "/" in query_target:
        # File path — impact on a file means impact on all symbols in it
        file_part = query_target
        symbol_name = ""
    else:
        # Bare symbol name
        file_part = ""
        symbol_name = query_target

    if not symbol_name:
        # File-level impact: get symbols in file, then query callers for each
        file_symbols = neptune_client.query_file_symbols(repo_id, file_part)
        if not file_symbols:
            return None  # Fall back — file not in Neptune

        results: list[SearchHit] = []
        for sym in file_symbols[:10]:  # Cap at 10 symbols to avoid explosion
            records = neptune_client.query_impact(repo_id, file_part, sym.get("name", ""))
            for rec in records:
                data: dict[str, Any] = {
                    "repo_id": rec.get("caller_repo", repo_id),
                    "file": rec.get("caller_file", ""),
                    "symbol": rec.get("caller_name", ""),
                    "kind": rec.get("caller_kind", ""),
                    "relationship": "calls",
                    "distance": rec.get("distance", 1),
                    "target": f"{file_part}::{sym.get('name', '')}",
                    "source": "neptune",
                }
                results.append(SearchHit(repo_name=rec.get("caller_repo", repo_id), data=data))
        # Return results (even empty []) — file exists in Neptune, this is authoritative
        return results

    # --- Symbol-level impact ---
    # First try direct query (works when file_part is non-empty or after #1587
    # fix which handles empty file in query_impact)
    records = neptune_client.query_impact(repo_id, file_part, symbol_name)

    # If no results and file was empty, try resolve_symbol to find the file
    if not records and not file_part:
        resolved = neptune_client.resolve_symbol(repo_id, symbol_name)
        if resolved:
            # Re-query with the resolved file path for a precise match
            file_part = resolved[0]["file"]
            symbol_name = resolved[0]["name"]
            records = neptune_client.query_impact(repo_id, file_part, symbol_name)

    # Determine whether the symbol exists at all (distinguishes "not found" from "no callers")
    if not records:
        exists = neptune_client.symbol_exists(repo_id, file_part, symbol_name)
        if not exists:
            # Symbol not in Neptune at all → fall back to S3
            log.debug(
                "impact: symbol %s::%s not found in Neptune repo %s, falling back",
                file_part,
                symbol_name,
                repo_id,
            )
            return None
        # Symbol exists but has no callers — this is a true negative from Neptune.
        # Return a metadata-only hit (NOT None, NOT empty []) so the server can
        # correctly report source="neptune" and verdict="no_callers". Bug #1587.
        log.debug(
            "impact: symbol %s::%s exists in Neptune repo %s but has no callers",
            file_part,
            symbol_name,
            repo_id,
        )
        # Return a sentinel hit that carries source="neptune" and a marker.
        # The server's verdict logic will see blast_radius=0 + source="neptune"
        # → verdict="no_callers" (not "symbol_not_found").
        sentinel_data: dict[str, Any] = {
            "repo_id": repo_id,
            "file": file_part,
            "symbol": symbol_name,
            "kind": "",
            "relationship": "none",
            "target": f"{file_part}::{symbol_name}",
            "source": "neptune",
            "_neptune_no_callers": True,
        }
        return [SearchHit(repo_name=repo_id, data=sentinel_data)]

    results: list[SearchHit] = []
    for rec in records:
        data: dict[str, Any] = {
            "repo_id": rec.get("caller_repo", repo_id),
            "file": rec.get("caller_file", ""),
            "symbol": rec.get("caller_name", ""),
            "kind": rec.get("caller_kind", ""),
            "relationship": "calls",
            "distance": rec.get("distance", 1),
            "target": f"{file_part}::{symbol_name}",
            "source": "neptune",
        }
        results.append(SearchHit(repo_name=rec.get("caller_repo", repo_id), data=data))

    # Cross-repo impact via symbol_id join (Neptune-native, NOT Zoekt name-match)
    if cross_repo and symbol_name:
        xrepo_records = neptune_client.query_cross_repo_impact(repo_id, file_part, symbol_name)
        for rec in xrepo_records:
            data = {
                "repo_id": rec.get("calling_repo", ""),
                "file": rec.get("calling_file", ""),
                "symbol": rec.get("calling_symbol", ""),
                "kind": rec.get("calling_kind", ""),
                "relationship": "cross_repo_reference",
                "target": f"{file_part}::{symbol_name}",
                "source": "neptune",
            }
            results.append(SearchHit(repo_name=rec.get("calling_repo", ""), data=data))

    return results


async def _impact_via_code_index(
    repo_id: str,
    query_target: str,
    target: str,
    *,
    s3_client: Any,
    bucket: str,
    prefix: str,
    cross_repo: bool = False,
    zoekt_backend: Any | None = None,
) -> list[SearchHit]:
    """Impact analysis via code-index.json fallback (original implementation)."""
    index = await load_code_index(repo_id, s3_client=s3_client, bucket=bucket, prefix=prefix)
    if not index:
        return []

    # Provenance from the index, not from the caller's target spelling (#5658).
    origin_repo = index_provenance(index, repo_id)

    raw_definitions = index.get("symbols", []) or index.get("definitions", [])
    definitions = [_normalize_symbol(d) for d in raw_definitions]
    call_graph = index.get("call_graph", {})

    results: list[SearchHit] = []

    # Find the target symbol(s)
    target_keys: list[str] = []
    for defn in definitions:
        symbol = defn["symbol"]
        file_path = defn["file"]
        if _matches_target(query_target, symbol, file_path):
            target_keys.append(f"{file_path}::{symbol}")

    # If target looks like a file path, include all symbols in that file
    if "/" in query_target and not target_keys:
        for defn in definitions:
            if defn["file"] == query_target:
                target_keys.append(f"{defn['file']}::{defn['symbol']}")

    # Find all callers of the target symbols from call_graph
    for key in target_keys:
        callers = _find_callers(key, call_graph)
        for caller_ref in callers:
            # Parse caller reference (format: "file::symbol")
            parts = caller_ref.split("::", 1)
            caller_file = parts[0] if parts else ""
            caller_symbol = parts[1] if len(parts) > 1 else ""

            data: dict[str, Any] = {
                "repo_id": origin_repo,
                "file": caller_file,
                "symbol": caller_symbol,
                "relationship": "calls",
                "target": key,
                "source": "code-index-fallback",
            }
            results.append(SearchHit(repo_name=origin_repo, data=data))

    # Fallback: if call_graph is empty/yielded nothing, use Zoekt to find intra-repo references
    if not results and zoekt_backend:
        symbol_name = (
            query_target.split("::")[-1] if "::" in query_target else query_target.split("/")[-1]
        )
        # For file paths, search for the stem (e.g. "content_router" from "content_router.py")
        if "." in symbol_name and "::" not in query_target:
            symbol_name = symbol_name.rsplit(".", 1)[0]
        try:
            # Search for references to the target symbol (no repo filter — Zoekt uses full URLs)
            zoekt_hits = await zoekt_backend.search(symbol_name, limit=30)
            # Build exclusion set: the target file path(s) where the symbol is defined
            repo_lower = repo_id.lower()
            exclude_files: set[str] = set()
            if "::" in query_target:
                # Symbol query: exclude file from target_keys
                for tk in target_keys:
                    exclude_files.add(tk.split("::")[0])
            else:
                exclude_files.add(query_target)
            # Also exclude files whose path contains the symbol as a filename component
            # (e.g., content_router.py for symbol ContentRouter)
            symbol_lower = symbol_name.lower().replace("-", "_")

            seen_files: set[str] = set()
            for hit in zoekt_hits:
                if repo_lower not in hit.repo_name.lower():
                    continue
                hit_file = hit.data.get("file", "")
                if not hit_file or hit_file in seen_files:
                    continue
                # Skip if this IS the definition file
                if hit_file in exclude_files:
                    continue
                # Skip if the filename matches the symbol (it's the definition, not a consumer)
                hit_stem = hit_file.split("/")[-1].rsplit(".", 1)[0].lower().replace("-", "_")
                if hit_stem == symbol_lower:
                    continue
                seen_files.add(hit_file)
                hit.data["relationship"] = "references"
                # Report the repo Zoekt actually matched, not the caller's
                # spelling of it — `repo_lower in hit.repo_name` is a substring
                # test, so the two can differ. `hit.repo_name` is left untouched
                # and remains what the ACL check authorises against.
                hit.data["repo_id"] = hit.repo_name or repo_id
                hit.data["file"] = hit_file
                hit.data["symbol"] = hit.data.get("symbol", "")
                results.append(hit)
        except Exception:
            log.debug("Zoekt intra-repo fallback failed for %s", target, exc_info=True)

    # Cross-repo search via Zoekt (if enabled and backend available)
    if cross_repo and zoekt_backend and query_target:
        # Search for the symbol name across all repos
        symbol_name = query_target.split("::")[-1] if "::" in query_target else query_target
        try:
            xrepo_hits = await zoekt_backend.search(symbol_name, limit=20)
            # Filter out hits from the same repo (already covered above)
            for hit in xrepo_hits:
                if hit.repo_name != repo_id:
                    hit.data["relationship"] = "cross_repo_reference"
                    results.append(hit)
        except Exception:
            log.warning("Cross-repo search failed for %s", target, exc_info=True)

    return results


def _filter_null_collect(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Filter out null/empty entries from Neptune collect() results.

    Neptune's OPTIONAL MATCH + collect(DISTINCT ...) can produce entries
    where all values are None (when no match exists). Remove those.
    """
    return [item for item in items if item and any(v is not None for v in item.values())]


def _parse_resolved_target(target: str, resolved_repo: str | None) -> tuple[str, str]:
    """Honor the Door's catalogued repository boundary; retain legacy API parsing."""
    if resolved_repo is None:
        return _parse_target(target)
    if target == resolved_repo:
        return resolved_repo, ""
    prefix = resolved_repo + "::"
    if target.startswith(prefix):
        return resolved_repo, target[len(prefix):]
    return "", ""


def _parse_target(target: str) -> tuple[str, str]:
    """Parse a target string into (repo_id, query_target).

    Supports both short and org-qualified repo names:
    - "repo-name/path/to/file.py" → ("repo-name", "path/to/file.py")
    - "repo-name/path/file.py::symbol" → ("repo-name", "path/file.py::symbol")
    - "repo-name::symbol" → ("repo-name", "symbol")
    - "org/repo/path/to/file.py" → ("org/repo", "path/to/file.py")
    - "org/repo::symbol" → ("org/repo", "symbol")
    - "org/repo/path/file.py::symbol" → ("org/repo", "path/file.py::symbol")

    Heuristic for the :: branch: when the part before :: has 2+ components,
    determines org/repo vs repo/file by checking whether the second component
    looks like a file (contains a dot extension). If not, first two are org/repo.

    Heuristic for the path branch: first component is always repo_id (short-name
    format used by the eval golden dataset — e.g., "CopilotKit/packages/react-core").
    """
    if not target:
        return ("", "")

    # Check for :: separator (symbol reference)
    if "::" in target:
        before_symbol, symbol = target.rsplit("::", 1)
        parts = before_symbol.split("/")
        if len(parts) >= 1:
            repo_id, remaining = _extract_repo_id_for_symbol(parts)
            if remaining:
                return (repo_id, f"{remaining}::{symbol}")
            return (repo_id, symbol)
        return ("", "")

    # Path-based target (no :: separator)
    parts = target.split("/")
    if len(parts) >= 1:
        repo_id, remaining = _extract_repo_id(parts)
        return (repo_id, remaining)

    return ("", "")


def _extract_repo_id(parts: list[str]) -> tuple[str, str]:
    """Extract repo_id from path components (path-based targets, no :: present).

    Uses heuristics to determine if repo_id is one or two components:
    - If first part looks like a domain (contains .), use first 3 (github.com/org/repo)
    - If exactly 2 components and last has no dot: org/repo (Bug #2405 fix)
    - Otherwise use first 1 (short repo name — most common for eval corpus)

    Note: for path-based targets (no ::) with 3+ components, the eval corpus
    convention is that the first component is always the repo short name
    (e.g., "CopilotKit/packages/react-core" where "CopilotKit" is the repo
    and "packages/react-core" is the path). The 2-component case with no dot
    is unambiguously org/repo (e.g., "HKUDS/Vibe-Trading") because a meaningful
    file/directory path requires an extension or deeper nesting.
    """
    if not parts:
        return ("", "")

    first = parts[0]

    # Domain prefix (e.g., "github.com/org/repo/file")
    if "." in first and len(parts) >= 3:
        repo_id = f"{parts[0]}/{parts[1]}/{parts[2]}"
        remaining = "/".join(parts[3:]) if len(parts) > 3 else ""
        return (repo_id, remaining)

    # Exactly 2 components, last has no dot: org/repo format (Bug #2405).
    # Rationale: a directory or file path always has a dot extension (e.g., "db.py")
    # or deeper nesting (3+ components like "repo/dir/file.py"). Two bare words
    # (e.g., "HKUDS/Vibe-Trading") are always org/repo. This mirrors the heuristic
    # already proven correct in _extract_repo_id_for_symbol (Bug #1635 fix).
    if len(parts) == 2 and "." not in parts[-1]:
        return ("/".join(parts), "")

    # Default: first component is the repo_id (short-name format)
    # This handles the common eval pattern: "CopilotKit/packages/react-core"
    # where "CopilotKit" is the repo and "packages/react-core" is the path
    repo_id = first
    remaining = "/".join(parts[1:]) if len(parts) > 1 else ""
    return (repo_id, remaining)


def _extract_repo_id_for_symbol(parts: list[str]) -> tuple[str, str]:
    """Extract repo_id from path components preceding a :: symbol separator.

    This variant is used when the target contains :: (symbol-qualified).
    The components in `parts` are from the portion BEFORE the :: separator.

    Key insight (Bug #1635 fix): if the LAST component has no dot (not a file),
    then ALL components before :: form the repo_id (either short name or org/repo).
    A file qualifier always ends with a dotted extension (e.g., "src/db.py").

    Heuristics:
    - 1 component: short repo name (e.g., "codegraph" from "codegraph::length")
    - 2 components, last has no dot: org/repo (e.g., "colbymchenry/codegraph")
    - 2 components, last has dot: repo/file (e.g., "myrepo/utils.py")
    - 3+ components, first has dot: domain/org/repo + optional path
    - 3+ components, last has no dot: all form repo_id (unusual but valid)
    - 3+ components, last has dot: contains a file path; use _extract_repo_id
      to split repo from file (first component = repo for eval compat, or first
      two = org/repo if second has no dot)
    """
    if not parts:
        return ("", "")

    first = parts[0]
    last = parts[-1]

    # Domain prefix (e.g., "github.com/org/repo/file")
    if "." in first and len(parts) >= 3:
        repo_id = f"{parts[0]}/{parts[1]}/{parts[2]}"
        remaining = "/".join(parts[3:]) if len(parts) > 3 else ""
        return (repo_id, remaining)

    # Single component: short repo name
    if len(parts) == 1:
        return (first, "")

    # Key heuristic: if the LAST component has NO dot, everything is repo_id.
    # Rationale: a file qualifier always has an extension (e.g., "db.py", "api.ts").
    # So "org/repo" (no dots) = repo_id, while "repo/file.py" = repo + file.
    if "." not in last:
        # All components form the repo_id (e.g., "colbymchenry/codegraph")
        return ("/".join(parts), "")

    # Last component has a dot — it's a file path. Need to find where repo ends.
    # Use the same logic as _extract_repo_id for the path portion.
    return _extract_repo_id(parts)


def _matches_target(query_target: str, symbol: str, file_path: str) -> bool:
    """Check if a definition matches the query target."""
    if not query_target:
        return False

    # Exact symbol match
    if query_target == symbol:
        return True

    # Exact file path match
    if query_target == file_path:
        return True

    # File path suffix match (e.g., "compress.py" matches "headroom/compress.py")
    if file_path.endswith("/" + query_target) or file_path.endswith(query_target):
        return True

    # Directory prefix match (e.g., "packages/react-core" matches "packages/react-core/src/hooks.ts")
    if "/" in query_target and file_path.startswith(query_target + "/"):
        return True

    # Partial match (symbol contains target or target contains symbol)
    if query_target.lower() in symbol.lower():
        return True

    # "file::symbol" format
    if "::" in query_target:
        file_part, sym_part = query_target.rsplit("::", 1)
        if file_path.endswith(file_part) and sym_part == symbol:
            return True

    return False


def _find_callers(target_key: str, call_graph: dict[str, list[str]]) -> list[str]:
    """Find all symbols that call the target (reverse lookup in call graph)."""
    callers: list[str] = []
    for caller, callees in call_graph.items():
        if target_key in callees:
            callers.append(caller)
    return callers


# ---------------------------------------------------------------------------
# Symbol resolution ranking helpers (#3374)
# ---------------------------------------------------------------------------

# File patterns indicating generated/stub code — demoted as a tiebreaker.
_GENERATED_FILE_PATTERNS = (
    "_pb2.py",
    "_pb2_grpc.py",
    ".pb.go",
    "_grpc.pb.go",
    ".generated.",
    "_generated.",
    "/generated/",
    "/gen/",
)


def _is_generated_file(file_path: str) -> bool:
    """Return True if file_path matches a generated-code pattern."""
    lower = file_path.lower()
    return any(pat in lower for pat in _GENERATED_FILE_PATTERNS)


def _symbol_match_score(query: str, candidate_name: str, file_path: str) -> int:
    """Score a candidate symbol match against the query.

    Higher scores = better match. Used for ranking, not filtering.

    Scoring tiers:
    - 200: exact-case + exact-name match
    - 150: case-insensitive exact-name match
    - 100: exact-case substring match (query is a substring of candidate)
    - 50:  case-insensitive substring match

    Tiebreaker: generated-file candidates get -10 penalty (demotes them
    below hand-written sources at the same tier, but does NOT filter them out).
    """
    score = 0
    query_lower = query.lower()
    candidate_lower = candidate_name.lower()

    if candidate_name == query:
        # Exact case + exact name
        score = 200
    elif candidate_lower == query_lower:
        # Case-insensitive exact name
        score = 150
    elif query in candidate_name:
        # Exact-case substring
        score = 100
    elif query_lower in candidate_lower:
        # Case-insensitive substring
        score = 50
    else:
        score = 0

    # Tiebreaker: demote generated files
    if _is_generated_file(file_path):
        score -= 10

    return score


def _rank_resolve_results(query: str, results: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Rank resolve_symbol results by match quality.

    Sorts in-place and returns the sorted list for convenience.
    Exact-case matches outrank case-insensitive; generated files are demoted.
    """
    results.sort(
        key=lambda r: _symbol_match_score(query, r.get("name", ""), r.get("file", "")),
        reverse=True,
    )
    return results


def _rank_understand_results(query: str, results: list["SearchHit"]) -> list["SearchHit"]:
    """Rank understand verb results by match quality + generated-file demotion.

    Used after query_understand returns multiple symbols (bare-symbol path)
    and after code-index fallback collects all matches.
    """
    results.sort(
        key=lambda hit: _symbol_match_score(
            query,
            hit.data.get("symbol", ""),
            hit.data.get("file", ""),
        ),
        reverse=True,
    )
    return results
