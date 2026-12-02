"""Admit immutable L5 result revisions from Context's existing durable receipt."""

import json
import uuid

from adp_platform_common.l5_contributions.contract import canonical, digest, kind_of, storage_key
from adp_platform_common.l5_contributions.engine import Consumer
from adp_platform_common.l5_contributions.projection import summary_record
from fastapi import HTTPException
from sqlalchemy import text


def deny():
    return HTTPException(404, "L5 contribution not found")


async def admit(db, run, publication, body, tenant_id, product_id):
    payload = publication.payload
    scope, result_ref = payload["scope"], payload["result_ref"]
    if (
        run.product_id != product_id
        or run.tenant_id != tenant_id
        or scope.get("tenant_id") != tenant_id
        or scope.get("product_id") != product_id
        or publication.destination != "product-context"
        or publication.publication_id != body.contribution_id
    ):
        raise deny()
    key = storage_key(scope, result_ref, publication.destination, publication.schema_version)
    stored = (
        (
            await db.execute(
                text("""SELECT document FROM l5_contribution_records
        WHERE record_key=:key FOR UPDATE"""),
                {"key": key},
            )
        )
        .mappings()
        .first()
    )
    if stored is None:
        raise deny()
    native = stored["document"]
    if not isinstance(native, dict):
        raise deny()
    receipt = native.get("receipt")
    if (
        native.get("watermark") != 0
        or native.get("payload") != payload
        or native.get("scope") != scope
        or native.get("result_ref") != result_ref
        or native.get("destination") != "product-context"
        or native.get("contribution_id") != body.contribution_id
        or native.get("contribution_hash") != publication.contribution_hash
        or native.get("run_id") != run.run_id
        or native.get("kind") != kind_of(payload)
        or not isinstance(receipt, dict)
        or receipt != Consumer._receipt(native)
        or digest(payload) != publication.contribution_hash
    ):
        raise deny()
    revision = result_ref["record_revision"]
    content_length = len(canonical(payload))
    records = body.records or [summary_record(payload, receipt, key)]
    if (
        not isinstance(revision, str)
        or not revision
        or not isinstance(run.binding_generation, int)
        or run.binding_generation <= 0
        or not isinstance(run.configuration_revision, int)
        or run.configuration_revision <= 0
        or not records
        or any(
            record.kind == "annotation"
            or record.native_ref.tenant_id != tenant_id
            or record.native_ref.product_id != product_id
            or record.native_ref.source_id != key
            or record.native_ref.native_id != result_ref["record_id"]
            or record.native_ref.native_revision != revision
            or any(
                ref.record_key != key
                or ref.record_revision != revision
                or ref.receipt_id != receipt["receipt_id"]
                or ref.contribution_hash != publication.contribution_hash
                or ref.end > content_length
                for ref in record.evidence_refs
            )
            for record in records
        )
    ):
        raise HTTPException(422, "Invalid qualified L5 evidence")
    manifest = [
        {"record_key": key, "record_revision": revision, "receipt_id": receipt["receipt_id"], "contribution_hash": publication.contribution_hash}
    ]
    source = (
        (
            await db.execute(
                text("""SELECT id, artifact_manifest FROM understanding_publications
        WHERE tenant_id=:tenant AND product_id=:product AND l5_record_key=:key
        AND binding_generation=:generation AND source_revision=:revision AND source_hash=:hash
        AND producer=:producer AND producer_version=:version AND configuration_revision=:config"""),
                {
                    "tenant": tenant_id,
                    "product": product_id,
                    "key": key,
                    "generation": run.binding_generation,
                    "revision": revision,
                    "hash": publication.contribution_hash,
                    "producer": kind_of(payload),
                    "version": receipt["consumer_revision"],
                    "config": run.configuration_revision,
                },
            )
        )
        .mappings()
        .first()
    )
    if source:
        rows = (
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
        expected = {record.record_id: record for record in records}
        if (
            source["artifact_manifest"] != manifest
            or len(rows) != len(expected)
            or any(
                row["record_id"] not in expected
                or (
                    row["kind"],
                    row["record_revision"],
                    row["native_ref"],
                    row["payload"],
                    row["evidence_refs"],
                    row["origin"],
                    row["coverage"],
                    row["from_id"],
                    row["to_id"],
                    row["relation_type"],
                )
                != (
                    expected[row["record_id"]].kind,
                    expected[row["record_id"]].record_revision,
                    expected[row["record_id"]].native_ref.model_dump(),
                    expected[row["record_id"]].payload,
                    [ref.model_dump() for ref in expected[row["record_id"]].evidence_refs],
                    expected[row["record_id"]].origin,
                    expected[row["record_id"]].coverage,
                    expected[row["record_id"]].from_id,
                    expected[row["record_id"]].to_id,
                    expected[row["record_id"]].relation_type,
                )
                for row in rows
            )
        ):
            raise HTTPException(409, "Publication content differs from the original admission")
        return {"publication_id": str(source["id"]), "state": "admitted"}
    active = (
        await db.execute(
            text("""SELECT id FROM understanding_publications
        WHERE tenant_id=:tenant AND product_id=:product AND l5_record_key=:key
        AND producer=:producer AND state='current' FOR UPDATE"""),
            {"tenant": tenant_id, "product": product_id, "key": key, "producer": kind_of(payload)},
        )
    ).first()
    if active:
        raise HTTPException(409, "Existing L5 publication cannot be replaced")
    publication_id = uuid.uuid4()
    await db.execute(
        text("""INSERT INTO understanding_publications
        (id, tenant_id, product_id, l5_record_key, binding_generation, source_revision,
         source_hash, producer, producer_version, configuration_revision, attempt_id,
         state, artifact_manifest) VALUES
        (:id, :tenant, :product, :key, :generation, :revision, :hash, :producer,
         :version, :config, :attempt, 'current', CAST(:manifest AS jsonb))"""),
        {
            "id": publication_id,
            "tenant": tenant_id,
            "product": product_id,
            "key": key,
            "generation": run.binding_generation,
            "revision": revision,
            "hash": publication.contribution_hash,
            "producer": kind_of(payload),
            "version": receipt["consumer_revision"],
            "config": run.configuration_revision,
            "attempt": uuid.uuid5(uuid.NAMESPACE_URL, "adp:l5:" + run.run_id),
            "manifest": json.dumps(manifest),
        },
    )
    for record in records:
        await db.execute(
            text("""INSERT INTO understanding_records
            (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs,
             origin, coverage, from_id, to_id, relation_type) VALUES
            (:publication, :record, :kind, :revision, CAST(:native AS jsonb), CAST(:payload AS jsonb),
             CAST(:evidence AS jsonb), :origin, CAST(:coverage AS jsonb), :from_id, :to_id, :relation_type)"""),
            {
                "publication": publication_id,
                "record": record.record_id,
                "kind": record.kind,
                "revision": record.record_revision,
                "native": record.native_ref.model_dump_json(),
                "payload": json.dumps(record.payload),
                "evidence": json.dumps([ref.model_dump() for ref in record.evidence_refs]),
                "origin": record.origin,
                "coverage": json.dumps(record.coverage),
                "from_id": record.from_id,
                "to_id": record.to_id,
                "relation_type": record.relation_type,
            },
        )
    return {"publication_id": str(publication_id), "state": "admitted"}
