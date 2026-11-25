"""Check captured source inventory before admitting a branch-based paid scan.

The worker's Run.manifest does not exist at admission. Use the persisted capture
receipt and exact versioned inventory, then recheck its binding under the final
admission locks. The worker still verifies the complete archive before submission.
"""

import hashlib
import json
import re
from datetime import UTC, datetime

from fastapi import HTTPException
from l5_services.source_manifest import _safe_path
from starlette.concurrency import run_in_threadpool

from src.products.models import ProductSourceSnapshot
from src.products.source_capture import MAX_RANGE_BYTES, get_snapshot_objects
from src.products.source_capture_metadata import excluded_path
from src.products.source_snapshots import MAX_MANIFEST_BYTES, SourceSnapshotRequest, stored_receipt


def _invalid():
    return HTTPException(409, detail={"code": "source_integrity_mismatch"})


def _aware(value):
    return value.replace(tzinfo=value.tzinfo or UTC)


async def require_captured_binding(db, run, *, lock=False):
    """Bind the captured receipt to this Product, delegation, source and limits."""
    try:
        admission, limits = run.admission, run.capture_limits
        snapshots, sources = admission["source_snapshots"], run.input["sources"]
        if len(snapshots) != 1 or len(sources) != 1 or snapshots[0]["source_ref"] != sources[0]:
            raise ValueError("single captured branch required")
        row = await db.get(
            ProductSourceSnapshot,
            (run.tenant_id, snapshots[0]["snapshot_id"]),
            populate_existing=True,
            with_for_update=lock,
        )
        if (
            row is None
            or row.receipt != snapshots[0]
            or (row.product_id, row.project_id, row.delegation_id, row.delegation_revision)
            != (run.product_id, run.project_id, admission["delegation_id"], admission["delegation_version"])
            or sources[0]["tenant_id"] != run.tenant_id
            or sources[0]["project_id"] != run.project_id
            or sources[0]["record_type"] != "repository_commit"
            or _aware(row.retain_until) < _aware(run.deadline_at)
            or _aware(row.expires_at) < _aware(row.retain_until)
            or _aware(run.deadline_at) <= datetime.now(UTC)
        ):
            raise ValueError("capture binding changed")
        receipt = stored_receipt(row)
        request = SourceSnapshotRequest(
            delegation_id=admission["delegation_id"],
            delegation_revision=admission["delegation_version"],
            source_ref=sources[0],
            exclusions=admission["exclusions"],
            max_bytes=limits["max_bytes"],
            max_files=limits["max_files"],
            retain_until=_aware(row.retain_until),
        )
        request_hash = hashlib.sha256(json.dumps(request.model_dump(mode="json"), sort_keys=True, separators=(",", ":")).encode()).hexdigest()
        if (
            row.request_hash != request_hash
            or receipt.exclusions != request.exclusions
            or receipt.file_count > request.max_files
            or receipt.content.bytes > request.max_bytes
            or receipt.content.media_type != "application/zip"
            or receipt.file_manifest.media_type != "application/json"
            or not 0 < receipt.file_manifest.bytes <= MAX_MANIFEST_BYTES
        ):
            raise ValueError("capture limits changed")
        return receipt
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _invalid() from None


def _read_inventory(receipt, limits):
    artifact = receipt.file_manifest
    objects = get_snapshot_objects()
    raw = bytearray()
    for start in range(0, artifact.bytes, MAX_RANGE_BYTES):
        raw.extend(objects.read_range(artifact, start, min(start + MAX_RANGE_BYTES, artifact.bytes) - 1))
    if len(raw) != artifact.bytes or hashlib.sha256(raw).hexdigest() != artifact.sha256:
        raise _invalid()
    try:
        inventory = json.loads(raw)
        source = receipt.source_ref.model_dump()
        entries = inventory["files"]
        if (
            inventory["source_ref"] != source
            or inventory["exclusions"] != receipt.exclusions
            or not isinstance(entries, list)
            or len(entries) != receipt.file_count
        ):
            raise ValueError("incomplete captured inventory")
        seen, total_bytes = set(), 0
        for entry in entries:
            path = _safe_path(entry["path"])
            if (
                path in seen
                or entry["source_ref"] != source
                or entry.get("source_revision", source["record_revision"]) != source["record_revision"]
                or excluded_path(path, receipt.exclusions)
                or type(entry["bytes"]) is not int
                or entry["bytes"] < 0
                or not isinstance(entry["sha256"], str)
                or re.fullmatch(r"[a-f0-9]{64}", entry["sha256"]) is None
            ):
                raise ValueError("captured file identity mismatch")
            seen.add(path)
            total_bytes += entry["bytes"]
        if total_bytes > limits["max_bytes"]:
            raise ValueError("captured file bytes exceed limits")
        return entries
    except (ValueError, KeyError, TypeError, AttributeError):
        raise _invalid() from None


async def captured_repair_inventory(db, run):
    receipt = await require_captured_binding(db, run)
    # No source-content reads or provider writes, and no Product admission locks
    # are held during this bounded, version-pinned object read.
    return await run_in_threadpool(_read_inventory, receipt, run.capture_limits)
