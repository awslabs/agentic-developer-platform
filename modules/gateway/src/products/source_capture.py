"""Bounded, immutable Product source captures with connector-owned credentials."""

import asyncio
import hashlib
import io
import json
import os
import re
import stat
import zipfile

import boto3
import httpx
from botocore.config import Config
from fastapi import HTTPException

from src.admin.connections.github_client import GitHubAppClient, github_account_id
from src.products.source_snapshots import ArtifactRef, CapturedSource, SourceSnapshotRequest
from src.shared.models.base import new_uuid

MAX_CONTENT = 6 * 1024 * 1024
MAX_ARCHIVE = 12 * 1024 * 1024
MAX_FILES = 1000


def refused(code: str, status: int = 422) -> HTTPException:
    return HTTPException(status, detail={"code": code})


class SnapshotObjects:
    def __init__(self, s3, bucket: str):
        self.s3, self.bucket = s3, bucket

    def put(self, content: bytes, media_type: str) -> ArtifactRef:
        key = f"products/source-snapshots/{new_uuid()}"
        try:
            result = self.s3.put_object(Bucket=self.bucket, Key=key, Body=content, ContentType=media_type, IfNoneMatch="*")
        except Exception as exc:
            raise refused("connector_unavailable", 503) from exc
        version = result.get("VersionId")
        if not version or version == "null":
            raise refused("connector_unavailable", 503)
        return ArtifactRef(artifact_id=key, version=version, sha256=hashlib.sha256(content).hexdigest(), media_type=media_type, bytes=len(content))

    def get(self, artifact: ArtifactRef) -> bytes:
        if not artifact.artifact_id.startswith("products/source-snapshots/") or artifact.bytes > MAX_CONTENT:
            raise refused("source_integrity_mismatch", 409)
        try:
            result = self.s3.get_object(Bucket=self.bucket, Key=artifact.artifact_id, VersionId=artifact.version)
            stream = result["Body"]
            try:
                data = stream.read(artifact.bytes + 1)
            finally:
                stream.close()
        except Exception as exc:
            raise refused("connector_unavailable", 503) from exc
        if len(data) != artifact.bytes or hashlib.sha256(data).hexdigest() != artifact.sha256:
            raise refused("source_integrity_mismatch", 409)
        return data


def get_snapshot_objects() -> SnapshotObjects:
    bucket = os.environ.get("PRODUCT_SOURCE_SNAPSHOT_BUCKET", "")
    if not bucket:
        raise refused("connector_unavailable", 503)
    return SnapshotObjects(boto3.client("s3", config=Config(signature_version="s3v4")), bucket)


def canonical_repository(archive: bytes, request: SourceSnapshotRequest) -> tuple[bytes, bytes, int]:
    if request.exclusions:
        raise refused("unsupported_source_snapshot")
    files = {}
    root = None
    byte_limit = min(request.max_bytes, MAX_CONTENT)
    expanded_bytes = 0
    try:
        with zipfile.ZipFile(io.BytesIO(archive)) as source:
            for entry in source.infolist():
                if entry.is_dir():
                    continue
                parts = entry.filename.split("/")
                path = "/".join(parts[1:])
                if root is None:
                    root = parts[0]
                if (
                    len(parts) < 2
                    or root in {"", ".", ".."}
                    or parts[0] != root
                    or not path
                    or any(part in {"", ".", ".."} for part in parts)
                    or "\\" in entry.filename
                    or path.startswith("/")
                    or stat.S_IFMT(entry.external_attr >> 16) not in (0, stat.S_IFREG)
                    or path in files
                ):
                    raise refused("unsupported_source_snapshot")
                if len(files) >= min(request.max_files, MAX_FILES) or entry.file_size > byte_limit - expanded_bytes:
                    raise refused("unsupported_source_snapshot")
                with source.open(entry) as item:
                    data = item.read(byte_limit - expanded_bytes + 1)
                if len(data) != entry.file_size or len(data) > byte_limit - expanded_bytes:
                    raise refused("unsupported_source_snapshot")
                expanded_bytes += len(data)
                files[path] = data
    except (zipfile.BadZipFile, RuntimeError, ValueError, OSError) as exc:
        raise refused("unsupported_source_snapshot") from exc
    if not files:
        raise refused("unsupported_source_snapshot")
    output = io.BytesIO()
    entries = []
    with zipfile.ZipFile(output, "w", compression=zipfile.ZIP_STORED) as target:
        for path, data in sorted(files.items()):
            info = zipfile.ZipInfo(path, date_time=(1980, 1, 1, 0, 0, 0))
            info.external_attr = 0o100644 << 16
            target.writestr(info, data)
            entries.append(
                {"path": path, "source_revision": request.source_ref.record_revision, "bytes": len(data), "sha256": hashlib.sha256(data).hexdigest()}
            )
    content = output.getvalue()
    if len(content) > MAX_CONTENT:
        raise refused("unsupported_source_snapshot")
    manifest = json.dumps({"files": entries}, sort_keys=True, separators=(",", ":")).encode()
    return content, manifest, len(entries)


