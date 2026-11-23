"""Bounded, agent-selected repository reads through the Product connection."""

import asyncio
import base64
import hashlib
import json
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException

MAX_FILE = 262144
WINDOW = 4000


def search_page(entries, query, revision, offset, *, complete=True, next_offset=None, match_offset=0):
    """Search paths at an immutable commit; never treat a partial tree as absence."""
    terms = query.casefold().split()
    matches = []
    for item in entries:
        path = item.get("path", "")
        if item.get("type") not in {"blob", "file"} or item.get("mode", "100644") not in {"100644", "100755"}:
            continue
        try:
            safe_path(path)
        except ValueError:
            continue
        if all(term in path.casefold() for term in terms):
            matches.append({"path": path, "kind": "file"})
    return evidence(
        "repository_search",
        {
            "query": query,
            "revision": revision,
            "entries": matches[match_offset : match_offset + 40],
            "complete": complete,
            "next_offset": match_offset + 40 if match_offset + 40 < len(matches) else next_offset,
            "offset": offset,
            "note": "Path matches only. Read definitions and their referenced deployment inputs before linking code to a live workload.",
        },
    )


def safe_path(path, *, directory=False):
    if not isinstance(path, str) or len(path) > 512 or path.startswith("/") or "\\" in path:
        raise ValueError("Use a repository-relative path")
    if not path and directory:
        return path
    if not path or any(part in {"", ".", "..", ".git"} for part in path.split("/")):
        raise ValueError("Use a repository-relative path")
    if any(re.search(r"(^\.env($|\.)|\.(pem|key|p12|tfstate)(\.|$))", part, re.I) for part in path.split("/")):
        raise ValueError("Credential and state files are not setup evidence")
    return path


def file_window(path, blob, revision, offset, *, gitlab=False):
    if not isinstance(blob, dict) or blob.get("encoding") != "base64" or type(blob.get("size")) is not int or not 0 <= blob["size"] <= MAX_FILE:
        return {"path": path, "revision": revision, "available": False, "reason": "file_missing_binary_or_over_limit"}
    encoded = blob.get("content", "")
    if not isinstance(encoded, str) or len(encoded) > MAX_FILE * 2:
        raise ValueError("Repository response exceeds file bound")
    raw = base64.b64decode(encoded.replace("\n", ""), validate=True)
    sha = hashlib.sha1(b"blob " + str(len(raw)).encode() + b"\0" + raw, usedforsecurity=False).hexdigest()
    if len(raw) != blob["size"] or sha != blob.get("blob_id" if gitlab else "sha"):
        raise ValueError("Repository blob identity mismatch")
    raw.decode("utf-8")  # Do not expose a binary file as source text.
    if b"\0" in raw or offset > len(raw):
        raise ValueError("File is binary or offset is outside the file")
    raw[:offset].decode("utf-8")
    window = raw[offset : offset + WINDOW]
    while window:
        try:
            content = window.decode("utf-8")
            break
        except UnicodeDecodeError:
            window = window[:-1]
    else:
        content = ""
    end = offset + len(window)
    return {
        "path": path,
        "revision": revision,
        "blob_sha": sha,
        "available": True,
        "byte_length": len(raw),
        "offset": offset,
        "next_offset": end if end < len(raw) else None,
        "content": content,
    }


async def inspect_repository(binding, connection, query, *, revision=None):
    """Only identity resolves a branch; all subsequent reads use that exact SHA."""
    kind = query["kind"]
    path = safe_path(query.get("path", ""), directory=kind != "repository_file")
    offset = query.get("offset", 0)
    if kind != "repository_identity" and (not isinstance(revision, str) or not re.fullmatch(r"[a-f0-9]{40}", revision)):
        raise ValueError("A pinned repository revision is required")
    try:
        async with asyncio.timeout(20):
            if binding.provider == "github":
                return await _github(binding, connection, kind, path, offset, revision, query.get("branch"), query.get("query"))
            if binding.provider == "gitlab":
                return await _gitlab(binding, connection, kind, path, offset, revision, query.get("branch"), query.get("query"))
            raise ValueError("Unsupported repository provider")
    except (httpx.HTTPError, TimeoutError, ValueError, UnicodeError):
        raise HTTPException(409, detail={"code": "setup_repository_read_unavailable"}) from None


def evidence(kind, value):
    return [
        {
            "id": "repository" if kind == "repository_identity" else kind,
            "kind": "repository" if kind == "repository_identity" else kind,
            "value": value,
        }
    ]


