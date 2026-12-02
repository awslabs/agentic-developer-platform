"""Capture immutable sources from an authorized Product's managed GitLab home.

The existing native OAuth exchange remains inside Gateway. The provider's
commit, tree and blob identities are checked before sealing source artifacts.
"""

import asyncio
import base64
import hashlib
import io
import json
import re
import zipfile
from datetime import timedelta
from pathlib import PurePosixPath
from urllib.parse import quote

from fastapi import HTTPException

from src.gitlab.managed_source import ManagedGitlabConnection, native_oauth, response_json, validate_repository
from src.products.github_documents import document_location
from src.products.source_capture_metadata import MAX_TREE_ENTRIES, excluded_path, selected_capture_preflight, validate_exclusions
from src.shared.models.base import utcnow

MAX_BYTES = 64 * 1024 * 1024
MAX_FILES = 10000
SHA = re.compile(r"[a-f0-9]{40}")


def denied(code="gitlab_snapshot_unavailable", status=409):
    return HTTPException(status, detail={"code": code})


def connection_id(binding):
    return binding.installation_id or binding.credential_id or getattr(binding, "managed_gitlab_product_id", None)


async def capture_connection(db, binding, *, actor=None, grant=None):
    """Resolve existing connection authority; never accept an owner from input."""
    from src.products.source_routes import allowed_source_ref, connection_access
    from src.shared.identity.product_scope import current_l5_parent
    from src.shared.models.vault import ChannelTenantMap
    from src.shared.schemas.auth import TokenContext

    if not getattr(binding, "managed_gitlab_product_id", None):
        return await db.get(ChannelTenantMap, binding.installation_id) if binding.installation_id else None
    if grant is not None:
        from src.l5_service_identity import worker_id
        from src.products.source_snapshots import _aware

        if (
            not (
                grant.service_id == worker_id("security")
                or grant.service_id == worker_id("devops")
                and getattr(grant, "capabilities", None) == ["release_readiness"]
            )
            or grant.revoked_at is not None
            or _aware(grant.expires_at) <= utcnow()
            or not {"source:read", "source:pin"} <= set(grant.operations or [])
            or binding.managed_gitlab_product_id != grant.product_id
            or allowed_source_ref(grant, binding) is None
            or not isinstance(grant.execution_scope, dict)
            or not await current_l5_parent(db, grant)
        ):
            return None
        actor = TokenContext(
            user_id=grant.created_by,
            org_id=grant.tenant_id,
            team_id="",
            department_id="",
            account_type="human",
            expires_at=min(_aware(grant.expires_at), utcnow() + timedelta(minutes=5)),
            auth_source="l5-source-delegation",
        )
    if actor is None or actor.account_type != "human":
        return None
    return await connection_access(db, actor, binding)


def location(binding, connection):
    if (
        not isinstance(connection, ManagedGitlabConnection)
        or binding.provider != "gitlab"
        or binding.managed_gitlab_product_id != connection.id
        or binding.tenant_id != connection.org_id
        or binding.namespace != str(connection.group_id)
    ):
        raise denied()
    if binding.kind == "document":
        return document_location(binding)
    if binding.kind != "repository" or re.fullmatch(r"[1-9][0-9]{0,19}", binding.native_id) is None:
        raise denied()
    return binding.native_id, None


async def metadata(client, connection, headers, repository, revision):
    base = connection.instance_url + "/api/v4/projects/" + repository
    repo, _ = await response_json(client, "GET", base, headers=headers)
    validate_repository(connection, repo)
    if str(repo["id"]) != repository or not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise denied("immutable_source_required")
    commit, _ = await response_json(client, "GET", base + "/repository/commits/" + revision, headers=headers)
    if not isinstance(commit, dict) or commit.get("id") != revision:
        raise denied("source_integrity_mismatch")
    return base


def blob_bytes(value, *, limit, digest_field):
    if (
        not isinstance(value, dict)
        or value.get("encoding") != "base64"
        or type(value.get("size")) is not int
        or not 0 <= value["size"] <= limit
        or not isinstance(value.get("content"), str)
        or len(value["content"]) > (limit + 2) * 2
    ):
        raise denied("unsupported_source_snapshot", 422)
    try:
        data = base64.b64decode(value["content"].replace("\n", ""), validate=True)
    except ValueError:
        raise denied("source_integrity_mismatch") from None
    digest = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False).hexdigest()
    if len(data) != value["size"] or digest != value.get(digest_field):
        raise denied("source_integrity_mismatch")
    return data, digest