async def github_capture(binding, mapping, request: SourceSnapshotRequest) -> tuple[bytes, bytes, int]:
    revision = request.source_ref.record_revision
    if (
        binding.kind != "repository"
        or binding.provider != "github"
        or binding.installation_id != mapping.id
        or mapping.org_id != binding.tenant_id
        or mapping.provider != "github"
        or mapping.ownership_disputed
        or not re.fullmatch(r"[a-f0-9]{40}", revision)
        or github_account_id(mapping.installation_id) is None
        or github_account_id(binding.native_id) is None
    ):
        raise refused("immutable_source_required")
    from src.admin.connections.service import _get_github_app_credentials

    try:
        app_id, private_key = _get_github_app_credentials()
    except Exception as exc:
        raise refused("connector_unavailable", 503) from exc
    if not app_id or not private_key:
        raise refused("connector_unavailable", 503)
    client = GitHubAppClient(app_id, private_key)
    try:
        async with asyncio.timeout(25):
            installation_id = int(mapping.installation_id)
            repository = await client.get_installation_repository(installation_id, int(binding.native_id))
            name = repository.get("full_name")
            if (
                mapping.provider_scope_id not in (str((repository.get("owner") or {}).get("id")), (repository.get("owner") or {}).get("login"))
                or github_account_id(repository.get("id")) != github_account_id(binding.native_id)
                or github_account_id((repository.get("owner") or {}).get("id")) != github_account_id(binding.namespace)
                or not isinstance(name, str)
                or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", name)
            ):
                raise refused("not_found", 404)
            token = await client.get_installation_token(installation_id)
            if not token:
                raise refused("connector_unavailable", 503)
            headers = {"Authorization": f"Bearer {token}", "Accept": "application/vnd.github+json"}
            commit = await client._http_client.get(f"/repos/{name}/commits/{revision}", headers=headers)
            commit.raise_for_status()
            if commit.json().get("sha") != revision:
                raise refused("immutable_source_required")
            async with client._http_client.stream("GET", f"/repos/{name}/zipball/{revision}", headers=headers) as response:
                if response.status_code not in (301, 302, 307) or not response.headers.get("location"):
                    raise refused("connector_unavailable", 503)
                location = httpx.URL(response.headers["location"])
            if location.scheme != "https" or location.host != "codeload.github.com":
                raise refused("connector_unavailable", 503)
            async with httpx.AsyncClient(follow_redirects=False, trust_env=False, timeout=25) as fetch:
                async with fetch.stream("GET", str(location)) as archive_response:
                    archive_response.raise_for_status()
                    archive = bytearray()
                    async for chunk in archive_response.aiter_bytes():
                        archive.extend(chunk)
                        if len(archive) > MAX_ARCHIVE:
                            raise refused("unsupported_source_snapshot")
            return canonical_repository(bytes(archive), request)
    except httpx.HTTPStatusError as exc:
        if exc.response.status_code in (401, 403, 404):
            raise refused("not_found", 404) from exc
        raise refused("connector_unavailable", 503) from exc
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        raise refused("connector_unavailable", 503) from exc
    finally:
        await client.aclose()


async def capture_source(binding, mapping, request: SourceSnapshotRequest, objects: SnapshotObjects) -> CapturedSource:
    if binding.kind != "repository" or binding.provider != "github" or mapping is None:
        raise refused("immutable_source_required")
    content, manifest, file_count = await github_capture(binding, mapping, request)
    content_ref = await asyncio.to_thread(objects.put, content, "application/zip")
    manifest_ref = await asyncio.to_thread(objects.put, manifest, "application/json")
    return CapturedSource(
        source_ref=request.source_ref,
        exclusions=request.exclusions,
        content=content_ref,
        file_manifest=manifest_ref,
        file_count=file_count,
        expires_at=request.retain_until,
    )
