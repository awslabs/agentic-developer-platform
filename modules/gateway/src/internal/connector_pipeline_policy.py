"""Register evidence identities from broker-verified pipeline response bytes."""

import base64
import hashlib
import json
import re

from fastapi import HTTPException
from sqlalchemy.exc import IntegrityError

from src.internal.connector_story_policy import story_revision
from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorEvidenceDependency, ProductOperation


def pipeline_identities(current, kind, result, limit, native_rows):
    source = current["source_selections"][0]
    payload = base64.b64decode(result["payload"], validate=True)
    candidates = [(source, [])]
    if current["provider"] == "github" and kind == "repository":
        row = json.loads(payload)
        if not isinstance(row, dict) or type(row.get("id")) is not int or str(row["id"]) != source["record_id"]:
            raise ValueError("foreign repository")
        identity = {**source, "record_revision": story_revision(row, payload)}
        if identity != source:
            candidates.append((identity, [source]))
    elif current["provider"] == "gitlab" and kind == "pipeline_detail":
        for row, raw in native_rows(payload, limit):
            if type(row.get("id")) is not int or not 0 < row["id"] < 2**63 or str(row.get("project_id")) != source["record_id"]:
                raise ValueError("invalid pipeline identity")
            identity = {**source, "record_type": "pipeline", "record_id": str(row["id"]), "record_revision": story_revision(row, raw)}
            candidates.append((identity, [source]))
    elif current["provider"] == "github" and kind == "workflow_run":
        listing = json.loads(payload)
        # The broker serializes this assembled attempt response canonically.
        if json.dumps(listing, separators=(",", ":")).encode() != payload or len(listing["workflow_runs"]) > limit:
            raise ValueError("invalid attempt response")
        for listed in listing["workflow_runs"]:
            for attempt in listed["attempts"]:
                run = attempt["run"]
                if str(run["repository"]["id"]) != source["record_id"] or run["id"] != listed["id"]:
                    raise ValueError("foreign pipeline")
                run_id = f"{run['id']}:{run['run_attempt']}"
                raw = json.dumps(run, separators=(",", ":")).encode()
                identity = {**source, "record_type": "workflow_run", "record_id": run_id, "record_revision": hashlib.sha256(raw).hexdigest()}
                candidates.append((identity, [source]))
                for job in attempt["jobs"]:
                    if job["run_id"] != run["id"] or job["run_attempt"] != run["run_attempt"]:
                        raise ValueError("foreign job")
                    raw = json.dumps(job, separators=(",", ":")).encode()
                    child = {
                        **source,
                        "record_type": "workflow_job",
                        "record_id": f"{run_id}:{job['id']}",
                        "record_revision": hashlib.sha256(raw).hexdigest(),
                    }
                    candidates.append((child, [source, identity]))
    else:
        raise ValueError("unsupported pipeline page")
    return candidates


async def register_pipeline_page(db, current, operation_id, kind, result, limit, native_rows):
    operation = await db.get(ProductOperation, (current["tenant_id"], operation_id), populate_existing=True)
    if (
        operation is None
        or operation.operation != "collectConnectorSource"
        or operation.state != "running"
        or operation.lease_owner != current["attempt_id"]
    ):
        raise HTTPException(409, detail={"code": "stale_connector_context"})
    try:
        candidates = pipeline_identities(current, kind, result, limit, native_rows)
    except (ValueError, TypeError, KeyError):
        raise HTTPException(409, detail={"code": "source_read_unavailable"}) from None
    await register_verified_identities(db, current, candidates)


async def register_verified_identities(db, current, candidates):
    from src.internal.connector_context_routes import _latest_dependencies

    latest = await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [identity for identity, _ in candidates])
    for identity, parents in candidates:
        key = descriptor_digest(identity)
        if key in latest:
            if latest[key].state != "active":
                raise HTTPException(409, detail={"code": "policy_denied"})
            continue
        row = ConnectorEvidenceDependency(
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
        db.add(row)
        latest[key] = row
    await db.commit()


async def register_pipeline_projection(db, current, root, latest):
    """A DevLake projection inherits its verified provider record's policy."""
    from src.internal.connector_context_routes import _latest_dependencies

    if descriptor_digest(root) in latest:
        return latest
    source = current["source_selections"][0]
    if current["provider"] == "gitlab" and root.get("record_type") == "cicd_pipelines":
        match = re.fullmatch(r"gitlab:GitlabPipeline:[1-9][0-9]*:([1-9][0-9]*)", root.get("record_id", ""))
        native_kind = "pipeline"
    elif current["provider"] == "github" and root.get("record_type") in ("cicd_pipelines", "cicd_tasks"):
        task = root["record_type"] == "cicd_tasks"
        prefix = "github:GithubJob:" if task else "github:GithubRun:"
        prefix += source["source_connection_id"] + ":" + source["record_id"] + ":"
        match = re.fullmatch(re.escape(prefix) + r"([1-9][0-9]*:[1-9][0-9]*" + (r":[1-9][0-9]*" if task else "") + ")", root.get("record_id", ""))
        native_kind = "workflow_job" if task else "workflow_run"
    else:
        return latest
    if not match:
        return latest
    native = {**root, "record_type": native_kind, "record_id": match[1]}
    dependencies = await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [native])
    parent = dependencies.get(descriptor_digest(native))
    if parent is None or parent.state != "active" or source not in parent.depends_on:
        return latest
    row = ConnectorEvidenceDependency(
        tenant_id=current["tenant_id"],
        project_id=current["project_id"],
        cell_id=current["cell_id"],
        identity_hash=descriptor_digest(root),
        revision=1,
        identity=root,
        policy_refs=[],
        depends_on=[native],
        state="active",
    )
    try:
        async with db.begin_nested():
            db.add(row)
            await db.flush()
    except IntegrityError:
        # Another export may have registered this projection concurrently.
        return await _latest_dependencies(db, current["tenant_id"], current["project_id"], current["cell_id"], [root])
    return {**dependencies, descriptor_digest(root): row}
