"""Directory navigation over the existing current structural file index."""

from pathlib import PurePosixPath

from fastapi import HTTPException
from sqlalchemy import text

FILE_LIMIT = 20000
CONTAINERS = {"modules", "packages", "apps", "services", "libs"}
SUPPORT = {".github", "docs", "doc", "tests", "test", "scripts", "examples", "demos", "codebuild"}


def validate_directory(directory):
    if not isinstance(directory, str) or len(directory) > 512 or "\\" in directory or any(ord(c) < 32 for c in directory):
        raise HTTPException(422, "Invalid source directory")
    if directory and (directory.startswith("/") or any(p in {"", ".", ".."} for p in directory.split("/"))):
        raise HTTPException(422, "Invalid source directory")
    return directory


def directory_entries(files, directory, *, limit=200):
    """Counts describe indexed files, not inferred services or runtime dependencies."""
    entries = {}
    prefix = directory + "/" if directory else ""
    for row in files:
        path = row["file"]
        if not isinstance(path, str) or not path.startswith(prefix):
            continue
        parts = path[len(prefix) :].split("/")
        depth = 2 if not directory and parts[0] in CONTAINERS and len(parts) > 2 else 1
        relative = "/".join(parts[:depth])
        target = prefix + relative
        kind = "directory" if len(parts) > depth else "file"
        entry = entries.setdefault(
            target,
            {
                "path": target,
                "name": relative,
                "type": kind,
                "file_count": 0,
                "record_id": row["record_id"],
                "support": path.split("/")[0] in SUPPORT,
            },
        )
        entry["file_count"] += 1
    ordered = sorted(entries.values(), key=lambda x: (x["support"], x["type"] != "directory", x["path"]))
    return ordered[:limit], len(ordered) > limit


async def inventory_window(db, scope, max_nodes, directory, scope_from, scope_where, map_rows):
    publications = (
        (
            await db.execute(
                text("SELECT p.id::text AS publication_id, p.source_revision, p.artifact_manifest " + scope_from + scope_where + " LIMIT 2"), scope
            )
        )
        .mappings()
        .all()
    )
    if len(publications) != 1:
        return [], True, []
    publication = publications[0]
    scoped = {**scope, "publication": publication["publication_id"], "file_limit": FILE_LIMIT + 1}
    # Equalities match the ordered partial index; only file entries are read.
    files = list(
        (
            await db.execute(
                text("""SELECT r.record_id, r.payload->>'file' AS file, r.native_ref, r.evidence_refs
        FROM understanding_records r WHERE r.publication_id=CAST(:publication AS uuid)
        AND r.kind='entity' AND r.kind!='annotation' AND (r.kind='edge' AND r.relation_type='calls')=false
        AND (CASE WHEN r.payload->>'type'='file' THEN 0 ELSE 1 END)=0
        ORDER BY r.payload->>'file',r.record_id LIMIT :file_limit"""),
                scoped,
            )
        )
        .mappings()
        .all()
    )
    truncated = len(files) > FILE_LIMIT
    files = files[:FILE_LIMIT]
    manifest = publication.get("artifact_manifest")
    artifacts = (
        {tuple(ref.get(key) for key in ("bucket", "object_key", "version_id", "sha256")) for ref in manifest if isinstance(ref, dict)}
        if isinstance(manifest, list) and 0 < len(manifest) <= 128
        else set()
    )
    if not artifacts or len(artifacts) != len(manifest):
        return [], True, []
    if any(
        not isinstance(r["native_ref"], dict)
        or any(
            r["native_ref"].get(k) != v
            for k, v in {
                "tenant_id": scope["tenant"],
                "product_id": scope["product"],
                "source_id": scope["asset"],
                "native_revision": publication["source_revision"],
            }.items()
        )
        or not isinstance(r["file"], str)
        or str(PurePosixPath(r["file"])) != r["file"]
        or ".." in r["file"].split("/")
        or r["file"].startswith("/")
        or not isinstance(r["evidence_refs"], list)
        or not r["evidence_refs"]
        or any(
            not isinstance(ref, dict)
            or tuple(ref.get(key) for key in ("bucket", "object_key", "version_id", "sha256")) not in artifacts
            or type(ref.get("start")) is not int
            or type(ref.get("end")) is not int
            or ref["start"] < 0
            or ref["end"] <= ref["start"]
            for ref in r["evidence_refs"]
        )
        for r in files
    ):
        return [], True, []
    entries, clipped = directory_entries(files, directory, limit=max_nodes)
    if not entries:
        return [], truncated or clipped, []
    rows = list(
        (
            await db.execute(
                text(
                    map_rows
                    + """ AND p.id=CAST(:publication AS uuid)
        AND r.kind='entity' AND r.record_id=ANY(CAST(:ids AS text[])) ORDER BY r.record_id"""
                ),
                {**scoped, "ids": [e["record_id"] for e in entries]},
            )
        )
        .mappings()
        .all()
    )
    if {r["record_id"] for r in rows} != {e["record_id"] for e in entries}:
        return [], True, []
    return rows, truncated or clipped, entries
