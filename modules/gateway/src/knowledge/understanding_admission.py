"""Transactional Product understanding admission through existing ingestion authority."""

import asyncio
import hashlib
import json
import re
import uuid

from adp_platform_common.understanding import UnderstandingAdmission
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import text

from src.knowledge import product_storage
from src.knowledge.ingestion_authority import deny


def verified_objects(authority, storage, artifacts):
    sizes = {}
    for artifact in artifacts:
        if artifact.bucket != storage.bucket or not authority.permits_object(artifact.object_key):
            raise deny()
        client, head = product_storage.read_session(storage, artifact.object_key, version=artifact.version_id)
        if head.get("VersionId") != artifact.version_id or head.get("ContentLength", 0) > 4 * 1024 * 1024:
            raise HTTPException(422, "Understanding artifact version or size differs")
        response = client.get_object(Bucket=artifact.bucket, Key=artifact.object_key, VersionId=artifact.version_id)
        body = response["Body"]
        try:
            content = body.read(4 * 1024 * 1024 + 1)
        finally:
            body.close()
        if (
            len(content) > 4 * 1024 * 1024
            or response.get("VersionId") != artifact.version_id
            or hashlib.sha256(content).hexdigest() != artifact.sha256
        ):
            raise HTTPException(422, "Understanding artifact version or digest differs")
        sizes[(artifact.bucket, artifact.object_key, artifact.version_id)] = len(content)
    return sizes


