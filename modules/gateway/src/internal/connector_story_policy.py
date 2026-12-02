"""Register policy identities only from current, broker-verified story pages."""

import base64
import hashlib
import json
import re
from datetime import UTC, datetime

from fastapi import HTTPException
from sqlalchemy import select

from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorEvidenceDependency, ProductOperation


async def resume_story_parents(db, operation, job, source):
    """Carry references only from the completed predecessor that issued this cursor."""
    cursor = job.request.get("continuation_cursor")
    if not cursor or operation.request.get("story_policy_refs"):
        return
    previous = await db.scalar(
        select(ProductOperation)
        .where(
            ProductOperation.tenant_id == operation.tenant_id,
            ProductOperation.product_id == operation.product_id,
            ProductOperation.project_id == operation.project_id,
            ProductOperation.operation == "collectConnectorSources",
            ProductOperation.state == "succeeded",
            ProductOperation.request["story_history"].as_boolean().is_(True),
            ProductOperation.request["source_refresh"].as_boolean().is_(True),
            ProductOperation.request["cell_id"].as_string() == job.request["cell_id"],
            ProductOperation.request["cutoff"].as_string() == job.request["cutoff"],
            ProductOperation.receipt["continuation_cursor"].as_string() == cursor,
        )
        .order_by(ProductOperation.created_at.desc())
        .limit(1)
    )
    children = previous.request.get("children", []) if previous is not None else []
    if not 1 <= len(children) <= 20:
        raise HTTPException(409, detail={"code": "story_parent_not_collected"})
    for child_id in children:
        child = await db.get(ProductOperation, (operation.tenant_id, child_id))
        if (
            child is None
            or child.operation != "collectConnectorSource"
            or child.state != "succeeded"
            or child.request.get("job_id") != previous.id
            or child.receipt != previous.receipt
            or (child.binding_id, child.binding_generation) != (operation.binding_id, operation.binding_generation)
            or child.request.get("source_ref") != source
        ):
            continue
        retained = child.request.get("story_policy_refs", {})
        if not isinstance(retained, dict) or len(retained) > 1000:
            raise HTTPException(409, detail={"code": "policy_capacity_exceeded"})
        operation.request = {**operation.request, "story_policy_refs": retained, "story_parent_operation_id": child.id}
        return
    raise HTTPException(409, detail={"code": "story_parent_not_collected"})


async def register_story_source(db, tenant_id, project_id, cell_id, operation_id, source):
    """Pin the selected source before a new story context is first observed."""
    from src.internal.connector_context_routes import _latest_dependencies

    operation = await db.get(ProductOperation, (tenant_id, operation_id))
    if operation is None or operation.operation != "collectConnectorSource" or not operation.request.get("job_id"):
        return
    job = await db.get(ProductOperation, (tenant_id, operation.request["job_id"]))
    if job is None or not job.request.get("story_history"):
        return
    await resume_story_parents(db, operation, job, source)
    latest = await _latest_dependencies(db, tenant_id, project_id, cell_id, [source])
    existing = latest.get(descriptor_digest(source))
    if existing is not None:
        if existing.state != "active":
            raise HTTPException(409, detail={"code": "policy_denied"})
        return
    db.add(
        ConnectorEvidenceDependency(
            tenant_id=tenant_id,
            project_id=project_id,
            cell_id=cell_id,
            identity_hash=descriptor_digest(source),
            revision=1,
            identity=source,
            policy_refs=[],
            depends_on=[],
            state="active",
        )
    )


def story_revision(row, raw):
    value = row.get("updated_at")
    if value is None:
        return hashlib.sha256(raw).hexdigest()
    # Match the collector's UTC RFC3339Nano identity without losing nanoseconds.
    match = re.fullmatch(r"(\d{4}-\d\d-\d\dT\d\d:\d\d:\d\d)(?:\.(\d{1,9}))?(Z|[+-]\d\d:?\d\d)", value)
    if not match:
        raise ValueError("invalid story revision")
    instant = datetime.fromisoformat(match[1] + match[3].replace("Z", "+00:00")).astimezone(UTC)
    fraction = (match[2] or "").rstrip("0")
    return instant.strftime("%Y-%m-%dT%H:%M:%S") + ("." + fraction if fraction else "") + "Z"


async def register_story_page(db, current, operation_id, kind, result, limit, native_rows, parent_id=None):
    """Preserve existing restrictions; a later read never revives a revoked identity."""
    from src.internal.connector_context_routes import _latest_dependencies

    (source,) = current["source_selections"]
    operation = await db.scalar(
        select(ProductOperation)
        .where(
            ProductOperation.tenant_id == current["tenant_id"],
            ProductOperation.id == operation_id,
        )
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if operation is None or operation.state != "running" or operation.lease_owner != current["attempt_id"]:
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    payload = base64.b64decode(result["payload"], validate=True)
    if kind != "story_issue":
        # This envelope is produced by story_linked_page, preserving native bytes.
        prefix = b'{"parent_id":' + json.dumps(parent_id).encode() + b',"records":'
        if not payload.startswith(prefix) or not payload.endswith(b"}"):
            raise HTTPException(409, detail={"code": "source_read_unavailable"})
        payload = payload[len(prefix) : -1]
    observed = dict(operation.request.get("story_policy_refs", {}))
    dependencies = [source]
    if parent_id is not None:
        parent_kind = "story_merge" if kind in ("story_review", "story_note") else "story_issue"
        parent = observed.get(parent_kind + ":" + parent_id)
        if parent is None:
            raise HTTPException(409, detail={"code": "story_parent_not_collected"})
        retained = await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [parent])
        if descriptor_digest(parent) not in retained or any(item.state != "active" for item in retained.values()):
            raise HTTPException(409, detail={"code": "policy_denied"})
        dependencies.append(parent)
    candidates = [(source, [])]
    try:
        for row, raw in native_rows(payload, limit):
            if (
                result["private"]
                or row.get("confidential") is True
                or row.get("internal") is True
                or current["provider"] == "github"
                and kind == "story_issue"
                and "pull_request" in row
            ):
                continue
            if type(row.get("id")) is not int or not 0 < row["id"] < 2**63:
                raise ValueError("invalid story identity")
            identity = {**source, "record_type": kind, "record_id": str(row["id"]), "record_revision": story_revision(row, raw)}
            candidates.append((identity, dependencies))
            observed[kind + ":" + identity["record_id"]] = identity
    except (ValueError, TypeError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    latest = await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [identity for identity, _ in candidates])
    missing = {}
    for identity, parents in candidates:
        key = descriptor_digest(identity)
        existing = latest.get(key)
        if existing is not None:
            if existing.state != "active":
                raise HTTPException(409, detail={"code": "policy_denied"})
            continue
        missing[key] = (identity, parents)
    if len(latest) + len(missing) > 1000:
        raise HTTPException(409, detail={"code": "policy_capacity_exceeded"})
    for key, (identity, parents) in missing.items():
        db.add(
            ConnectorEvidenceDependency(
                tenant_id=current["tenant_id"],
                project_id=current["project_id"],
                cell_id=current["cell_id"],
                identity_hash=key,
                revision=1,
                identity=identity,
                policy_refs=[],
                depends_on=parents,
                state="active",
            )
        )
    operation.request = {**operation.request, "story_policy_refs": observed}
    await db.commit()
