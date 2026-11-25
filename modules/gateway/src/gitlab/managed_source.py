"""Read a Product's managed GitLab home using its current human's native OAuth.

No vault entry or provider token is persisted. The connector receives native
response data only; the short-lived OAuth credential stays inside the trusted control plane.
"""

import asyncio
import hashlib
import json
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta

import httpx
from fastapi import HTTPException
from sqlalchemy import select

from src.auth import gitlab_sso
from src.gitlab import homes
from src.gitlab.config import host
from src.gitlab.home_models import ProductGitlabHome
from src.products.models import ProductProjectBinding
from src.shared.models.base import utcnow

MAX_BYTES = 1 << 20


def refuse():
    raise HTTPException(404, detail={"code": "managed_gitlab_source_unavailable"})


@dataclass(frozen=True)
class ManagedGitlabConnection:
    id: str
    org_id: str
    instance_url: str
    group_id: int
    full_path: str
    membership_digest: str
    subject: str
    native_user_id: int

    @property
    def revision(self):
        # Verification belongs to the shared Product home. The requesting human
        # is pinned separately in the discovery operation's connection fence.
        home = [self.id, self.org_id, self.instance_url, self.group_id, self.full_path, self.membership_digest]
        return hashlib.sha256(json.dumps(home, separators=(",", ":")).encode()).hexdigest()


async def resolve(db, actor, product_id, *, project_id=None):
    # Native repository selection uses GitLab's own OAuth and Product authority.
    # Optional DevLake enrichment keeps its separate admission checks at dispatch.
    if actor.account_type != "human" or not homes.enabled():
        return None
    try:
        product, member = await homes.scoped_product(db, actor, product_id)
        await db.refresh(product)
        if project_id is not None and not await db.scalar(
            select(ProductProjectBinding.id).where(
                ProductProjectBinding.tenant_id == actor.org_id,
                ProductProjectBinding.product_id == product_id,
                ProductProjectBinding.project_id == project_id,
                ProductProjectBinding.valid_to.is_(None),
            )
        ):
            return None
        url = await asyncio.to_thread(gitlab_sso._discover_gitlab_url)
        if not url or (await homes.home_view(db, product, host(url)))["status"] != "ready":
            return None
        identity = await homes.login_identity(db, member)
        home = await db.get(ProductGitlabHome, (actor.org_id, product_id), populate_existing=True)
        if not identity or not home or identity["id"] not in home.members:
            return None
        return ManagedGitlabConnection(
            product_id,
            actor.org_id,
            host(url),
            home.group_id,
            home.full_path,
            home.membership_digest,
            identity["id"],
            home.members[identity["id"]],
        )
    except HTTPException as error:
        if error.status_code in (403, 404):
            return None
        raise


async def binding_connection(db, actor, binding):
    if binding.provider != "gitlab" or binding.kind not in {"repository", "document"} or binding.tenant_id != actor.org_id:
        return None
    connection = await resolve(db, actor, binding.managed_gitlab_product_id, project_id=binding.project_id)
    repository = binding.native_id
    if binding.kind == "document":
        from src.products.github_documents import document_location

        try:
            repository, _ = document_location(binding)
        except ValueError:
            return None
    if connection is None or binding.namespace != str(connection.group_id) or not re.fullmatch(r"[1-9][0-9]{0,19}", repository):
        return None
    return connection


async def response_json(client, method, url, *, limit=MAX_BYTES, expected=200, missing_ok=False, **kwargs):
    async with client.stream(method, url, **kwargs) as response:
        if response.status_code == 404 and missing_ok:
            return None, {}
        if response.status_code != expected:
            refuse()
        data = bytearray()
        async for chunk in response.aiter_bytes():
            if len(data) + len(chunk) > limit:
                refuse()
            data.extend(chunk)
        paging = {key: [response.headers[key]] for key in ("X-Next-Page", "X-Page", "X-Per-Page", "X-Total-Pages") if key in response.headers}
        return json.loads(data), paging


def validate_repository(connection, row):
    if (
        not isinstance(row, dict)
        or type(row.get("id")) is not int
        or row["id"] < 1
        or not isinstance(row.get("namespace"), dict)
        or row.get("namespace", {}).get("id") != connection.group_id
        or row.get("namespace", {}).get("kind") != "group"
        or not isinstance(row.get("path_with_namespace"), str)
        or row["path_with_namespace"].rsplit("/", 1)[0] != connection.full_path
    ):
        refuse()