async def _github(binding, mapping, kind, path, offset, revision, branch=None, search=None):
    from src.admin.connections.github_client import GitHubAppClient
    from src.admin.connections.service import _get_github_app_credentials
    from src.products.l5_branch_sources import repository_owned_by_mapping

    app_id, key = _get_github_app_credentials()
    if not app_id or not key:
        raise HTTPException(503, detail={"code": "github_app_unavailable"})
    client = GitHubAppClient(app_id, key)
    try:
        installation = int(mapping.installation_id)
        repo = await client.get_installation_repository(installation, int(binding.native_id))
        if not repository_owned_by_mapping(repo, binding, mapping) or not re.fullmatch(r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo.get("full_name", "")):
            raise ValueError("Repository ownership changed")
        base = "/repos/" + repo["full_name"]
        token = await client.get_installation_token(installation)
        headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}

        async def read(suffix, params=None, *, maximum=1048576):
            async with client._http_client.stream("GET", base + suffix, headers=headers, params=params) as response:
                if response.status_code == 404:
                    return None
                response.raise_for_status()
                data = bytearray()
                async for chunk in response.aiter_bytes():
                    if len(data) + len(chunk) > maximum:
                        raise ValueError("Repository response exceeds bound")
                    data.extend(chunk)
                return json.loads(data)

        if kind == "repository_identity":
            branch = branch or repo.get("default_branch")
            row = await read("/branches/" + quote(branch or "", safe=""))
            sha = ((row or {}).get("commit") or {}).get("sha", "")
            if not re.fullmatch(r"[a-f0-9]{40}", sha):
                raise ValueError("Repository branch unavailable")
            return evidence(kind, {"provider": "github", "repository": repo["full_name"], "branch": branch, "head_revision": sha})
        if kind == "repository_search":
            row = await read("/git/trees/" + revision, {"recursive": "1"}, maximum=8388608)
            if not isinstance(row, dict) or not isinstance(row.get("tree"), list):
                raise ValueError("Repository tree unavailable")
            entries = [item for item in row["tree"] if not path or item.get("path", "").startswith(path + "/")]
            return search_page(entries, search, revision, offset, complete=not row.get("truncated", False), match_offset=offset)
        row = await read("/contents/" + quote(path, safe="/"), {"ref": revision})
        if kind == "repository_tree":
            if not isinstance(row, list):
                raise ValueError("Directory unavailable")
            entries = [
                {"path": item["path"], "kind": item["type"]}
                for item in row
                if item.get("type") in {"file", "dir"} and isinstance(item.get("path"), str)
            ]
            entries.sort(key=lambda item: item["path"])
            return evidence(
                kind,
                {
                    "path": path,
                    "revision": revision,
                    "entries": entries[offset : offset + 20],
                    "next_offset": offset + 20 if offset + 20 < len(entries) else None,
                    "complete": len(row) < 1000,
                    "note": "Directories with 1000 entries may be truncated by GitHub.",
                },
            )
        if not isinstance(row, dict) or row.get("type") != "file" or row.get("path") != path:
            raise ValueError("Regular repository file unavailable")
        return evidence(kind, file_window(path, row, revision, offset))
    finally:
        await client.aclose()


async def _gitlab(binding, connection, kind, path, offset, revision, branch=None, search=None):
    from src.gitlab.managed_source import native_oauth, response_json, validate_repository
    from src.products.gitlab_snapshots import location

    repository, _ = location(binding, connection)
    async with native_oauth(connection) as (client, headers):
        base = connection.instance_url + "/api/v4/projects/" + repository
        repo, _ = await response_json(client, "GET", base, headers=headers)
        validate_repository(connection, repo)
        if str(repo["id"]) != repository:
            raise ValueError("Repository ownership changed")
        if kind == "repository_identity":
            branch = branch or repo.get("default_branch")
            row, _ = await response_json(client, "GET", base + "/repository/commits/" + quote(branch or "", safe=""), headers=headers)
            sha = row.get("id", "")
            if not re.fullmatch(r"[a-f0-9]{40}", sha):
                raise ValueError("Repository branch unavailable")
            return evidence(kind, {"provider": "gitlab", "repository": repo.get("path_with_namespace"), "branch": branch, "head_revision": sha})
        if kind == "repository_search":
            if offset % 40:
                raise ValueError("Use the supplied search continuation")
            rows, paging = await response_json(
                client,
                "GET",
                base + "/repository/tree",
                headers=headers,
                params={"ref": revision, "path": path, "recursive": True, "per_page": 40, "page": offset // 40 + 1},
            )
            if not isinstance(rows, list):
                raise ValueError("Repository tree unavailable")
            return search_page(rows, search, revision, offset, next_offset=offset + 40 if (paging.get("X-Next-Page") or [""])[0] else None)
        if kind == "repository_tree":
            if offset % 20:
                raise ValueError("Use the supplied directory continuation")
            rows, paging = await response_json(
                client,
                "GET",
                base + "/repository/tree",
                headers=headers,
                params={"ref": revision, "path": path, "per_page": 20, "page": offset // 20 + 1},
            )
            if not isinstance(rows, list):
                raise ValueError("Directory unavailable")
            next_page = (paging.get("X-Next-Page") or [""])[0]
            return evidence(
                kind,
                {
                    "path": path,
                    "revision": revision,
                    "entries": [
                        {"path": row["path"], "kind": "dir" if row["type"] == "tree" else "file"}
                        for row in rows
                        if row.get("mode") in {"040000", "100644", "100755"}
                    ],
                    "next_offset": offset + 20 if next_page else None,
                    "complete": True,
                },
            )
        row, _ = await response_json(client, "GET", base + "/repository/files/" + quote(path, safe=""), headers=headers, params={"ref": revision})
        if row.get("file_path") != path:
            raise ValueError("Repository file identity changed")
        return evidence(kind, file_window(path, row, revision, offset, gitlab=True))
