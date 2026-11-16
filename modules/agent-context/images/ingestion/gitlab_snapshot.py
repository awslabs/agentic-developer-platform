"""Extract one Gateway-authorized GitLab snapshot; never execute repository code."""

import base64
import hashlib
import io
import stat
import zipfile
from pathlib import Path

MAX_ARCHIVE = 64 * 1024 * 1024
MAX_EXPANDED = 256 * 1024 * 1024
MAX_FILES = 50000


def extract_snapshot(result, destination, expected_revision):
    if result.get("source_revision") != expected_revision:
        raise ValueError("GitLab revision changed")
    encoded = result["archive"]
    if not isinstance(encoded, str) or len(encoded) > ((MAX_ARCHIVE + 2) // 3) * 4:
        raise ValueError("GitLab archive too large")
    data = base64.b64decode(encoded, validate=True)
    if len(data) > MAX_ARCHIVE or hashlib.sha256(data).hexdigest() != result["sha256"]:
        raise ValueError("GitLab archive integrity failure")
    root = Path(destination)
    root.mkdir(parents=True, exist_ok=True)
    if any(root.iterdir()):
        raise ValueError("Snapshot destination must be empty")
    total = 0
    names = set()
    archive_root = None
    with zipfile.ZipFile(io.BytesIO(data)) as archive:
        if len(archive.infolist()) > MAX_FILES:
            raise ValueError("Too many repository entries")
        for entry in archive.infolist():
            parts = entry.filename.rstrip("/").split("/")
            if (
                any(p in ("", ".", "..", ".git") for p in parts)
                or "\\" in entry.filename
                or ":" in entry.filename
            ):
                raise ValueError("Invalid archive path")
            archive_root = archive_root or parts[0]
            if parts[0] != archive_root:
                raise ValueError("Mixed archive roots")
            mode = stat.S_IFMT(entry.external_attr >> 16)
            if entry.is_dir():
                if mode not in (0, stat.S_IFDIR):
                    raise ValueError("Invalid directory")
                continue
            if len(parts) < 2 or mode not in (0, stat.S_IFREG):
                raise ValueError("Only repository files are supported")
            path = "/".join(parts[1:])
            if path in names or len(path) > 1024:
                raise ValueError("Duplicate or oversized path")
            names.add(path)
            total += entry.file_size
            if total > MAX_EXPANDED:
                raise ValueError("Expanded repository too large")
            target = root.joinpath(*parts[1:])
            target.parent.mkdir(parents=True, exist_ok=True)
            with archive.open(entry) as source, target.open("xb") as output:
                remaining = entry.file_size
                while chunk := source.read(min(1024 * 1024, remaining + 1)):
                    remaining -= len(chunk)
                    if remaining < 0:
                        raise ValueError("Archive size mismatch")
                    output.write(chunk)
                if remaining:
                    raise ValueError("Archive size mismatch")
    if not names:
        raise ValueError("Repository contains no files")
    return expected_revision


def fetch_snapshot(destination):
    import job_client

    job = job_client.job()
    return extract_snapshot(job_client.call("source.archive"), destination, job["source_revision"])