async def admit(db, authority, arguments):
    if not authority.product_id or not authority.tenant_id:
        raise deny()
    try:
        body = UnderstandingAdmission.model_validate(arguments)
    except ValidationError:
        raise HTTPException(422, "Invalid understanding admission shape") from None
    if any(record.kind == "annotation" for record in body.records):
        raise HTTPException(422, "Corrections require the versioned correction endpoint")
    if body.binding_generation != (authority.product_source or {}).get("binding_generation", 1) or any(
        record.native_ref.tenant_id != authority.tenant_id
        or record.native_ref.product_id != authority.product_id
        or record.native_ref.source_id != authority.asset_id
        or record.native_ref.native_revision != body.source_revision
        for record in body.records
    ):
        raise deny()
    storage = await product_storage.load_storage(db, authority.tenant_id, authority.product_id)
    sizes = await asyncio.to_thread(verified_objects, authority, storage, body.artifacts)
    if any(
        reference.end > sizes[(reference.bucket, reference.object_key, reference.version_id)]
        for record in body.records
        for reference in record.evidence_refs
    ):
        raise HTTPException(422, "Evidence span exceeds the admitted object")
    asset = (
        await db.execute(
            text("""SELECT id FROM knowledge_assets
        WHERE id=CAST(:asset AS uuid) AND tenant_id=:tenant AND product_id=:product
        AND ingestion_attempt_id=CAST(:attempt AS uuid) AND status!='removed'
        FOR UPDATE"""),
            {"asset": authority.asset_id, "tenant": authority.tenant_id, "product": authority.product_id, "attempt": authority.attempt_id},
        )
    ).first()
    if asset is None:
        raise deny()
    dependencies = {}
    if body.producer == "documentation":
        values = [record.payload.get("dependencies", {}) for record in body.records]
        if (
            not values
            or any(not isinstance(value, dict) or set(value) - {"structure"} for value in values)
            or any(value != values[0] for value in values)
        ):
            raise HTTPException(422, "Guide records must agree on their structure dependency")
        dependencies = values[0]
        structure = await db.scalar(
            text("""SELECT id::text FROM understanding_publications
            WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
              AND binding_generation=:generation AND source_revision=:revision AND source_hash=:hash
              AND configuration_revision=:config AND producer='structure' AND state='current'"""),
            {
                "tenant": authority.tenant_id,
                "product": authority.product_id,
                "asset": authority.asset_id,
                "generation": body.binding_generation,
                "revision": body.source_revision,
                "hash": body.source_hash,
                "config": body.configuration_revision,
            },
        )
        if dependencies != ({"structure": structure} if structure else {}):
            raise HTTPException(409, "Guide dependency is not the current source structure publication")
        implementations = [record.payload.get("implementation_sha256") for record in body.records]
        if any(value is not None and (not isinstance(value, str) or not re.fullmatch(r"[a-f0-9]{64}", value)) for value in implementations) or any(
            value != implementations[0] for value in implementations
        ):
            raise HTTPException(422, "Guide records must agree on their generator implementation")
        if implementations[0] is not None:
            # The generator is also a publication dependency. Keep this
            # server-derived identity separate from the structure references
            # in record payloads; identical source/configuration can then gain
            # a new guide without mutating the prior immutable admission.
            dependencies = {**dependencies, "documentation_implementation": implementations[0]}

    source = (
        (
            await db.execute(
                text("""SELECT id, artifact_manifest FROM understanding_publications
        WHERE tenant_id=:tenant AND product_id=:product AND asset_id=CAST(:asset AS uuid)
        AND binding_generation=:generation AND source_revision=:revision AND source_hash=:hash
        AND producer=:producer AND producer_version=:version AND configuration_revision=:config
        AND dependencies=CAST(:dependencies AS jsonb) AND state!='staging'"""),
                {
                    "tenant": authority.tenant_id,
                    "product": authority.product_id,
                    "asset": authority.asset_id,
                    "generation": body.binding_generation,
                    "revision": body.source_revision,
                    "hash": body.source_hash,
                    "producer": body.producer,
                    "version": body.producer_version,
                    "config": body.configuration_revision,
                    "dependencies": json.dumps(dependencies),
                },
            )
        )
        .mappings()
        .first()
    )
    manifest = [artifact.model_dump() for artifact in body.artifacts]
    if source:
        persisted = (
            (
                await db.execute(
                    text("""SELECT record_id, kind, record_revision, native_ref,
            payload, evidence_refs, origin, coverage, from_id, to_id, relation_type
            FROM understanding_records WHERE publication_id=:publication AND kind!='annotation'"""),
                    {"publication": source["id"]},
                )
            )
            .mappings()
            .all()
        )
        expected = {record.record_id: record for record in body.records}
        if (
            source["artifact_manifest"] != manifest
            or len(persisted) != len(expected)
            or any(
                item["record_id"] not in expected
                or (
                    item["kind"],
                    item["record_revision"],
                    item["native_ref"],
                    item["payload"],
                    item["evidence_refs"],
                    item["origin"],
                    item["coverage"],
                    item["from_id"],
                    item["to_id"],
                    item["relation_type"],
                )
                != (
                    expected[item["record_id"]].kind,
                    expected[item["record_id"]].record_revision,
                    expected[item["record_id"]].native_ref.model_dump(),
                    expected[item["record_id"]].payload,
                    [ref.model_dump() for ref in expected[item["record_id"]].evidence_refs],
                    expected[item["record_id"]].origin,
                    expected[item["record_id"]].coverage,
                    expected[item["record_id"]].from_id,
                    expected[item["record_id"]].to_id,
                    expected[item["record_id"]].relation_type,
                )
                for item in persisted
            )
        ):
            raise HTTPException(409, "Publication content differs from the original admission")
        return {"publication_id": str(source["id"]), "state": "admitted"}
    active = (
        (
            await db.execute(
                text("""SELECT id, binding_generation
        FROM understanding_publications WHERE tenant_id=:tenant AND product_id=:product
        AND asset_id=CAST(:asset AS uuid) AND producer=:producer AND state='current'
        FOR UPDATE"""),
                {"tenant": authority.tenant_id, "product": authority.product_id, "asset": authority.asset_id, "producer": body.producer},
            )
        )
        .mappings()
        .first()
    )
    if active and active["binding_generation"] > body.binding_generation:
        raise HTTPException(409, "An older source generation cannot replace a current publication")
    if active:
        await db.execute(text("UPDATE understanding_publications SET state='superseded', updated_at=NOW() WHERE id=:id"), {"id": active["id"]})
    publication_id = uuid.uuid4()
    await db.execute(
        text("""INSERT INTO understanding_publications
        (id, tenant_id, product_id, asset_id, binding_generation, source_revision, source_hash,
         producer, producer_version, configuration_revision, attempt_id, state, artifact_manifest, dependencies)
        VALUES (:id, :tenant, :product, CAST(:asset AS uuid), :generation, :revision, :hash,
                :producer, :version, :config, CAST(:attempt AS uuid), 'current', CAST(:manifest AS jsonb), CAST(:dependencies AS jsonb))"""),
        {
            "id": publication_id,
            "tenant": authority.tenant_id,
            "product": authority.product_id,
            "asset": authority.asset_id,
            "generation": body.binding_generation,
            "revision": body.source_revision,
            "hash": body.source_hash,
            "producer": body.producer,
            "version": body.producer_version,
            "config": body.configuration_revision,
            "attempt": authority.attempt_id,
            "manifest": json.dumps(manifest),
            "dependencies": json.dumps(dependencies),
        },
    )
    for record in body.records:
        await db.execute(
            text("""INSERT INTO understanding_records
            (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs,
             origin, coverage, from_id, to_id, relation_type)
            VALUES (:publication, :record, :kind, :revision, CAST(:native AS jsonb), CAST(:payload AS jsonb),
                    CAST(:evidence AS jsonb), :origin, CAST(:coverage AS jsonb), :from_id, :to_id, :relation_type)"""),
            {
                "publication": publication_id,
                "record": record.record_id,
                "kind": record.kind,
                "revision": record.record_revision,
                "native": record.native_ref.model_dump_json(),
                "payload": json.dumps(record.payload),
                "evidence": json.dumps([reference.model_dump() for reference in record.evidence_refs]),
                "origin": record.origin,
                "coverage": json.dumps(record.coverage),
                "from_id": record.from_id,
                "to_id": record.to_id,
                "relation_type": record.relation_type,
            },
        )
    return {"publication_id": str(publication_id), "state": "admitted"}
