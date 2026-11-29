"""Bounded, read-only discovery of native environments for connected repositories."""

import asyncio
import re
from contextlib import asynccontextmanager
from urllib.parse import quote

import httpx
from fastapi import HTTPException

from src.products.delivery_profile import EnvironmentSource
from src.shared.models.base import utcnow


def unavailable():
    return HTTPException(409, detail={"code": "repository_environments_unavailable"})


def normalize(provider, rows):
    """Both providers expose the same metadata; tiers are suggestions, never grants."""
    if not isinstance(rows, list) or len(rows) > 100:
        raise unavailable()
    observed = utcnow().isoformat()
    result = []
    for row in rows:
        if not isinstance(row, dict) or type(row.get("id")) is not int or row["id"] <= 0:
            raise unavailable()
        name = row.get("name")
        if not isinstance(name, str) or not name.strip() or len(name) > 255 or any(ord(c) < 32 for c in name):
            raise unavailable()
        # GitHub's html_url is a settings/deployment-history link, not an app URL.
        url = row.get("external_url") if provider == "gitlab" else ""
        try:
            url = EnvironmentSource.safe_url(url or "")
        except ValueError:
            url = ""
        tier = (
            {"production": "production", "staging": "staging", "testing": "test", "development": "development", "other": "other"}.get(row.get("tier"))
            if provider == "gitlab"
            else None
        )
        result.append({"native_id": str(row["id"]), "name": name, "url": url, "suggested_class": tier, "observed_at": observed})
    if len({row["native_id"] for row in result}) != len(result):
        raise unavailable()
    return result


async def github(connection, repository_id, page):
    from src.admin.connections.service import _get_github_app_credentials
    from src.product_onboarding.source_discovery import GitHubAppClient

    app_id, private_key = _get_github_app_credentials()
    if not app_id or not private_key:
        raise unavailable()
    client = GitHubAppClient(app_id, private_key)
    try:
        installation = await client.get_installation(int(connection.installation_id))
        account = installation.get("account") or {}
        if str(installation.get("id")) != str(connection.installation_id) or connection.provider_scope_id not in (
            str(account.get("id")),
            account.get("login"),
        ):
            raise unavailable()
        repo = await client.get_installation_repository(int(connection.installation_id), int(repository_id))
        owner = repo.get("owner") or {}
        if str(repo.get("id")) != repository_id or owner.get("id") != account.get("id"):
            raise unavailable()
        if not re.fullmatch(r"[A-Za-z0-9-]{1,39}", owner.get("login", "")) or not re.fullmatch(r"[A-Za-z0-9_.-]{1,100}", repo.get("name", "")):
            raise unavailable()
        path = f"/repos/{quote(owner['login'], safe='')}/{quote(repo['name'], safe='')}/environments?per_page=100&page={page}"
        data = await client.installation_request(int(connection.installation_id), "GET", path)
        rows = normalize("github", data.get("environments"))
        total = data.get("total_count")
        if type(total) is not int or total < 0:
            raise unavailable()
        return rows, str(page + 1) if page * 100 < total else None
    finally:
        await client.aclose()


@asynccontextmanager
async def gitlab_client(db, actor, binding, connection, secrets):
    from src.gitlab.managed_source import ManagedGitlabConnection, native_oauth

    if isinstance(connection, ManagedGitlabConnection):
        async with native_oauth(connection) as (client, headers):
            yield client, connection.instance_url + "/api/v4", headers
    elif re.fullmatch(r"(?:user:)?[1-9][0-9]*", binding.namespace):
        from src.product_onboarding.expanded_provider import material

        base, token, _ = await material(connection, secrets)
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            yield client, base, {"PRIVATE-TOKEN": token}
    else:
        from src.gitlab import service

        approved, config = await service.provider(db, actor)
        association = next(
            (
                row
                for row in config.get("projects", {}).values()
                if row.get("active")
                and row.get("owner") == actor.user_id
                and str(row.get("project_id")) == binding.native_id
                and row.get("instance") == approved["url"]
            ),
            None,
        )
        if not association:
            raise unavailable()
        await service.probe(db, actor, approved, connection.id, association["repo"], int(binding.native_id))
        owned = await service.credential(db, actor, connection.id)
        token = await asyncio.to_thread(secrets.get_secret, owned.secret_arn)
        if not isinstance(token, str) or not token:
            raise unavailable()
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            yield client, approved["url"].rstrip("/") + "/api/v4", {"PRIVATE-TOKEN": token}


async def gitlab(db, actor, binding, connection, secrets, page):
    from src.gitlab.managed_source import ManagedGitlabConnection, response_json, validate_repository

    async with gitlab_client(db, actor, binding, connection, secrets) as (client, base, headers):
        path = base + "/projects/" + binding.native_id
        repo, _ = await response_json(client, "GET", path, headers=headers)
        if str(repo.get("id")) != binding.native_id:
            raise unavailable()
        if isinstance(connection, ManagedGitlabConnection):
            validate_repository(connection, repo)
        else:
            namespace = repo.get("namespace") or {}
            expected = str(namespace.get("id"))
            if namespace.get("kind") == "user":
                expected = "user:" + expected
            if binding.namespace not in (expected, repo.get("path_with_namespace")):
                raise unavailable()
        rows, paging = await response_json(client, "GET", path + "/environments", params={"page": page, "per_page": 100}, headers=headers)
    next_page = paging.get("X-Next-Page", [""])[0]
    if next_page and next_page != str(page + 1):
        raise unavailable()
    # If a provider omits pagination headers, a full page must not look complete.
    if "X-Next-Page" not in paging and isinstance(rows, list) and len(rows) == 100:
        next_page = str(page + 1)
    return normalize("gitlab", rows), next_page or None


async def discover(db, actor, binding, connection, secrets, page):
    if binding.kind != "repository" or binding.provider not in ("github", "gitlab") or not re.fullmatch(r"[1-9][0-9]{0,19}", binding.native_id):
        raise unavailable()
    try:
        async with asyncio.timeout(30):
            if binding.provider == "github":
                return await github(connection, binding.native_id, page)
            return await gitlab(db, actor, binding, connection, secrets, page)
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError, KeyError, AttributeError, HTTPException):
        raise unavailable() from None
