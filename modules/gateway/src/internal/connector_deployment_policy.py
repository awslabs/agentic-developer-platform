"""Bind GitLab deployment observations to both broker-verified response snapshots."""

import base64
import hashlib
import json

from fastapi import HTTPException
from sqlalchemy import select

from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorEvidenceDependency, ProductOperation

MAX_PAGE_BYTES = 8 * 1024 * 1024


def _invalid_constant(value):
    raise ValueError("invalid JSON constant")


def compact_native_json(raw):
    """Match encoding/json's RawMessage compaction without reserializing numbers."""
    text = raw.decode("utf-8")
    json.loads(text, parse_constant=_invalid_constant)
    result = []
    quoted = escaped = False
    for char in text:
        if quoted:
            result.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                quoted = False
        elif char == '"':
            quoted = True
            result.append(char)
        elif char not in " \t\r\n":
            result.append(char)
    compact = "".join(result)
    for char, replacement in (("<", r"\u003c"), (">", r"\u003e"), ("&", r"\u0026"), ("\u2028", r"\u2028"), ("\u2029", r"\u2029")):
        compact = compact.replace(char, replacement)
    return compact.encode("utf-8")


def _deployment_id(row, source):
    value = row.get("id") if isinstance(row, dict) else None
    if type(value) is not int or not 0 < value < 2**63 or "project_id" in row and str(row["project_id"]) != source["record_id"]:
        raise ValueError("foreign deployment")
    return str(value)


def deployment_observation_identity(source, listing, detail):
    listed, observed = json.loads(listing), json.loads(detail)
    identifier = _deployment_id(listed, source)
    if _deployment_id(observed, source) != identifier or not isinstance(observed.get("status"), str) or not observed["status"]:
        raise ValueError("invalid deployment detail")
    # Preserve listing and detail independently: a deployment may change between reads.
    payload = (
        b'{"provider":"gitlab","source_native_id":'
        + json.dumps(source["record_id"]).encode()
        + b',"source_repository_url":null,"deployment":'
        + compact_native_json(listing)
        + b',"status":'
        + compact_native_json(detail)
        + b"}"
    )
    revision = hashlib.sha256(payload).hexdigest()
    return {**source, "record_type": "deployment_observation", "record_id": f"{identifier}:{identifier}:{revision[:16]}", "record_revision": revision}


async def register_gitlab_deployment_page(db, current, operation_id, kind, result, limit, native_rows, deployment_id=None):
    from src.internal.connector_context_routes import _latest_dependencies

    (source,) = current["source_selections"]
    operation = await db.scalar(
        select(ProductOperation)
        .where(ProductOperation.tenant_id == current["tenant_id"], ProductOperation.id == operation_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if (
        current["provider"] != "gitlab"
        or current["purpose"] != "collection"
        or operation is None
        or operation.operation != "collectConnectorSource"
        or operation.state != "running"
        or operation.lease_owner != current["attempt_id"]
    ):
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    try:
        payload = base64.b64decode(result["payload"], validate=True)
        if len(payload) > MAX_PAGE_BYTES or result.get("source_native_id") != source["record_id"]:
            raise ValueError("foreign deployment source")
        if kind == "deployment":
            listed = {}
            for row, raw in native_rows(payload, limit):
                identifier = _deployment_id(row, source)
                if identifier in listed:
                    raise ValueError("duplicate deployment")
                listed[identifier] = base64.b64encode(raw).decode()
            # Only the current listing page is needed by the collector; bound this cache.
            operation.request = {**operation.request, "gitlab_deployment_policy_page": {"source": source, "listed": listed}}
            await db.commit()
            return
        if kind != "deployment_detail":
            raise ValueError("unsupported deployment page")
        cached = operation.request.get("gitlab_deployment_policy_page", {})
        if not cached or deployment_id not in cached.get("listed", {}):
            # Standalone detail reads still work, but cannot authorize an unobserved pair.
            return
        if cached.get("source") != source:
            raise ValueError("deployment source changed")
        listing = base64.b64decode(cached["listed"][deployment_id], validate=True)
        if _deployment_id(json.loads(payload), source) != deployment_id:
            raise ValueError("wrong deployment detail")
        root = deployment_observation_identity(source, listing, payload)
    except (ValueError, KeyError, TypeError, UnicodeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    candidates = [(source, []), (root, [source])]
    latest = await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [source, root])
    for identity, parents in candidates:
        existing = latest.get(descriptor_digest(identity))
        if existing is not None:
            if existing.state != "active":
                raise HTTPException(409, detail={"code": "policy_denied"})
            continue
        db.add(
            ConnectorEvidenceDependency(
                tenant_id=current["tenant_id"],
                project_id=current["project_id"],
                cell_id=current["cell_id"],
                identity_hash=descriptor_digest(identity),
                revision=1,
                identity=identity,
                policy_refs=[],
                depends_on=parents,
                state="active",
            )
        )
    await db.commit()
