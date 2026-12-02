"""Reconstruct a pre-validation checkpoint from the exact retained source archive.

Reads only the native Task's content-addressed object. No repository commands,
provider credentials, extraction to disk, or validation approval are involved.
"""

import base64
import hashlib
import io
import json
import re
import tarfile

from src.agentauth.task_repository_scope import Entry, object_sha, projection
from src.tasks.records import payload_digest


def source_files(artifacts, source):
    digest = source.get("archive_sha256")
    size = source.get("byte_length")
    chunk_size = 512 * 1024
    if (
        not isinstance(digest, str)
        or not re.fullmatch(r"[a-f0-9]{64}", digest)
        or type(size) is not int
        or not 0 < size <= 64 * 1024 * 1024
        or source.get("chunk_bytes") != chunk_size
        or source.get("object_key") != "tasks/sources/" + payload_digest(source["binding"]) + "/" + digest
    ):
        raise ValueError("Retained source object differs from native receipt")
    response = artifacts.s3.get_object(Bucket=artifacts.bucket, Key=source["object_key"])
    stream = response["Body"]
    try:
        raw = stream.read(size + 1)
    finally:
        stream.close()
    if (
        len(raw) != size
        or hashlib.sha256(raw).hexdigest() != digest
        or source.get("chunk_sha256") != [hashlib.sha256(raw[offset : offset + chunk_size]).hexdigest() for offset in range(0, size, chunk_size)]
    ):
        raise ValueError("Retained source bytes differ from native receipt")
    files, seen, prefix, total = {}, set(), None, 0
    with tarfile.open(fileobj=io.BytesIO(raw), mode="r:*") as archive:
        for index, member in enumerate(archive):
            name = member.name.rstrip("/")
            parts = name.split("/")
            if (
                index >= 10000
                or member.size < 0
                or len(name) > 4096
                or len(parts) > 32
                or re.search(r"[\x00-\x1f\x7f\\:]", name)
                or any(part in {"", ".", ".."} or part.casefold() == ".git" for part in parts)
                or not (member.isfile() or member.isdir())
            ):
                raise ValueError("Retained archive contains unsafe or excessive entries")
            prefix = prefix or parts[0]
            if parts[0] != prefix or len(parts) == 1 and not member.isdir():
                raise ValueError("Retained archive roots differ")
            if len(parts) == 1:
                continue
            path = "/".join(parts[1:])
            if path in seen:
                raise ValueError("Retained archive contains duplicate paths")
            seen.add(path)
            total += member.size
            if total > 192 * 1024 * 1024:
                raise ValueError("Retained archive expansion exceeds bound")
            if member.isfile():
                with archive.extractfile(member) as stream:
                    content = stream.read(member.size + 1)
                if len(content) != member.size:
                    raise ValueError("Retained archive file is incomplete")
                files[path] = ("100755" if member.mode & 0o111 else "100644", content)
    if prefix is None:
        raise ValueError("Retained archive has no root")
    for path in seen:
        parts = path.split("/")
        if any("/".join(parts[:index]) in files for index in range(1, len(parts))):
            raise ValueError("Retained archive paths conflict")
    return files


def tree(files):
    return projection({path: Entry(mode, object_sha("blob", raw)) for path, (mode, raw) in files.items()})


def source_manifest(state, artifacts, source, writes):
    """Return only edited source bytes plus the complete tree hash inventory."""
    files = source_files(artifacts, source)
    touched = {json.loads(row["arguments_json"])["path"] for row in writes}
    if not touched or not touched.issubset(files) or any(files[path][0] != "100644" for path in touched):
        raise ValueError("Retained writes require existing regular source files")
    binding = state["grant"]["repository_binding"]["binding"]
    manifest = {key: binding[key] for key in ("provider", "repository", "repository_id", "source_revision")}
    base = tree(files)
    manifest.update(
        schema_version="1.0",
        base_tree=base,
        tree=base,
        local_head="0" * 40,
        changes=[
            {"path": path, "mode": files[path][0], "deleted": False, "content_base64": base64.b64encode(files[path][1]).decode()}
            for path in sorted(touched)
        ],
    )
    return manifest, files
