"""Admit bounded pages into an invisible publication, then commit atomically."""

import asyncio
import json
import uuid

from adp_platform_common.understanding_paging import (
    MAX_PAGE_BYTES,
    PublicationBegin,
    PublicationCommit,
    PublicationIdentity,
    PublicationPage,
    content_digest,
)
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.exc import IntegrityError

from src.knowledge import product_storage
from src.knowledge.ingestion_authority import deny
from src.knowledge.understanding_admission import verified_objects


def identity(body):
    return {key: getattr(body, key) for key in PublicationIdentity.model_fields}


def conflict(message):
    return HTTPException(409, message)


async def command(db, authority, operation, arguments):
    models = {"begin": PublicationBegin, "page": PublicationPage, "commit": PublicationCommit}
    if operation not in models or not authority.tenant_id or not authority.product_id:
        raise deny()
    try:
        body = models[operation].model_validate(arguments)
    except ValidationError:
        raise HTTPException(422, "Invalid paged publication") from None
    if body.binding_generation != (authority.product_source or {}).get("binding_generation", 1):
        raise deny()
    scope = {"asset": authority.asset_id, "attempt": authority.attempt_id, "tenant": authority.tenant_id, "product": authority.product_id}
    asset = (
        await db.execute(
            text("""SELECT id FROM knowledge_assets
        WHERE id=CAST(:asset AS uuid) AND ingestion_attempt_id=CAST(:attempt AS uuid)
          AND tenant_id=:tenant AND product_id=:product AND status!='removed'
        FOR UPDATE"""),
            scope,
        )
    ).first()
    if asset is None:
        raise deny()
    if operation == "begin":
        return await begin(db, authority, body, scope)
    publication = (
        (
            await db.execute(
                text("""SELECT * FROM understanding_publications
        WHERE id=CAST(:publication AS uuid) AND asset_id=CAST(:asset AS uuid)
          AND attempt_id=CAST(:attempt AS uuid) AND tenant_id=:tenant AND product_id=:product
        FOR UPDATE"""),
                {**scope, "publication": body.publication_id},
            )
        )
        .mappings()
        .first()
    )
    if (
        publication is None
        or not publication["staging_manifest"]
        or any(publication[key] != value for key, value in identity(body).items() if key != "schema_version")
    ):
        raise deny()
    if operation == "page":
        return await page(db, authority, body, arguments["records"], publication)
    return await commit(db, body, publication, scope)


async def begin(db, authority, body, scope):
    storage = await product_storage.load_storage(db, authority.tenant_id, authority.product_id)
    if any(ref.bucket != storage.bucket or not authority.permits_object(ref.object_key) for ref in body.artifacts):
        raise deny()
    manifest = {"identity": identity(body), "pages": [page.model_dump() for page in body.pages]}
    artifacts = [ref.model_dump() for ref in body.artifacts]
    prior = (
        (
            await db.execute(
                text("""SELECT id, state, staging_manifest, artifact_manifest
        FROM understanding_publications WHERE asset_id=CAST(:asset AS uuid)
          AND attempt_id=CAST(:attempt AS uuid) AND tenant_id=:tenant AND product_id=:product
          AND producer='structure' AND staging_manifest IS NOT NULL FOR UPDATE"""),
                scope,
            )
        )
        .mappings()
        .first()
    )
    if prior:
        if prior["staging_manifest"] != manifest or prior["artifact_manifest"] != artifacts:
            raise conflict("Publication differs from this attempt's original manifest")
        return {"publication_id": str(prior["id"]), "state": prior["state"]}
    publication = uuid.uuid4()
    await db.execute(
        text("""INSERT INTO understanding_publications
        (id, tenant_id, product_id, asset_id, attempt_id, binding_generation, source_revision,
         source_hash, producer, producer_version, configuration_revision, state, artifact_manifest, staging_manifest)
        VALUES (:id, :tenant, :product, CAST(:asset AS uuid), CAST(:attempt AS uuid), :binding_generation,
         :source_revision, :source_hash, :producer, :producer_version, :configuration_revision,
         'staging', CAST(:artifacts AS jsonb), CAST(:manifest AS jsonb))"""),
        {**scope, **identity(body), "id": publication, "artifacts": json.dumps(artifacts), "manifest": json.dumps(manifest)},
    )
    return {"publication_id": str(publication), "state": "staging"}