async def read_document(binding, connection):
    repository, path = location(binding, connection)
    revision = (binding.desired or {}).get("source_revision")
    async with asyncio.timeout(30), native_oauth(connection) as (client, headers):
        base = await metadata(client, connection, headers, repository, revision)
        value, _ = await response_json(
            client,
            "GET",
            base + "/repository/files/" + quote(path, safe=""),
            headers=headers,
            params={"ref": revision},
            limit=160000,
        )
        if value.get("file_path") != path or value.get("commit_id") != revision:
            raise denied("source_integrity_mismatch")
        content, digest = blob_bytes(value, limit=65536, digest_field="blob_id")
        return content, digest


async def observe(binding, connection, *, now=None):
    repository, path = location(binding, connection)
    if path is not None:
        _, revision = await read_document(binding, connection)
    else:
        revision = (binding.desired or {}).get("source_revision")
        async with asyncio.timeout(30), native_oauth(connection) as (client, headers):
            await metadata(client, connection, headers, repository, revision)
    observed_at = now or utcnow()
    return {
        "coverage": "complete",
        "status": "healthy",
        "observed": {
            "observed_at": observed_at.isoformat(),
            "stale_after": (observed_at + timedelta(minutes=15)).isoformat(),
            "source_revision": revision,
            "native_id": binding.native_id,
            "namespace": binding.namespace,
            "managed_home_revision": connection.revision,
        },
    }


async def repository_files(binding, connection, request):
    repository, _ = location(binding, connection)
    limit = min(request.max_bytes, MAX_BYTES)
    file_limit = min(request.max_files, MAX_FILES)
    validate_exclusions(request.exclusions)
    files, total = [], 0
    async with asyncio.timeout(240), native_oauth(connection) as (client, headers):
        base = await metadata(client, connection, headers, repository, request.source_ref.record_revision)
        selected, _ = await repository_tree(client, headers, base, request.source_ref.record_revision, request.exclusions, file_limit=file_limit)
        for item in selected:
            value, _ = await response_json(
                client,
                "GET",
                base + "/repository/blobs/" + item["id"],
                headers=headers,
                limit=min(2 * (limit - total + 2) + 4096, 2 * MAX_BYTES + 4096),
            )
            data, digest = blob_bytes(value, limit=limit - total, digest_field="sha")
            if digest != item["id"]:
                raise denied("source_integrity_mismatch")
            total += len(data)
            files.append((item["path"], data, item["mode"]))
    if not files:
        raise denied("empty_source_selection", 422)
    return files


async def repository_tree(client, headers, base, revision, exclusions, *, file_limit=MAX_TREE_ENTRIES):
    """One complete pinned tree, shared by capture and metadata-only preflight."""
    selected, seen, excluded_count = [], set(), 0
    for page in range(1, 1002):
        tree, paging = await response_json(
            client,
            "GET",
            base + "/repository/tree",
            headers=headers,
            params={"ref": revision, "recursive": "true", "page": page, "per_page": 100},
        )
        if not isinstance(tree, list) or len(tree) > 100 or "X-Next-Page" not in paging:
            raise denied("source_metadata_incomplete")
        for item in tree:
            path = item.get("path") if isinstance(item, dict) else None
            if (
                not isinstance(path, str)
                or not path
                or len(path) > 1024
                or "\\" in path
                or any(ord(c) < 32 for c in path)
                or ":" in path.split("/", 1)[0]
                or any(p in {"", ".", ".."} for p in path.split("/"))
                or path in seen
            ):
                raise denied("source_metadata_invalid")
            seen.add(path)
            if len(seen) > MAX_TREE_ENTRIES:
                raise denied("source_metadata_incomplete")
            if item.get("type") == "tree":
                continue
            if excluded_path(path, exclusions):
                excluded_count += 1
                continue
            if (
                item.get("type") != "blob"
                or item.get("mode") not in {"100644", "100755"}
                or not isinstance(item.get("id"), str)
                or not SHA.fullmatch(item["id"])
            ):
                raise denied("unsupported_source_snapshot", 422)
            if len(selected) >= file_limit:
                raise denied("unsupported_source_snapshot", 422)
            selected.append(item)
        next_page = paging["X-Next-Page"]
        if next_page == [""]:
            return selected, excluded_count
        if next_page != [str(page + 1)]:
            raise denied("source_metadata_incomplete")
    raise denied("source_metadata_incomplete")