@asynccontextmanager
async def native_oauth(connection):
    """Keep the current human’s temporary native credential inside the control plane."""
    key = await asyncio.to_thread(gitlab_sso._load_signing_key)
    if not key:
        refuse()
    try:
        async with httpx.AsyncClient(timeout=10, follow_redirects=False, trust_env=False) as client:
            issued, _ = await response_json(
                client,
                "POST",
                connection.instance_url + "/-/adp/cli/token",
                limit=16384,
                json={"assertion": gitlab_sso.mint_cli_assertion(connection.subject, connection.org_id, key)},
            )
            if not isinstance(issued, dict):
                refuse()
            token, client_id = issued.get("access_token"), issued.get("client_id")
            if not isinstance(token, str) or not token or not isinstance(client_id, str) or not client_id:
                refuse()
            try:
                if (
                    issued.get("subject") != connection.subject
                    or issued.get("user_id") != connection.native_user_id
                    or issued.get("token_type") != "Bearer"
                ):
                    refuse()
                yield client, {"Authorization": "Bearer " + token}
            finally:
                # Revoke the temporary access/refresh-token pair even on a denied read.
                async with client.stream("POST", connection.instance_url + "/oauth/revoke", data={"token": token, "client_id": client_id}) as revoked:
                    if revoked.status_code != 200:
                        refuse()
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        refuse()


async def read(connection, method, path, query, body=None):
    """One bounded provider GET through the existing native OAuth exchange."""
    project = re.fullmatch(r"projects/([1-9][0-9]{0,19})", path)
    group_paths = {f"groups/{connection.group_id}/projects", f"groups/{connection.group_id}/subgroups"}
    if method != "GET" or body is not None or not (project or path in group_paths):
        refuse()
    if project:
        if query:
            refuse()
    else:
        allowed = {"page", "per_page"} | (
            {"archived", "min_access_level", "with_shared", "include_subgroups"} if path.endswith("/projects") else set()
        )
        if set(query) != allowed or any(not isinstance(v, list) or len(v) != 1 or not isinstance(v[0], str) for v in query.values()):
            refuse()
        if not re.fullmatch(r"[1-5]", query["page"][0]) or not re.fullmatch(r"[1-9][0-9]?|100", query["per_page"][0]):
            refuse()
        if path.endswith("/projects") and any(
            query[key] != [value]
            for key, value in {
                "archived": "false",
                "min_access_level": "20",
                "with_shared": "false",
                "include_subgroups": "false",
            }.items()
        ):
            refuse()
    try:
        async with native_oauth(connection) as (client, authorization):
            data, paging = await response_json(
                client,
                "GET",
                connection.instance_url + "/api/v4/" + path,
                params={key: value[0] for key, value in query.items()},
                headers=authorization,
            )
        if project:
            validate_repository(connection, data)
            if str(data["id"]) != project[1]:
                refuse()
        else:
            if not isinstance(data, list) or len(data) > int(query["per_page"][0]):
                refuse()
            for row in data:
                if path.endswith("/projects"):
                    validate_repository(connection, row)
                elif (
                    not isinstance(row, dict)
                    or row.get("parent_id") != connection.group_id
                    or not isinstance(row.get("full_path"), str)
                    or row["full_path"].rsplit("/", 1)[0] != connection.full_path
                ):
                    refuse()
        return data, paging
    except (httpx.HTTPError, ValueError, KeyError, TypeError):
        refuse()


async def observe(binding, connection, *, now=None):
    try:
        if binding.kind == "document" or (binding.desired or {}).get("source_revision"):
            from src.products.gitlab_snapshots import observe as observe_snapshot

            return await observe_snapshot(binding, connection, now=now)
        data, _ = await read(connection, "GET", "projects/" + binding.native_id, {})
        observed_at = now or utcnow()
        return {
            "coverage": "complete",
            "status": "healthy",
            "observed": {
                "observed_at": observed_at.isoformat(),
                "stale_after": (observed_at + timedelta(minutes=15)).isoformat(),
                "source_revision": "observation-sha256:"
                + hashlib.sha256(json.dumps(data, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                "native_id": binding.native_id,
                "namespace": binding.namespace,
                "managed_home_revision": connection.revision,
            },
        }
    except HTTPException:
        return {"coverage": "unavailable", "status": "unverified", "reason": "managed_gitlab_read_unavailable"}


async def repositories(connection, *, page=1, limit=100):
    from src.product_onboarding.source_discovery import safe_name

    query = {
        "page": [str(page)],
        "per_page": [str(limit)],
        "archived": ["false"],
        "min_access_level": ["20"],
        "with_shared": ["false"],
        "include_subgroups": ["false"],
    }
    data, headers = await read(connection, "GET", f"groups/{connection.group_id}/projects", query)
    rows = [
        {
            "kind": "repository",
            "namespace": str(connection.group_id),
            "native_id": str(row["id"]),
            "name": safe_name(row["name"]),
            "full_name": row["path_with_namespace"],
            "observed_at": utcnow().isoformat(),
            "source_revision": "observation-sha256:" + hashlib.sha256(json.dumps(row, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
        }
        for row in data
    ]
    next_page = headers.get("X-Next-Page", [""])[0]
    if next_page and (not next_page.isascii() or not next_page.isdecimal() or int(next_page) != page + 1):
        refuse()
    return rows, next_page if next_page and page < 5 else None, "partial" if next_page else "complete"
