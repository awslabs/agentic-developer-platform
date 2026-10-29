"""Read immutable captured inputs using current Product run visibility."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime

from fastapi import HTTPException, Response

from src.products.models import ProductSourceSnapshot
from src.products.source_capture import get_snapshot_objects
from src.products.source_snapshots import _aware, stored_receipt


def denied():
    return HTTPException(404, detail={"code": "not_found"})


async def selected_manifest(backend, product_id, project_id, service_id, run_id):
    # This is the same authorization used to view the run. A completed worker
    # lease is neither revived nor used as a human's source-read credential.
    if backend.actor.account_type != "human":
        raise denied()
    # This GET has no pending writes. Discard cached authorization rows so the
    # second read observes revocation committed while object storage was read.
    backend.db.expire_all()
    run = await backend.get_run(product_id, project_id, service_id, run_id)
    manifest = deepcopy(run.manifest)
    scope = {"tenant_id": backend.actor.org_id, "product_id": product_id, "project_id": project_id}
    sources = run.input.get("sources")
    if run.service_id == "devops" and run.input.get("capability") == "release_readiness":
        sources = [run.input.get("devops_input", {}).get("repository_ref")]
    if (
        (run.tenant_id, run.product_id, run.project_id, run.service_id, run.run_id)
        != (scope["tenant_id"], product_id, project_id, service_id, run_id)
        or not isinstance(manifest, dict)
        or manifest.get("run_id") != run_id
        or not isinstance(manifest.get("scope"), dict)
        or any(manifest["scope"].get(key) != value for key, value in scope.items())
        or not isinstance(sources, list)
        or not sources
        or manifest.get("sources") != sources
        or not isinstance(manifest.get("source_snapshot_ids"), list)
        or len(manifest["source_snapshot_ids"]) != len(sources)
        or any(not isinstance(value, str) or not value for value in manifest["source_snapshot_ids"])
        or len(set(manifest["source_snapshot_ids"])) != len(sources)
    ):
        raise denied()
    return run, manifest


async def manifest_response(backend, product_id, project_id, service_id, run_id):
    _, manifest = await selected_manifest(backend, product_id, project_id, service_id, run_id)
    return manifest


async def selected_snapshot(backend, product_id, project_id, service_id, run_id, snapshot_id):
    run, manifest = await selected_manifest(backend, product_id, project_id, service_id, run_id)
    ids = manifest["source_snapshot_ids"]
    if snapshot_id not in ids:
        raise denied()
    row = await backend.db.get(ProductSourceSnapshot, (backend.actor.org_id, snapshot_id), populate_existing=True)
    admission = run.admission or {}
    if (
        row is None
        or (row.tenant_id, row.product_id, row.project_id) != (backend.actor.org_id, product_id, project_id)
        or row.delegation_id != admission.get("delegation_id")
        or row.source_ref != manifest["sources"][ids.index(snapshot_id)]
    ):
        raise denied()
    receipt = stored_receipt(row)
    if _aware(row.expires_at) <= datetime.now(UTC):
        raise HTTPException(410, detail={"code": "snapshot_expired"})
    return manifest, receipt


async def snapshot_response(backend, product_id, project_id, service_id, run_id, snapshot_id, part):
    arguments = (backend, product_id, project_id, service_id, run_id, snapshot_id)
    manifest, receipt = await selected_snapshot(*arguments)
    if part == "receipt":
        return receipt.model_dump(mode="json")
    if part not in {"content", "manifest"}:
        raise denied()
    artifact = receipt.content if part == "content" else receipt.file_manifest
    # SnapshotObjects verifies the exact stored version, byte count and digest.
    data = await asyncio.to_thread(get_snapshot_objects().get, artifact)
    current_manifest, current_receipt = await selected_snapshot(*arguments)
    if current_manifest != manifest or current_receipt != receipt:
        raise HTTPException(409, detail={"code": "source_integrity_mismatch"})
    return Response(
        content=data,
        media_type=artifact.media_type,
        headers={"Cache-Control": "no-store", "X-Content-Type-Options": "nosniff", "ETag": f'"{artifact.sha256}"'},
    )
