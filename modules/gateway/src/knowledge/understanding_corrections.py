"""Revision-checked annotations preserve source evidence and correction history."""

import json
import uuid

from fastapi import HTTPException
from sqlalchemy import text


async def current_item(db, tenant, product, item_id, *, lock=False):
    rows = (
        (
            await db.execute(
                text(
                    """SELECT p.id AS publication_id, p.asset_id, p.source_revision, p.producer,
        r.record_id, r.record_revision, r.native_ref, r.payload, r.evidence_refs, r.origin,
        r.coverage FROM understanding_publications AS p
        JOIN knowledge_assets AS asset ON asset.id=p.asset_id
            AND asset.tenant_id=p.tenant_id AND asset.product_id=p.product_id
            AND asset.ingestion_attempt_id=p.attempt_id AND asset.status IN ('complete','partial')
        JOIN understanding_records AS r ON r.publication_id=p.id
        WHERE p.tenant_id=:tenant AND p.product_id=:product AND p.state='current'
            AND r.record_id=:item AND r.kind='item'
        ORDER BY p.created_at DESC LIMIT 2"""
                    + (" FOR UPDATE OF asset,p" if lock else "")
                ),
                {"tenant": tenant, "product": product, "item": item_id},
            )
        )
        .mappings()
        .all()
    )
    if len(rows) != 1:
        raise HTTPException(404, "Understanding item not found")
    return rows[0]


async def history(db, tenant, product, item):
    rows = (
        (
            await db.execute(
                text("""SELECT a.record_id, a.record_revision, a.actor_id,
        a.expected_revision, a.payload, a.evidence_refs, a.created_at,
        p.source_revision, p.id AS publication_id FROM understanding_records AS a
        JOIN understanding_publications AS p ON p.id=a.publication_id
        JOIN understanding_records AS original
            ON original.publication_id=p.id AND original.record_id=a.original_record_id
        WHERE p.tenant_id=:tenant AND p.product_id=:product
            AND p.asset_id=:asset AND p.producer=:producer AND p.state IN ('current','superseded')
            AND a.kind='annotation' AND original.kind='item'
            AND original.native_ref->>'source_id'=:source_id
            AND original.native_ref->>'native_id'=:native_id
        ORDER BY a.created_at, a.record_revision, a.record_id LIMIT 257"""),
                {
                    "tenant": tenant,
                    "product": product,
                    "asset": item["asset_id"],
                    "producer": item["producer"],
                    "source_id": item["native_ref"]["source_id"],
                    "native_id": item["native_ref"]["native_id"],
                },
            )
        )
        .mappings()
        .all()
    )
    if len(rows) > 256:
        raise HTTPException(409, "Correction history exceeds the configured limit")
    return [dict(row) for row in rows]


def describe(item, corrections):
    original = {
        key: item[key]
        for key in ("record_id", "record_revision", "native_ref", "payload", "evidence_refs", "origin", "coverage", "source_revision", "producer")
    }
    latest = corrections[-1] if corrections else None
    return {
        "original": original,
        "corrections": corrections,
        "revision": max([item["record_revision"], *(entry["record_revision"] for entry in corrections)]),
        "effective": latest["payload"]["correction"] if latest else item["payload"],
        "conflicting_inference": bool(latest and item["origin"] == "inferred" and item["payload"] != latest["payload"]["correction"]),
    }


async def read(db, tenant, product, item_id):
    item = await current_item(db, tenant, product, item_id)
    return describe(item, await history(db, tenant, product, item))


async def append(db, tenant, product, item_id, *, expected_revision, value, actor_id):
    item = await current_item(db, tenant, product, item_id, lock=True)
    corrections = await history(db, tenant, product, item)
    revision = max([item["record_revision"], *(entry["record_revision"] for entry in corrections)])
    if expected_revision != revision:
        raise HTTPException(409, "Understanding record revision changed")
    annotation_id = str(uuid.uuid4())
    await db.execute(
        text("""INSERT INTO understanding_records
        (publication_id, record_id, kind, record_revision, native_ref, payload, evidence_refs,
         origin, coverage, actor_id, expected_revision, original_record_id)
        VALUES (:publication, :record, 'annotation', :revision, CAST(:native AS jsonb),
                CAST(:payload AS jsonb), CAST(:evidence AS jsonb), 'documented',
                CAST(:coverage AS jsonb), :actor, :expected, :original)"""),
        {
            "publication": item["publication_id"],
            "record": annotation_id,
            "revision": revision + 1,
            "native": json.dumps(item["native_ref"]),
            "payload": json.dumps({"correction": value}),
            "evidence": json.dumps(item["evidence_refs"]),
            "coverage": json.dumps(item["coverage"]),
            "actor": actor_id,
            "expected": expected_revision,
            "original": item_id,
        },
    )
    return await read(db, tenant, product, item_id)
