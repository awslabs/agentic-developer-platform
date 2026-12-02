"""Current Product-scoped readers for admitted, immutable understanding records."""

import base64
import json

from adp_platform_common.l5_contributions.contract import canonical, digest, kind_of
from adp_platform_common.l5_contributions.engine import Consumer
from fastapi import APIRouter, HTTPException, Request, Response

from .acl import extract_caller_principal

router = APIRouter(prefix="/understanding/products/{product_id}", tags=["understanding"])


def read_record(pool, acl_store, principal, product_id, record_id, *, kind="item"):
    from psycopg2 import Error as DatabaseError

    if (principal is None or not principal.is_resolved or not principal.run_bound or not principal.tenant_id
            or not principal.product_id or principal.product_id != product_id):
        raise HTTPException(404, "Understanding record not found")
    if pool is None or acl_store is None:
        raise HTTPException(503, "Understanding storage unavailable")
    connection = pool.getconn()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT p.id::text, p.asset_id::text, p.attempt_id::text,
                p.source_revision, p.producer, p.producer_version, p.configuration_revision,
                r.record_id, r.kind, r.record_revision, r.native_ref, r.payload,
                r.evidence_refs, r.origin, r.coverage, r.created_at,
                r.from_id, r.to_id, r.relation_type
                FROM understanding_records AS r
                JOIN understanding_publications AS p ON p.id=r.publication_id
                JOIN knowledge_assets AS asset ON asset.id=p.asset_id
                  AND asset.tenant_id=p.tenant_id AND asset.product_id=p.product_id
                  AND asset.ingestion_attempt_id=p.attempt_id
                  AND asset.status IN ('complete', 'partial')
                WHERE p.tenant_id=%s AND p.product_id=%s AND p.state='current'
                  AND r.record_id=%s AND (%s IS NULL OR r.kind=%s)
                ORDER BY p.created_at DESC LIMIT 2""",
                (principal.tenant_id, product_id, record_id, kind, kind))
            columns = [column.name for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
    finally:
        pool.putconn(connection)
    if not rows or len(rows) > 1:
        raise HTTPException(404, "Understanding record not found")
    row = rows[0]
    try:
        allowed = acl_store.get_allowed_product_assets(principal, {row["asset_id"]})
    except (DatabaseError, OSError, RuntimeError):
        raise HTTPException(503, "Understanding authority unavailable") from None
    if allowed.get(row["asset_id"]) != row["attempt_id"]:
        raise HTTPException(404, "Understanding record not found")
    return {key: value for key, value in row.items() if key not in {"asset_id", "attempt_id"}}


def read_l5_record(pool, principal, product_id, key, record_id, source):
    if (principal is None or not principal.is_resolved or not principal.run_bound
            or not principal.tenant_id or principal.product_id != product_id
            or not isinstance(source, dict) or source.get("record_key") != key
            or type(source.get("binding_generation")) is not int
            or type(source.get("configuration_revision")) is not int
            or not isinstance(source.get("contribution_hash"), str)):
        raise HTTPException(404, "Understanding record not found")
    if pool is None:
        raise HTTPException(503, "Understanding storage unavailable")
    connection = pool.getconn()
    try:
        with connection.cursor() as cursor:
            cursor.execute("""SELECT p.source_revision, p.source_hash, p.producer,
                p.producer_version, p.configuration_revision, p.artifact_manifest,
                r.record_id, r.kind, r.record_revision, r.native_ref, r.payload,
                r.evidence_refs, r.origin, r.coverage, r.created_at,
                r.from_id, r.to_id, r.relation_type,
                native.document AS native_document
                FROM understanding_records AS r
                JOIN understanding_publications AS p ON p.id=r.publication_id
                JOIN l5_contribution_records AS native ON native.record_key=p.l5_record_key
                WHERE p.tenant_id=%s AND p.product_id=%s AND p.l5_record_key=%s
                  AND p.binding_generation=%s AND p.configuration_revision=%s
                  AND p.source_hash=%s AND p.state='current'
                  AND r.record_id=%s AND r.kind!='annotation'
                ORDER BY p.created_at DESC LIMIT 2 FOR SHARE OF p,native""",
                (principal.tenant_id, product_id, key, source["binding_generation"],
                 source["configuration_revision"], source["contribution_hash"], record_id))
            columns = [column.name for column in cursor.description]
            rows = [dict(zip(columns, row)) for row in cursor.fetchall()]
        if len(rows) != 1:
            raise HTTPException(404, "Understanding record not found")
        row = rows[0]
        native = row.pop("native_document")
        if not isinstance(native, dict):
            raise HTTPException(404, "Understanding record not found")
        payload = native.get("payload")
        receipt = native.get("receipt")
        if (not isinstance(payload, dict) or not isinstance(receipt, dict)
                or not isinstance(payload.get("scope"), dict) or not isinstance(payload.get("result_ref"), dict)
                or native.get("watermark") != 0 or native.get("destination") != "product-context"
                or payload.get("scope", {}).get("tenant_id") != principal.tenant_id
                or payload.get("scope", {}).get("product_id") != product_id
                or payload.get("result_ref") != native.get("result_ref")
                or native.get("scope") != payload.get("scope")
                or native.get("contribution_hash") != row["source_hash"]
                or digest(payload) != row["source_hash"]
                or kind_of(payload) != row["producer"]
                or receipt != Consumer._receipt(native)):
            raise HTTPException(404, "Understanding record not found")
        reference = native["result_ref"]
        manifest = [{"record_key": key, "record_revision": reference["record_revision"],
                     "receipt_id": receipt["receipt_id"], "contribution_hash": row["source_hash"]}]
        identity = row["native_ref"]
        if (row["artifact_manifest"] != manifest or row["source_revision"] != reference["record_revision"]
                or row["producer_version"] != receipt["consumer_revision"]
                or identity.get("tenant_id") != principal.tenant_id or identity.get("product_id") != product_id
                or identity.get("source_id") != key or identity.get("native_id") != reference["record_id"]
                or identity.get("native_revision") != row["source_revision"]
                or not row["evidence_refs"] or any(
                    not isinstance(item, dict) or item.get("record_key") != key
                    or item.get("record_revision") != row["source_revision"]
                    or item.get("receipt_id") != receipt["receipt_id"]
                    or item.get("contribution_hash") != row["source_hash"]
                    or type(item.get("start")) is not int or type(item.get("end")) is not int
                    or not 0 <= item["start"] < item["end"] <= len(canonical(payload))
                    for item in row["evidence_refs"])):
            raise HTTPException(404, "Understanding record not found")
        return {field: value for field, value in row.items() if field != "artifact_manifest"}
    finally:
        connection.rollback()
        pool.putconn(connection)


@router.get("/items/{item_id:path}")
def get_item(product_id: str, item_id: str, request: Request, response: Response):
    from .server import state

    principal = extract_caller_principal(dict(request.headers))
    response.headers["Cache-Control"] = "no-store"
    return read_record(state.db_pool, state.acl_store, principal, product_id, item_id)


@router.get("/records/{record_id:path}")
def get_record(product_id: str, record_id: str, request: Request, response: Response):
    from .server import state

    principal = extract_caller_principal(dict(request.headers))
    response.headers["Cache-Control"] = "no-store"
    return read_record(state.db_pool, state.acl_store, principal, product_id, record_id, kind=None)


@router.get("/l5/{record_key}/records/{encoded_id}")
def get_l5_record(product_id: str, record_key: str, encoded_id: str, request: Request, response: Response):
    from .server import state

    principal = extract_caller_principal(dict(request.headers))
    try:
        record_id = base64.b64decode(encoded_id + "=" * (-len(encoded_id) % 4), altchars=b"-_", validate=True).decode()
        if (not record_id or len(record_id) > 256
                or base64.urlsafe_b64encode(record_id.encode()).rstrip(b"=").decode() != encoded_id):
            raise ValueError("invalid record id")
        source = json.loads(request.headers.get("x-adp-l5-source", ""))
    except (ValueError, TypeError, UnicodeError):
        raise HTTPException(404, "Understanding record not found") from None
    response.headers["Cache-Control"] = "no-store"
    return read_l5_record(state.db_pool, principal, product_id, record_key, record_id, source)
