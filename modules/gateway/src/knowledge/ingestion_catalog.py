"""Bounded ingestion catalog commands. No SQL or row selector comes from a worker."""

from __future__ import annotations

import asyncio
import json
import re
import uuid

from sqlalchemy import text

from src.knowledge.ingestion_authority import IngestionAuthority, deny

STAGES = frozenset(
    {
        "clone",
        "cgc_structural",
        "scip_structural",
        "embed_vectors",
        "sbom_source",
        "sbom_image",
        "deepwiki",
        "zoekt_index",
        "graphrag",
        "fetch",
        "convert",
        "s3_upload",
    }
)


async def repository(db, authority: IngestionAuthority):
    if authority.asset_type != "repo" or authority.registered_only:
        return None
    row = (
        (
            await db.execute(
                text("""SELECT id, repo_name, tenant_id, owner_sub, allowed_principals,
        acl_public_verified FROM repositories WHERE repo_name=:repo FOR UPDATE"""),
                {"repo": authority.source},
            )
        )
        .mappings()
        .first()
    )
    if row is None or (row["tenant_id"], row["owner_sub"]) != (authority.tenant_id, authority.owner_sub):
        raise deny()
    collision = (
        await db.execute(
            text("""SELECT 1 FROM repositories
        WHERE replace(repo_name,'/','-')=:name AND repo_name<>:repo
          AND tenant_id IS NOT DISTINCT FROM :tenant
          AND owner_sub IS NOT DISTINCT FROM :owner LIMIT 1"""),
            {"name": authority.source.replace("/", "-"), "repo": authority.source, "tenant": authority.tenant_id, "owner": authority.owner_sub},
        )
    ).first()
    if collision is not None:
        raise deny()  # Legacy flattened filenames must not confer another repo's authority.
    return row


