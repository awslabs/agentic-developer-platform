"""Canonical read-only visibility for a stopped Task's distinct successor.

Absence is a current observation, never a claim that no provider effect occurred.
No caller-supplied URL, HTTP method, token or success label is accepted.
"""

from __future__ import annotations

import asyncio
import re
from urllib.parse import parse_qs, quote, urlsplit

import httpx

from src.agentauth.github_operation_service import installation_token
from src.agentauth.github_operations import OperationRefusedError
from src.agentauth.task_repository_policy import validate_frozen_repository
from src.agentauth.task_repository_publication import task_publication_branch
from src.agentauth.task_repository_source import authorize_source_connection

CONTRACT = "task-publication-canonical-visibility-v1"


def validate_visibility(value, *, task_id, frozen, publication_operation_id=None):
    binding = frozen["binding"]
    expected = {
        "contract": CONTRACT,
        "provider": "github",
        "repository": binding["repository"],
        "repository_id": binding["repository_id"],
        "base_branch": binding["base_branch"],
        "source_revision": binding["source_revision"],
        "branch": task_publication_branch(task_id, publication_operation_id),
        "branch_http_status": 404,
        "pull_request_state": "all",
        "pull_request_count": 0,
        "pagination_complete": True,
    }
    if (
        not isinstance(value, dict)
        or set(value) != {*expected, "pages"}
        or any(type(value.get(key)) is not type(item) or value.get(key) != item for key, item in expected.items())
        or type(value["pages"]) is not int
        or not 1 <= value["pages"] <= 32
    ):
        raise ValueError("Canonical publication visibility is incomplete or differs")


def _links(headers):
    """Reject malformed/duplicate links before a forgiving HTTP parser loses them."""
    raw = headers.get_list("link")
    if sum(len(value) for value in raw) > 8192:
        raise OperationRefusedError("Canonical pagination header exceeds bound")
    parsed = {}
    for header in raw:
        for entry in header.split(","):
            match = re.fullmatch(r'\s*<([^<>\s]+)>;\s*rel="(next|last|first|prev)"\s*', entry)
            if not match or match[2] in parsed:
                raise OperationRefusedError("Canonical pagination header is malformed or ambiguous")
            parsed[match[2]] = {"url": match[1]}
    return parsed


async def observe_stopped_publication(*, db, tenant, task_id, frozen, reauthorize, provider_client=None, publication_operation_id=None):
    validate_frozen_repository(frozen)
    binding = frozen["binding"]
    branch = task_publication_branch(task_id, publication_operation_id)
    if binding["provider"] != "github" or not binding.get("source_revision") or branch == binding["base_branch"]:
        raise OperationRefusedError("Stopped publication requires an exact distinct GitHub branch and frozen source")

    async def authorize():
        await reauthorize()
        return await authorize_source_connection(db=db, tenant=tenant, binding=binding)

    installation = await authorize()
    token = await installation_token(
        org_id=tenant,
        installation_id=installation,
        repository=binding["repository"],
        permissions={"contents": "read", "pull_requests": "read", "metadata": "read"},
    )
    owned = provider_client is None
    client = provider_client or httpx.AsyncClient(timeout=20, follow_redirects=False, trust_env=False)
    headers = {"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json", "X-GitHub-Api-Version": "2022-11-28"}
    repo_path = "/repos/" + binding["repository"]

    missing = object()

    async def get(path, *, params=None, absent=False):
        await authorize()
        async with client.stream("GET", "https://api.github.com" + path, headers=headers, params=params, follow_redirects=False) as response:
            if absent and response.status_code == 404:
                return missing, {}
            if response.status_code != 200:
                raise OperationRefusedError("Canonical provider observation is unavailable")
            raw = bytearray()
            async for part in response.aiter_bytes():
                raw.extend(part)
                if len(raw) > 1048576:
                    raise OperationRefusedError("Canonical provider observation exceeds bound")
            import json

            return json.loads(raw), _links(response.headers)

    async def repository_and_refs():
        repository, _ = await get(repo_path)
        if (
            not isinstance(repository, dict)
            or type(repository.get("id")) is not int
            or str(repository["id"]) != binding["repository_id"]
            or repository.get("full_name") != binding["repository"]
        ):
            raise OperationRefusedError("Canonical repository identity differs")
        base, _ = await get(repo_path + "/git/ref/heads/" + quote(binding["base_branch"], safe=""))
        if (
            not isinstance(base, dict)
            or base.get("ref") != "refs/heads/" + binding["base_branch"]
            or base.get("object", {}).get("type") != "commit"
            or base.get("object", {}).get("sha") != binding["source_revision"]
        ):
            raise OperationRefusedError("Frozen publication base moved")
        old, _ = await get(repo_path + "/git/ref/heads/" + quote(branch, safe=""), absent=True)
        if old is not missing:
            raise OperationRefusedError("Old Task branch is visible")

    try:
        async with asyncio.timeout(120):
            await repository_and_refs()
            path = repo_path + "/pulls"
            query = {"head": binding["repository"].split("/")[0] + ":" + branch, "state": "all", "per_page": "100"}
            for page in range(1, 33):
                pulls, links = await get(path, params={**query, "page": str(page)})
                if not isinstance(pulls, list) or pulls:
                    # A closed/merged PR, foreign head or ambiguous search result
                    # is sufficient to block. Never adopt or delete it here.
                    raise OperationRefusedError("Old Task pull request is visible or search is ambiguous")
                for relation, link in links.items():
                    url = urlsplit(link.get("url", ""))
                    parsed = parse_qs(url.query, strict_parsing=True)
                    if (
                        relation not in {"next", "last", "first", "prev"}
                        or url.scheme != "https"
                        or url.netloc != "api.github.com"
                        or url.path != path
                        or url.fragment
                        or set(parsed) != {*query, "page"}
                        or any(parsed[key] != [value] for key, value in query.items())
                        or len(parsed["page"]) != 1
                        or not parsed["page"][0].isdigit()
                        or not 1 <= int(parsed["page"][0]) <= 32
                        or (relation == "next" and int(parsed["page"][0]) != page + 1)
                    ):
                        raise OperationRefusedError("Canonical pull-request pagination differs")
                if "next" not in links:
                    if "last" in links and int(parse_qs(urlsplit(links["last"]["url"]).query)["page"][0]) > page:
                        raise OperationRefusedError("Canonical pull-request pagination is incomplete")
                    break
            else:
                raise OperationRefusedError("Canonical pull-request pagination exceeds bound")
            await repository_and_refs()
            await authorize()
            result = {
                "contract": CONTRACT,
                "provider": "github",
                "repository": binding["repository"],
                "repository_id": binding["repository_id"],
                "base_branch": binding["base_branch"],
                "source_revision": binding["source_revision"],
                "branch": branch,
                "branch_http_status": 404,
                "pull_request_state": "all",
                "pull_request_count": 0,
                "pagination_complete": True,
                "pages": page,
            }
            validate_visibility(result, task_id=task_id, frozen=frozen, publication_operation_id=publication_operation_id)
            return result
    finally:
        if owned:
            await client.aclose()
