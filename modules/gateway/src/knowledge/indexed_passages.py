"""Cite admitted search excerpts without requiring an understanding publication.

The attempt is the indexed snapshot, not a fabricated upstream commit. A
purpose-separated Gateway signature preserves the exact retrieved text across
Chat turns; every release still locks and checks current source authority.
Signing-key rotation deliberately invalidates retained passage proofs.
"""

import base64
import hashlib
import json

from cryptography.exceptions import InvalidSignature
from fastapi import HTTPException
from sqlalchemy import text

from src.agentauth.envelope import EnvelopeError, _signing_key
from src.knowledge.product_sources import current_grant

KIND = "indexed_passage"


def _signed_bytes(claim, tenant_id, product_id):
    content = {key: value for key, value in claim.items() if key not in {"citation_id", "passage_signature"}}
    if content.get("corrections") == []:
        content.pop("corrections")
    return (
        b"adp-indexed-passage/v1\x00"
        + json.dumps({"tenant_id": tenant_id, "product_id": product_id, "claim": content}, sort_keys=True, separators=(",", ":")).encode()
    )


async def _assets(context_db, gateway_db, actor, product_id, asset_ids):
    if not asset_ids:
        return {}
    rows = await context_db.execute(
        text("""SELECT id::text AS id, ingestion_attempt_id::text AS attempt,
            source_ref, product_source, status
            FROM knowledge_assets WHERE tenant_id=:tenant AND product_id=:product
            AND owner_sub IS NULL AND status IN ('complete','partial')
            AND id=ANY(CAST(:assets AS uuid[])) ORDER BY id FOR SHARE"""),
        {"tenant": actor.org_id, "product": product_id, "assets": sorted(asset_ids)},
    )
    assets = {}
    for row in rows.mappings():
        binding = row["product_source"]
        if binding:
            try:
                await current_grant(gateway_db, actor.org_id, product_id, binding, lock=True)
            except HTTPException as error:
                if error.status_code not in (403, 404, 409):
                    raise
                continue
        assets[row["id"]] = row
    return assets


def _claim(row, key, excerpt):
    if (
        not row["attempt"]
        or not isinstance(key, str)
        or not key.startswith(f"{row['id']}:{row['attempt']}:")
        or len(key) > 2048
        or not isinstance(excerpt, str)
        or not excerpt.strip()
        or len(excerpt) > 1600
    ):
        return None
    evidence = {"ref": key, "asset_id": row["id"], "ingestion_attempt_id": row["attempt"]}
    evidence["source_sha256"] = hashlib.sha256(
        json.dumps({"source_ref": row["source_ref"], "product_source": row["product_source"]}, sort_keys=True).encode()
    ).hexdigest()
    if row["source_ref"].startswith("https://"):
        evidence["url"] = row["source_ref"]
    return {
        "text": excerpt.strip(),
        "source_id": row["product_source"]["binding_id"] if row["product_source"] else row["id"],
        "kind": KIND,
        "native_revision": row["attempt"],
        "analyzed_revision": row["attempt"],
        "evidence": [evidence],
        "coverage": {"status": "partial", "basis": "indexed_excerpt"},
    }


async def collect(context_db, gateway_db, actor, product_id, items):
    candidates = [
        (item.asset.id, passage)
        for item in items
        for passage in (getattr(item, "passages", None) or [item])
        if getattr(passage, "passage_key", None) and getattr(passage, "ingestion_attempt_id", None)
    ]
    assets = await _assets(context_db, gateway_db, actor, product_id, {asset_id for asset_id, _ in candidates})
    claims = []
    for asset_id, item in candidates:
        row = assets.get(asset_id)
        if row is None or row["attempt"] != item.ingestion_attempt_id:
            continue
        claim = _claim(row, item.passage_key, item.excerpt)
        if claim:
            try:
                claim["passage_signature"] = base64.b64encode(_signing_key().sign(_signed_bytes(claim, actor.org_id, product_id))).decode()
            except EnvelopeError as error:
                raise HTTPException(503, "Product evidence verification is unavailable") from error
            claims.append(claim)
    return claims


async def verify(context_db, gateway_db, actor, product_id, claims):
    """No second embedding, budget admission or user-supplied text attestation."""
    if not claims:
        return
    try:
        # Authenticate before using any citation-supplied IDs in the registry.
        public_key = _signing_key().public_key()
        for claim in claims:
            public_key.verify(base64.b64decode(claim["passage_signature"], validate=True), _signed_bytes(claim, actor.org_id, product_id))
        assets = await _assets(context_db, gateway_db, actor, product_id, {claim["evidence"][0]["asset_id"] for claim in claims})
        for claim in claims:
            evidence = claim["evidence"][0]
            row = assets.get(evidence["asset_id"])
            expected = _claim(row, evidence["ref"], claim["text"]) if row else None
            actual = {key: value for key, value in claim.items() if key not in {"citation_id", "passage_signature", "corrections"}}
            if expected is None or actual != expected or claim.get("corrections"):
                raise ValueError("Passage source changed")
            # Citation IDs must name exactly this evidence, as in product_explain._cite.
            citation = {field: claim[field] for field in ("source_id", "kind", "native_revision", "analyzed_revision", "evidence")}
            if claim.get("citation_id") != hashlib.sha256(json.dumps(citation, sort_keys=True).encode()).hexdigest():
                raise ValueError("Passage citation changed")
    except (InvalidSignature, ValueError, TypeError, KeyError, IndexError) as error:
        raise HTTPException(404, "Product evidence is no longer available") from error
    except EnvelopeError as error:
        raise HTTPException(503, "Product evidence verification is unavailable") from error