async def catalog_command(db, authority: IngestionAuthority, command: str, args: dict):
    """Execute only commands used by db.py, always under canonical asset scope."""
    run_id = authority.run_id
    if "run_id" in args and str(args["run_id"]) != run_id:
        raise deny()
    if "repo" in args and args["repo"] != authority.tracking_source:
        raise deny()
    repo = await repository(db, authority)
    repo_id = str(repo["id"]) if repo else None
    if "repo_id" in args and args["repo_id"] != repo_id:
        raise deny()
    if command == "ensure_repo_exists":
        if repo is None or args.get("org_repo") != authority.source or args.get("git_url") != f"https://github.com/{authority.source}":
            raise deny()
        # ACLs and ownership are created/refreshed by trusted admission, never by
        # the parser. Ignore no worker-provided replacement silently.
        if args.get("tenant_id") != authority.tenant_id or args.get("owner_sub") != authority.owner_sub:
            raise deny()
        if args.get("allowed_principals") is not None and args["allowed_principals"] != repo["allowed_principals"]:
            raise deny()
        return repo_id
    if command == "create_index_run":
        sha = args.get("commit_sha")
        if sha is not None and not re.fullmatch(r"[a-fA-F0-9]{40}", sha):
            raise deny()
        await db.execute(
            text("""INSERT INTO index_runs (id, repo_id, started_at, status, commit_sha)
            VALUES (CAST(:id AS uuid), CAST(:repo_id AS uuid), NOW(), 'running', :sha)
            ON CONFLICT (id) DO NOTHING"""),
            {"id": run_id, "repo_id": repo_id, "sha": sha},
        )
        return run_id
    if command == "should_skip_stage":
        # A new attempt must re-verify its own outputs. A previous asset's SHA
        # or telemetry cannot grant authority or suppress this attempt's work.
        return False
    if command == "checkpoint_stage":
        from dataclasses import replace

        from adp_platform_common.understanding import ArtifactReference
        from pydantic import ValidationError

        from src.knowledge import product_storage
        from src.knowledge.understanding_admission import verified_objects

        stage = args.get("stage")
        if not authority.product_id or stage not in {"scip_structural", "deepwiki"}:
            raise deny()
        if args.get("producer") != {"scip_structural": "structure", "deepwiki": "documentation"}[stage]:
            raise deny()
        if not re.fullmatch(r"[a-f0-9]{64}", str(args.get("source_hash") or "")):
            raise deny()
        plan = await db.scalar(
            text("""SELECT metadata->'context_plan' FROM knowledge_assets
            WHERE id=CAST(:asset AS uuid) AND tenant_id=:tenant AND product_id=:product
              AND ingestion_attempt_id=CAST(:attempt AS uuid) AND status!='removed'"""),
            {
                "asset": authority.asset_id,
                "tenant": authority.tenant_id,
                "product": authority.product_id,
                "attempt": authority.attempt_id,
            },
        )
        if (
            not plan
            or any(
                plan.get(key) != args.get(key)
                for key in (
                    "binding_generation",
                    "source_revision",
                    "configuration_revision",
                )
            )
            or plan.get("configuration", {}).get("engines", {}).get(args["producer"]) != args.get("producer_version")
        ):
            raise deny()
        implementation = args.get("implementation_sha256")
        if implementation is not None and (stage != "deepwiki" or not re.fullmatch(r"[a-f0-9]{64}", str(implementation))):
            raise deny()
        dependencies = args.get("dependencies", {})
        if stage == "scip_structural" and dependencies != {}:
            raise deny()
        if stage == "deepwiki":
            if not isinstance(dependencies, dict) or set(dependencies) - {"structure"}:
                raise deny()
            # This checkpoint precedes model generation even on a cache miss.
            # Refuse absent publication storage before spending on a guide.
            await product_storage.load_storage(db, authority.tenant_id, authority.product_id)
            structure = None
            if plan["configuration"]["capabilities"]["structure"] or plan["configuration"]["capabilities"]["impact"]:
                structure = await db.scalar(
                    text("""SELECT id FROM understanding_publications
                    WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
                      AND state='current'
                      AND binding_generation=:generation AND source_revision=:revision AND source_hash=:hash
                      AND producer='structure' AND producer_version=:version
                      AND configuration_revision=:configuration"""),
                    {
                        "tenant": authority.tenant_id,
                        "product": authority.product_id,
                        "asset": authority.asset_id,
                        "generation": args["binding_generation"],
                        "revision": args["source_revision"],
                        "hash": args["source_hash"],
                        "version": plan["configuration"]["engines"]["structure"],
                        "configuration": args["configuration_revision"],
                    },
                )
            if dependencies != ({"structure": str(structure)} if structure else {}):
                return None
        row = (
            (
                await db.execute(
                    text("""SELECT id, attempt_id, artifact_manifest FROM understanding_publications
            WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
              AND state='current'
              AND binding_generation=:generation AND source_revision=:revision AND source_hash=:hash
              AND producer=:producer AND producer_version=:version AND configuration_revision=:configuration"""),
                    {
                        "tenant": authority.tenant_id,
                        "product": authority.product_id,
                        "asset": authority.asset_id,
                        "generation": args.get("binding_generation"),
                        "revision": args.get("source_revision"),
                        "hash": args.get("source_hash"),
                        "producer": args["producer"],
                        "version": args.get("producer_version"),
                        "configuration": args.get("configuration_revision"),
                    },
                )
            )
            .mappings()
            .first()
        )
        if row is None:
            return None
        if stage == "deepwiki":
            previous = await db.scalar(
                text("""SELECT metrics FROM index_run_stages
                WHERE run_id=CAST(:run AS uuid) AND metrics->>'publication_id'=:publication
                  AND stage='deepwiki' AND status='verified'
                ORDER BY verified_at DESC LIMIT 1"""),
                {"run": str(uuid.uuid5(uuid.UUID(str(row["attempt_id"])), authority.asset_id)), "publication": str(row["id"])},
            )
            if previous is None:
                if str(row["attempt_id"]) != authority.attempt_id:
                    return None
                recorded = await db.scalar(
                    text("""SELECT COUNT(*) > 0 AND BOOL_AND(
                        payload ? 'dependencies' AND payload->'dependencies'=CAST(:dependencies AS jsonb)
                        AND payload->>'implementation_sha256' IS NOT DISTINCT FROM CAST(:implementation AS text))
                    FROM understanding_records WHERE publication_id=CAST(:publication AS uuid) AND kind='item'"""),
                    {"publication": str(row["id"]), "dependencies": json.dumps(dependencies), "implementation": implementation},
                )
                if not recorded:
                    return None
            elif (
                previous.get("implementation_sha256") != implementation
                or previous.get("publication_id") != str(row["id"])
                or ({"structure": previous["structure_publication_id"]} if previous.get("structure_publication_id") else {}) != dependencies
            ):
                return None
        try:
            artifacts = [ArtifactReference.model_validate(value) for value in row["artifact_manifest"]]
        except (ValidationError, TypeError):
            raise deny() from None
        storage = await product_storage.load_storage(db, authority.tenant_id, authority.product_id)
        for artifact in artifacts:
            origin = re.search(r"/attempts/([a-f0-9]{8}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{4}-[a-f0-9]{12})/", artifact.object_key)
            if origin is None:
                raise deny()
            artifact_authority = replace(authority, attempt_id=origin.group(1))
            await asyncio.to_thread(verified_objects, artifact_authority, storage, [artifact])
        await db.execute(
            text("UPDATE understanding_publications SET attempt_id=CAST(:attempt AS uuid),updated_at=NOW() WHERE id=CAST(:id AS uuid)"),
            {"id": str(row["id"]), "attempt": authority.attempt_id},
        )
        stage_id = str(uuid.uuid5(uuid.UUID(run_id), stage))
        await db.execute(
            text("""INSERT INTO index_run_stages
            (id,run_id,repo,stage,status,attempts,started_at,completed_at,verified_at,artifact_ref,metrics)
            SELECT CAST(:stage_id AS uuid), id, :repo, :stage, 'verified', 1, NOW(), NOW(), NOW(),
                   :publication, CAST(:metrics AS jsonb)
            FROM index_runs WHERE id=CAST(:run AS uuid) AND status IN ('running','incomplete')
            ON CONFLICT (id) DO UPDATE SET status='verified',completed_at=NOW(),verified_at=NOW(),
                artifact_ref=EXCLUDED.artifact_ref,metrics=EXCLUDED.metrics,error=NULL"""),
            {
                "stage_id": stage_id,
                "repo": authority.tracking_source,
                "stage": stage,
                "publication": str(row["id"]),
                "run": run_id,
                "metrics": json.dumps(
                    {
                        "source_revision": args["source_revision"],
                        "source_hash": args["source_hash"],
                        "producer_version": args["producer_version"],
                        "configuration_revision": args["configuration_revision"],
                        "binding_generation": args["binding_generation"],
                        "publication_id": str(row["id"]),
                        **({"implementation_sha256": implementation} if implementation is not None else {}),
                        **({"structure_publication_id": dependencies["structure"]} if dependencies else {}),
                    }
                ),
            },
        )
        return {"publication_id": str(row["id"]), "artifacts": [artifact.model_dump() for artifact in artifacts]}
    if command in {"start_stage", "skip_stage"}:
        stage = args.get("stage")
        if stage not in STAGES:
            raise deny()
        stage_id = str(uuid.uuid5(uuid.UUID(run_id), stage))
        await db.execute(
            text("""INSERT INTO index_run_stages
            (id,run_id,repo,stage,status,attempts,started_at,worker_pod,error,completed_at)
            SELECT CAST(:id AS uuid),id,:repo,:stage,:status,1,NOW(),:pod,:reason,
                   CASE WHEN :status='skipped' THEN NOW() ELSE NULL END
            FROM index_runs WHERE id=CAST(:run_id AS uuid)
            ON CONFLICT (id) DO UPDATE SET status=EXCLUDED.status, attempts=index_run_stages.attempts+1,
                started_at=NOW(), completed_at=EXCLUDED.completed_at, error=EXCLUDED.error,
                artifact_ref=NULL, verified_at=NULL, metrics=NULL"""),
            {
                "id": stage_id,
                "run_id": run_id,
                "repo": authority.tracking_source,
                "stage": stage,
                "status": "skipped" if command == "skip_stage" else "running",
                "pod": str(args.get("worker_pod") or "")[:253],
                "reason": str(args.get("reason") or "")[:2000],
            },
        )
        return stage_id
    if command in {"verify_stage", "fail_stage"}:
        stage_id = args.get("stage_id")
        if stage_id not in {str(uuid.uuid5(uuid.UUID(run_id), s)) for s in STAGES}:
            raise deny()
        await db.execute(
            text("""UPDATE index_run_stages SET status=:status, completed_at=NOW(),
            verified_at=CASE WHEN :status='verified' THEN NOW() ELSE NULL END,
            artifact_ref=:artifact, error=:error, metrics=CAST(:metrics AS jsonb)
            WHERE id=CAST(:id AS uuid) AND run_id=CAST(:run AS uuid)"""),
            {
                "id": stage_id,
                "run": run_id,
                "status": "verified" if command == "verify_stage" else "failed",
                "artifact": str(args.get("artifact_ref") or "")[:2048],
                "error": str(args.get("error") or "")[:2000],
                "metrics": json.dumps(args.get("metrics")),
            },
        )
        return None
    if command == "complete_index_run":
        await db.execute(
            text("""UPDATE index_runs SET completed_at=NOW(),
            duration_ms=(EXTRACT(EPOCH FROM (NOW()-started_at))*1000)::int,
            status=CASE
              WHEN EXISTS (SELECT 1 FROM index_run_stages WHERE run_id=index_runs.id AND status='failed') THEN 'partial'
              WHEN EXISTS (SELECT 1 FROM index_run_stages WHERE run_id=index_runs.id)
                AND NOT EXISTS (SELECT 1 FROM index_run_stages WHERE run_id=index_runs.id AND status NOT IN ('verified','skipped')) THEN 'complete'
              ELSE 'incomplete' END
            WHERE id=CAST(:id AS uuid)"""),
            {"id": run_id},
        )
        return None
    if command == "upsert_dependencies":
        records = args.get("records")
        if repo_id is None or not isinstance(records, list) or len(records) > 10000:
            raise deny()
        for record in records:
            coordinate = record.get("package_url")
            if not isinstance(coordinate, str) or not coordinate or len(coordinate) > 512 or record.get("source", "code") != "code":
                raise deny()
            await db.execute(
                text("""INSERT INTO dependencies
                (repo_id,package_coordinate,version,is_transitive,source,base_image)
                VALUES(CAST(:repo_id AS uuid),:coordinate,:version,:transitive,'code',NULL)
                ON CONFLICT (repo_id,package_coordinate,source) DO UPDATE
                SET version=EXCLUDED.version,is_transitive=EXCLUDED.is_transitive"""),
                {
                    "repo_id": repo_id,
                    "coordinate": coordinate,
                    "version": str(record.get("package_version") or "")[:128],
                    "transitive": record.get("is_transitive") is True,
                },
            )
        return len(records)
    if command == "update_repo_sbom_status":
        if repo_id is None or args.get("image_status") is not None:
            raise deny()
        status, sha = args.get("source_status"), args.get("last_source_sha")
        if status not in {None, "complete", "failed", "pending"} or (sha and not re.fullmatch(r"[a-fA-F0-9]{40}", sha)):
            raise deny()
        await db.execute(
            text("""UPDATE repositories SET sbom_status=COALESCE(:status,sbom_status),
            last_indexed_sha=COALESCE(:sha,last_indexed_sha),updated_at=NOW() WHERE id=CAST(:id AS uuid)"""),
            {"status": status, "sha": sha, "id": repo_id},
        )
        return None
    raise deny()
