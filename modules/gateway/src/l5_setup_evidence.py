"""Read selected repository configuration without executing or capturing the repo."""

import asyncio
import base64
import hashlib
import json
import re
from urllib.parse import quote

import httpx
from fastapi import HTTPException

MAX_FILE = 6000
MAX_TOTAL = 22000
PATHS = (
    ".github/workflows",
    ".gitlab-ci.yml",
    "package.json",
    "pyproject.toml",
    "playwright.config.ts",
    "deploy/docker-compose.yml",
    "docker-compose.yml",
    "README.md",
)


def file_evidence(path, blob, revision, *, gitlab=False):
    if (
        not isinstance(blob, dict)
        or blob.get("encoding") != "base64"
        or type(blob.get("size")) is not int
        or not 0 < blob["size"] <= MAX_FILE
        or not isinstance(blob.get("content"), str)
        or len(blob["content"]) > MAX_FILE * 2
    ):
        return None
    data = base64.b64decode(blob["content"].replace("\n", ""), validate=True)
    sha = hashlib.sha1(b"blob " + str(len(data)).encode() + b"\0" + data, usedforsecurity=False).hexdigest()
    if len(data) != blob["size"] or sha != blob.get("blob_id" if gitlab else "sha"):
        raise ValueError("Repository file failed its Git blob check")
    return {
        "id": "file:" + path,
        "kind": "repository_file",
        "value": {"path": path, "revision": revision, "blob_sha": sha, "content": data.decode("utf-8")},
    }


async def github_evidence(binding, mapping, selected_branch):
    from src.admin.connections.github_client import GitHubAppClient
    from src.admin.connections.service import _get_github_app_credentials
    from src.products.l5_branch_sources import repository_owned_by_mapping

    app_id, key = _get_github_app_credentials()
    if not app_id or not key:
        raise HTTPException(503, detail={"code": "github_app_unavailable"})
    client = GitHubAppClient(app_id, key)
    try:
        async with asyncio.timeout(45):
            installation = int(mapping.installation_id)
            repo = await client.get_installation_repository(installation, int(binding.native_id))
            if not repository_owned_by_mapping(repo, binding, mapping) or not re.fullmatch(
                r"[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+", repo.get("full_name", "")
            ):
                raise HTTPException(403, detail={"code": "repository_identity_changed"})
            branch = selected_branch or repo.get("default_branch")
            base = "/repos/" + repo["full_name"]
            # The connection owns the credential; the fixed reader owns every path.
            token = await client.get_installation_token(installation)
            headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"}

            async def read(path, params=None):
                async with client._http_client.stream("GET", base + path, params=params, headers=headers) as response:
                    if response.status_code == 404:
                        return None
                    response.raise_for_status()
                    data = bytearray()
                    async for chunk in response.aiter_bytes():
                        if len(data) + len(chunk) > 1048576:
                            raise ValueError("Repository response exceeded the setup evidence bound")
                        data.extend(chunk)
                    return json.loads(data)

            branch_data = await read("/branches/" + quote(branch or "", safe=""))
            revision = ((branch_data or {}).get("commit") or {}).get("sha", "")
            if not re.fullmatch(r"[a-f0-9]{40}", revision):
                raise HTTPException(409, detail={"code": "branch_unavailable"})
            evidence = [
                {
                    "id": "repository",
                    "kind": "repository",
                    "value": {
                        "provider": "github",
                        "repository": repo["full_name"],
                        "branch": branch,
                        "head_revision": revision,
                        "saved_profile_revision": (binding.desired or {}).get("source_revision"),
                    },
                }
            ]
            selected = []
            for path in PATHS:
                value = await read("/contents/" + quote(path, safe="/"), {"ref": revision})
                if isinstance(value, list) and path == ".github/workflows":
                    for item in sorted(
                        value, key=lambda x: (not bool(re.search(r"release|deploy|ci|test|verify", x.get("path", ""))), x.get("path", ""))
                    )[:8]:
                        if (
                            item.get("type") == "file"
                            and isinstance(item.get("path"), str)
                            and re.fullmatch(r"\.github/workflows/[^/]+\.ya?ml", item["path"])
                            and type(item.get("size")) is int
                            and 0 < item["size"] <= MAX_FILE
                        ):
                            selected.append(item["path"])
                elif isinstance(value, dict) and value.get("type") == "file" and value.get("path") == path:
                    item = file_evidence(path, value, revision)
                    if item:
                        evidence.append(item)
            for path in selected:
                value = await read("/contents/" + quote(path, safe="/"), {"ref": revision})
                if isinstance(value, dict) and value.get("path") == path and value.get("type") == "file":
                    item = file_evidence(path, value, revision)
                    if item:
                        evidence.append(item)
            return bounded(evidence)
    finally:
        await client.aclose()


async def gitlab_evidence(binding, connection, selected_branch):
    from src.gitlab.managed_source import native_oauth, response_json, validate_repository
    from src.products.gitlab_snapshots import location

    repository, _ = location(binding, connection)
    async with asyncio.timeout(45), native_oauth(connection) as (client, headers):
        base = connection.instance_url + "/api/v4/projects/" + repository
        repo, _ = await response_json(client, "GET", base, headers=headers)
        validate_repository(connection, repo)
        if str(repo["id"]) != repository:
            raise ValueError("Repository identity changed")
        branch = selected_branch or repo.get("default_branch")
        commit, _ = await response_json(client, "GET", base + "/repository/commits/" + quote(branch or "", safe=""), headers=headers)
        revision = commit.get("id", "")
        if not re.fullmatch(r"[a-f0-9]{40}", revision):
            raise ValueError("Immutable repository revision unavailable")
        evidence = [
            {
                "id": "repository",
                "kind": "repository",
                "value": {
                    "provider": "gitlab",
                    "repository": repo.get("path_with_namespace"),
                    "branch": branch,
                    "head_revision": revision,
                },
            }
        ]
        for path in PATHS[1:]:
            value, _ = await response_json(
                client, "GET", base + "/repository/files/" + quote(path, safe=""), headers=headers, params={"ref": revision}, missing_ok=True
            )
            if value is None:
                continue
            if value.get("file_path") != path or value.get("commit_id") != revision:
                raise ValueError("Repository file revision changed")
            item = file_evidence(path, value, revision, gitlab=True)
            if item:
                evidence.append(item)
        return bounded(evidence)


def bounded(evidence):
    selected, remaining = [], MAX_TOTAL
    for item in evidence:
        size = len(json.dumps(item, ensure_ascii=False).encode())
        if size <= remaining:
            selected.append(item)
            remaining -= size
    selected.append(
        {
            "id": "coverage",
            "kind": "coverage",
            "value": {
                "complete": False,
                "note": (
                    "Only bounded repository configuration files were read. Missing, binary, oversized files "
                    "and external includes are not evidence. Deployed state was not queried."
                ),
                "candidate_paths": list(PATHS),
                "file_limit_bytes": MAX_FILE,
                "total_limit_bytes": MAX_TOTAL,
                "omitted_by_total_limit": len(evidence) - len(selected),
            },
        }
    )
    return selected


async def repository_evidence(binding, connection, branch):
    try:
        if binding.provider == "github":
            return await github_evidence(binding, connection, branch)
        if binding.provider == "gitlab":
            return await gitlab_evidence(binding, connection, branch)
        raise HTTPException(422, detail={"code": "repository_provider_unsupported"})
    except (httpx.HTTPError, TimeoutError, ValueError) as error:
        raise HTTPException(503, detail={"code": "setup_repository_evidence_unavailable"}) from error