async def repository_preflight(binding, connection, reference, exclusions):
    """Read tree entries and HEAD file metadata; never download source contents."""
    repository, _ = location(binding, connection)
    validate_exclusions(exclusions)
    revision = reference["record_revision"]
    async with asyncio.timeout(25), native_oauth(connection) as (client, headers):
        base = await metadata(client, connection, headers, repository, revision)
        selected, excluded_count = await repository_tree(client, headers, base, revision, exclusions)
        # GitLab tree entries omit sizes. Its repository-files HEAD API exposes
        # size plus immutable commit/blob identities without returning content.
        for offset in range(0, len(selected), 8):

            async def inspect(item):
                async with client.stream(
                    "HEAD",
                    base + "/repository/files/" + quote(item["path"], safe=""),
                    headers=headers,
                    params={"ref": revision},
                ) as response:
                    if response.status_code != 200:
                        raise denied("source_metadata_unavailable")
                    size = response.headers.get("X-Gitlab-Size", "")
                    if (
                        not re.fullmatch(r"0|[1-9][0-9]{0,19}", size)
                        or response.headers.get("X-Gitlab-Blob-Id") != item["id"]
                        or response.headers.get("X-Gitlab-Commit-Id") != revision
                        or response.headers.get("X-Gitlab-File-Path") != item["path"]
                    ):
                        raise denied("source_metadata_invalid")
                    return {**item, "size": int(size)}

            # Await every reader before closing/revoking its native OAuth token.
            results = await asyncio.gather(*(inspect(item) for item in selected[offset : offset + 8]), return_exceptions=True)
            for index, result in enumerate(results):
                if isinstance(result, BaseException):
                    raise result
                selected[offset + index] = result
    return selected_capture_preflight(selected, excluded_count, exclusions, max_bytes=MAX_BYTES, max_files=MAX_FILES)


async def capture(binding, connection, request):
    reference = request.source_ref
    if (
        reference.tenant_id != binding.tenant_id
        or reference.project_id != binding.project_id
        or reference.record_id != binding.native_id
        or reference.source_connection_id != connection_id(binding)
    ):
        raise denied()
    if binding.kind == "document":
        if reference.record_type != "document" or request.exclusions:
            raise denied("unsupported_source_snapshot", 422)
        data, digest = await read_document(binding, connection)
        if digest != reference.record_revision:
            raise denied("source_integrity_mismatch")
        _, path = location(binding, connection)
        files = [(path, data, "100644")]
        suffix = PurePosixPath(path).suffix.lower()
        if suffix == ".pdf":
            if not data.startswith(b"%PDF-"):
                raise denied("unsupported_source_snapshot", 422)
            media_type = "application/pdf"
        else:
            data.decode("utf-8")
            media_type = "text/markdown" if suffix in {".md", ".markdown"} else "text/plain"
        content = data
    else:
        if reference.record_type != "repository_commit":
            raise denied("immutable_source_required")
        files = await repository_files(binding, connection, request)
        output = io.BytesIO()
        with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as archive:
            for path, data, mode in sorted(files):
                info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
                info.external_attr = int(mode, 8) << 16
                archive.writestr(info, data)
        content, media_type = output.getvalue(), "application/zip"
    if not content or len(content) > min(request.max_bytes, MAX_BYTES):
        raise denied("unsupported_source_snapshot", 422)
    manifest = json.dumps(
        {
            "source_ref": reference.model_dump(),
            "exclusions": request.exclusions,
            "files": [
                {
                    "path": path,
                    "source_ref": reference.model_dump(),
                    "source_revision": reference.record_revision,
                    "bytes": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
                for path, data, _ in sorted(files)
            ],
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode()
    return content, manifest, len(files), media_type
