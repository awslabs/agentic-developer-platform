"""Verify admitted snapshot bytes before sealing an assessment manifest."""

import io
import json
import stat
import zipfile
from datetime import UTC, datetime
from hashlib import sha256
from pathlib import PurePosixPath


class SourceIntegrityError(ValueError):
    pass


def _digest(content):
    return sha256(content).hexdigest()


def _safe_path(value):
    if (not isinstance(value, str) or not value or len(value) > 1024 or "\\" in value
            or "\x00" in value or value.startswith("/") or "//" in value
            or ":" in value.split("/", 1)[0]
            or any(part in {"", ".", ".."} for part in value.split("/"))):
        raise SourceIntegrityError("unsafe source path")
    return str(PurePosixPath(value))


def _verify_artifact(content, reference, limit):
    if (len(content) > limit or len(content) != reference["bytes"]
            or _digest(content) != reference["sha256"]):
        raise SourceIntegrityError("source integrity mismatch")


async def materialize_inputs(run, attempt, source_client, *, archive_store=None, now=None):
    """Return verified, bounded source bytes and a sealed manifest; never re-pin."""
    now = now or datetime.now(UTC)
    admission = run.admission
    snapshots = admission["source_snapshots"]
    if run.service_id == "devops" and run.input.get("capability") == "release_readiness":
        options = run.input["devops_input"]
        head = options["repository_ref"]
        sources = [{**head, "record_revision": options["base_revision"]}, head]
        if run.admission.get("release_eligibility", {}).get("status") != "ready":
            raise SourceIntegrityError("release source eligibility unavailable")
    else:
        sources = run.input["sources"]
    if not snapshots or len(snapshots) != len(sources):
        raise SourceIntegrityError("admitted source identity mismatch")
    if run.capture_limits is None:
        raise SourceIntegrityError("missing pinned capture limits")
    max_files = run.capture_limits["max_files"]
    max_bytes = run.capture_limits["max_bytes"]
    files = []
    content_by_source = []
    archive_entries = []
    seen_paths = set()
    total_bytes = 0
    for snapshot, source in zip(snapshots, sources, strict=True):
        expires_at = datetime.fromisoformat(snapshot["expires_at"].replace("Z", "+00:00"))
        if (snapshot["source_ref"] != source or snapshot["exclusions"] != admission.get("exclusions", [])
                or expires_at <= now):
            raise SourceIntegrityError("admitted source identity mismatch")
        request = {
            "delegation_id": admission["delegation_id"],
            "delegation_revision": admission["delegation_version"],
            "operation_id": run.run_id,
            "attempt_id": attempt.work_id,
            "lease_fence": attempt.fence,
        }
        args = (run.product_id, run.project_id, snapshot["snapshot_id"], request)
        receipt = await source_client.read_source(*args)
        if receipt != snapshot:
            raise SourceIntegrityError("snapshot receipt changed")
        manifest_bytes = await source_client.read_source_manifest(*args)
        _verify_artifact(manifest_bytes, snapshot["file_manifest"], 64 * 1024 * 1024)
        file_manifest = json.loads(manifest_bytes)
        entries = file_manifest["files"]
        if (file_manifest["source_ref"] != source
                or file_manifest["exclusions"] != admission.get("exclusions", [])
                or len(entries) != snapshot["file_count"] or len(files) + len(entries) > max_files):
            raise SourceIntegrityError("file manifest does not match admission")
        content = bytearray()
        async for chunk in source_client.stream_source(*args):
            content.extend(chunk)
            if len(content) > max_bytes:
                raise SourceIntegrityError("source exceeds byte limit")
        source_bytes = bytes(content)
        _verify_artifact(source_bytes, snapshot["content"], max_bytes)
        if source["record_type"] == "document":
            if len(entries) != 1:
                raise SourceIntegrityError("document must have one file")
            contents = {entries[0]["path"]: source_bytes}
            modes = {entries[0]["path"]: "100644"}
        elif source["record_type"] == "repository_commit":
            contents = {}
            modes = {}
            try:
                with zipfile.ZipFile(io.BytesIO(source_bytes)) as archive:
                    items = archive.infolist()
                    if len(items) > max_files * 2 + 32:
                        raise SourceIntegrityError("source archive has too many entries")
                    for item in items:
                        path = _safe_path(item.filename.removesuffix("/") if item.is_dir()
                                          else item.filename)
                        file_type = stat.S_IFMT(item.external_attr >> 16)
                        if file_type not in {0, stat.S_IFDIR, stat.S_IFREG}:
                            raise SourceIntegrityError("unsupported archive entry type")
                        if item.is_dir():
                            if item.file_size or file_type == stat.S_IFREG:
                                raise SourceIntegrityError("unsupported archive directory")
                            continue
                        if (file_type == stat.S_IFDIR or path in contents
                                or item.file_size > max_bytes - total_bytes):
                            raise SourceIntegrityError("unsupported or oversized archive entry")
                        with archive.open(item) as entry:
                            data = entry.read(max_bytes - total_bytes + 1)
                        if len(data) != item.file_size or len(data) > max_bytes - total_bytes:
                            raise SourceIntegrityError("expanded content exceeds byte limit")
                        contents[path] = data
                        modes[path] = "100755" if (item.external_attr >> 16) & 0o111 else "100644"
                        total_bytes += len(data)
            except (zipfile.BadZipFile, RuntimeError) as error:
                raise SourceIntegrityError("invalid source archive") from error
        else:
            raise SourceIntegrityError("unsupported source kind")
        entry_paths = set()
        for entry in entries:
            path = _safe_path(entry["path"])
            if (entry["source_ref"] != source or path in entry_paths
                    or (snapshot["snapshot_id"], path) in seen_paths
                    or path not in contents or any(path == excluded or path.startswith(excluded.rstrip("/") + "/")
                                                        for excluded in admission.get("exclusions", []))):
                raise SourceIntegrityError("source file identity mismatch")
            entry_paths.add(path)
            seen_paths.add((snapshot["snapshot_id"], path))
            _verify_artifact(contents[path], entry, max_bytes)
            archive_entries.append((len(content_by_source), path, contents[path]))
            if source["record_type"] == "document":
                total_bytes += len(contents[path])
            files.append({**entry, "mode": modes[path]} if run.service_id == "transform" else entry)
        if set(contents) != entry_paths or total_bytes > max_bytes:
            raise SourceIntegrityError("source file coverage mismatch")
        content_by_source.append(source_bytes)
    archive_ref = snapshots[0]["content"]
    if len(snapshots) != 1:
        if archive_store is None:
            raise SourceIntegrityError("multiple snapshots require a qualified archive store")
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for source_index, path, content in archive_entries:
                info = zipfile.ZipInfo(f"{source_index}/{path}", date_time=(1980, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, content)
        archived = output.getvalue()
        archive_ref = await archive_store.put_archive(run.run_id, archived)
        _verify_artifact(archived, archive_ref, max_bytes + 64 * 1024 * 1024)
    elif run.input.get("capability") == "code_review":
        if archive_store is None:
            raise SourceIntegrityError("code review requires a qualified archive store")
        archived = content_by_source[0]
        archive_ref = await archive_store.put_archive(run.run_id, archived)
        _verify_artifact(archived, archive_ref, max_bytes)
    manifest = {
        "schema_version": "1.0", "scope": admission["scope"], "run_id": run.run_id,
        "configuration_revision": run.configuration_revision,
        "configuration_hash": admission["configuration_hash"],
        "binding_generation": run.binding_generation, "profile_ref": admission["profile_ref"],
        "sources": sources, "files": files, "archive": archive_ref,
        "coverage_mode": "documents" if sources[0]["record_type"] == "document" else "full_snapshot",
        "exclusions": admission.get("exclusions", []), "materializer_revision": "1",
        "adapter_revision": admission["adapter_revision"],
        "sealed_at": now.isoformat().replace("+00:00", "Z"),
        "admission_hash": _digest(json.dumps(admission, sort_keys=True, separators=(",", ":")).encode()),
        "source_snapshot_ids": [snapshot["snapshot_id"] for snapshot in snapshots],
    }
    return manifest, content_by_source