async def page(db, authority, body, raw_records, publication):
    raw = json.dumps(raw_records, sort_keys=True, separators=(",", ":"), ensure_ascii=True).encode()
    descriptor = {"sha256": content_digest(raw_records), "record_count": len(body.records), "byte_count": len(raw)}
    expected = publication["staging_manifest"]["pages"]
    if len(raw) > MAX_PAGE_BYTES or body.page_index >= len(expected) or descriptor != expected[body.page_index]:
        raise conflict("Publication page differs from the original manifest")
    params = {"publication": publication["id"], "page": body.page_index}
    prior = (
        (
            await db.execute(
                text("""SELECT sha256, record_count, byte_count FROM understanding_publication_pages
        WHERE publication_id=:publication AND page_index=:page"""),
                params,
            )
        )
        .mappings()
        .first()
    )
    if prior:
        if dict(prior) != descriptor:
            raise conflict("Publication page was already admitted with different content")
        return {"publication_id": str(publication["id"]), "page_index": body.page_index, "state": "admitted"}
    if publication["state"] != "staging":
        raise conflict("Publication no longer accepts pages")
    artifacts = {tuple(ref[key] for key in ("bucket", "object_key", "version_id", "sha256")): ref for ref in publication["artifact_manifest"]}
    used = set()
    for row in body.records:
        if (
            row.kind not in {"entity", "edge"}
            or row.origin != "extracted"
            or row.native_ref.tenant_id != authority.tenant_id
            or row.native_ref.product_id != authority.product_id
            or row.native_ref.source_id != authority.asset_id
            or row.native_ref.native_revision != body.source_revision
        ):
            raise deny()
        for ref in row.evidence_refs:
            key = (ref.bucket, ref.object_key, ref.version_id, ref.sha256)
            if key not in artifacts:
                raise deny()
            used.add(key)
    if len(used) > 4:
        raise HTTPException(422, "A publication page may cite at most four evidence objects")
    from adp_platform_common.understanding import ArtifactReference

    storage = await product_storage.load_storage(db, authority.tenant_id, authority.product_id)
    sizes = await asyncio.to_thread(verified_objects, authority, storage, [ArtifactReference(**artifacts[key]) for key in sorted(used)])
    if any(ref.end > sizes[(ref.bucket, ref.object_key, ref.version_id)] for row in body.records for ref in row.evidence_refs):
        raise HTTPException(422, "Evidence span exceeds the admitted object")
    values = [
        {
            "publication": publication["id"],
            "record": row.record_id,
            "kind": row.kind,
            "revision": row.record_revision,
            "native": row.native_ref.model_dump_json(),
            "payload": json.dumps(row.payload),
            "evidence": json.dumps([ref.model_dump() for ref in row.evidence_refs]),
            "origin": row.origin,
            "coverage": json.dumps(row.coverage),
            "from_id": row.from_id,
            "to_id": row.to_id,
            "relation_type": row.relation_type,
        }
        for row in body.records
    ]
    try:
        async with db.begin_nested():
            await db.execute(
                text("""INSERT INTO understanding_records
                (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs,
                 origin, coverage, from_id, to_id, relation_type)
                VALUES (:publication, :record, :kind, :revision, CAST(:native AS jsonb), CAST(:payload AS jsonb),
                 CAST(:evidence AS jsonb), :origin, CAST(:coverage AS jsonb), :from_id, :to_id, :relation_type)"""),
                values,
            )
    except IntegrityError:
        raise conflict("A record occurs in more than one publication page") from None
    await db.execute(
        text("""INSERT INTO understanding_publication_pages
        (publication_id, page_index, sha256, record_count, byte_count)
        VALUES (:publication, :page, :sha256, :record_count, :byte_count)"""),
        {**params, **descriptor},
    )
    return {"publication_id": str(publication["id"]), "page_index": body.page_index, "state": "admitted"}


async def commit(db, body, publication, scope):
    if publication["state"] == "current":
        return {"publication_id": str(publication["id"]), "state": "admitted"}
    if publication["state"] != "staging":
        raise conflict("Publication is no longer current or staging")
    pages = (
        (
            await db.execute(
                text("""SELECT sha256, record_count, byte_count
        FROM understanding_publication_pages WHERE publication_id=:id ORDER BY page_index"""),
                {"id": publication["id"]},
            )
        )
        .mappings()
        .all()
    )
    if [dict(page) for page in pages] != publication["staging_manifest"]["pages"]:
        raise conflict("Publication is missing one or more admitted pages")
    dangling = await db.scalar(
        text("""SELECT 1 FROM understanding_records edge
        LEFT JOIN understanding_records source ON source.publication_id=edge.publication_id
          AND source.record_id=edge.from_id AND source.kind='entity'
        LEFT JOIN understanding_records target ON target.publication_id=edge.publication_id
          AND target.record_id=edge.to_id AND target.kind='entity'
        WHERE edge.publication_id=:id AND edge.kind='edge'
          AND (source.record_id IS NULL OR target.record_id IS NULL) LIMIT 1"""),
        {"id": publication["id"]},
    )
    if dangling:
        raise conflict("Publication contains a call with an unadmitted endpoint")
    existing = await db.scalar(
        text("""SELECT id FROM understanding_publications
        WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
          AND binding_generation=:binding_generation AND source_revision=:source_revision
          AND source_hash=:source_hash AND producer=:producer AND producer_version=:producer_version
          AND configuration_revision=:configuration_revision AND state!='staging' LIMIT 1"""),
        {**scope, **identity(body)},
    )
    if existing:
        raise conflict("This source identity already has an immutable publication")
    await db.execute(
        text("""UPDATE understanding_publications SET state='superseded', updated_at=NOW()
        WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
          AND producer='structure' AND state='current'"""),
        scope,
    )
    await db.execute(
        text("""UPDATE understanding_publications SET state='current', updated_at=NOW()
        WHERE id=:id AND state='staging'"""),
        {"id": publication["id"]},
    )
    return {"publication_id": str(publication["id"]), "state": "admitted"}
