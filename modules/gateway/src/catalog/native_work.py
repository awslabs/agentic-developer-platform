"""Current provider reads for qualified catalog work references.

GitHub references retain the provider's global node ID and updatedAt revision.
Only repositories currently bound to this Product Project can supply evidence;
catalog ownership and tracker configuration do not grant repository access.
Unsupported providers remain unavailable, never implicitly verified.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass
from functools import partial

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select
from sqlalchemy.exc import SQLAlchemyError

from src.products.models import ProductSourceBinding
from src.products.source_routes import connection_access
from src.shared.database import get_session_factory
from src.shared.models.vault import ChannelTenantMap

MAX_REPOSITORIES = 8
MAX_RESPONSE = 65536
QUERY = """query CatalogNativeWork($id: ID!) {
  node(id: $id) {
    __typename
    ... on Issue { id updatedAt issueType { name } repository { databaseId owner {
      login ... on Organization { databaseId } ... on User { databaseId }
    } } }
    ... on Release { id updatedAt repository { databaseId owner {
      login ... on Organization { databaseId } ... on User { databaseId }
    } } }
  }
}"""


@dataclass(frozen=True)
class Source:
    binding_id: str
    generation: int
    revision: int
    repository_id: int
    owner_id: int
    owner_scope: str
    installation_id: int


async def sources(db, actor, reference) -> tuple[Source, ...] | None:
    from .initiative_routes import allowed_work_sources, scoped_project
    from .routes import member_for

    if actor.org_id != reference.tenant_id or actor.account_type != "human":
        return ()
    member = await member_for(db, actor)
    project = await scoped_project(db, actor, member, reference.project_id)
    if reference.source_connection_id not in allowed_work_sources(project, actor.org_id):
        return ()
    mapping = await db.get(ChannelTenantMap, reference.source_connection_id, populate_existing=True)
    if mapping is None:
        return None
    if mapping.org_id != actor.org_id or mapping.ownership_disputed:
        return ()
    if mapping.provider != "github":
        return None
    bindings = list(
        (
            await db.scalars(
                select(ProductSourceBinding)
                .where(
                    ProductSourceBinding.tenant_id == actor.org_id,
                    ProductSourceBinding.project_id == reference.project_id,
                    ProductSourceBinding.installation_id == reference.source_connection_id,
                    ProductSourceBinding.provider == "github",
                    ProductSourceBinding.kind == "repository",
                    ProductSourceBinding.unlinked_at.is_(None),
                    ProductSourceBinding.status.in_(("healthy", "degraded")),
                )
                .order_by(ProductSourceBinding.id)
                .limit(MAX_REPOSITORIES + 1)
                .execution_options(populate_existing=True)
            )
        ).all()
    )
    if len(bindings) > MAX_REPOSITORIES:
        raise ValueError("Catalog source inventory exceeds its bound")
    result = []
    for binding in bindings:
        connection = await connection_access(db, actor, binding)
        if connection is None:
            continue
        # Native repository/installation IDs and connection ownership come from
        # the protected binding, never the external reference's text.
        if not re.fullmatch(r"[1-9][0-9]{0,18}", binding.native_id) or not re.fullmatch(r"[1-9][0-9]{0,18}", str(connection.installation_id)):
            raise ValueError("Catalog source identity is malformed")
        if not re.fullmatch(r"[1-9][0-9]{0,18}", binding.namespace):
            raise ValueError("Catalog source owner is unavailable")
        result.append(
            Source(
                binding.id,
                binding.generation,
                binding.revision,
                int(binding.native_id),
                int(binding.namespace),
                str(binding.namespace)
                if connection.provider_scope_id == f"personal:{binding.namespace}:{connection.installed_by_user_id}"
                else connection.provider_scope_id,
                int(connection.installation_id),
            )
        )
    return tuple(result)


async def read_github(actor, reference, selected, *, client=None, require_revision=True):
    from src.admin.connections.service import _get_github_app_credentials
    from src.knowledge.github_app_service import mint_installation_token_with_expiry

    if not selected or len({source.installation_id for source in selected}) != 1:
        return None
    app_id, private_key = await asyncio.to_thread(_get_github_app_credentials)
    if not app_id or not private_key:
        return None
    own_client = client is None
    client = client or httpx.AsyncClient(base_url="https://api.github.com", timeout=10, trust_env=False, follow_redirects=False)
    try:
        token, _ = await mint_installation_token_with_expiry(
            app_id,
            private_key,
            selected[0].installation_id,
            repository_ids=sorted({source.repository_id for source in selected}),
            permissions={"issues": "read", "contents": "read", "metadata": "read"},
            http_client=client,
        )
        async with client.stream(
            "POST",
            "https://api.github.com/graphql",
            headers={"Authorization": "Bearer " + token, "Accept": "application/vnd.github+json"},
            json={"query": QUERY, "variables": {"id": reference.record_id}},
        ) as response:
            if response.status_code in (401, 403, 404):
                return False
            if response.status_code != 200:
                return None
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                if len(body) > MAX_RESPONSE:
                    return None
        payload = json.loads(body)
        if not isinstance(payload, dict) or payload.get("errors"):
            return None
        data = payload.get("data")
        if not isinstance(data, dict) or "node" not in data:
            return None
        node = data["node"]
        if node is None:
            return False
        if not isinstance(node, dict):
            return None
        repository = node.get("repository") or {}
        owner = repository.get("owner") or {}
        if type(repository.get("databaseId")) is not int or type(owner.get("databaseId")) is not int or not isinstance(owner.get("login"), str):
            return None
        if (
            node.get("id") != reference.record_id
            or (require_revision and node.get("updatedAt") != reference.record_revision)
            or not any(
                repository.get("databaseId") == source.repository_id
                and owner.get("databaseId") == source.owner_id
                and source.owner_scope in (str(source.owner_id), owner.get("login"))
                for source in selected
            )
        ):
            return False
        if reference.record_type == "release":
            return node.get("__typename") == "Release"
        if node.get("__typename") != "Issue":
            return False
        issue_type = node.get("issueType")
        if issue_type is not None and (not isinstance(issue_type, dict) or not isinstance(issue_type.get("name"), str)):
            return None
        epic = isinstance(issue_type, dict) and str(issue_type.get("name", "")).casefold() == "epic"
        return epic if reference.record_type == "epic" else not epic
    finally:
        if own_client:
            await client.aclose()


async def verify(actor, reference):
    return await _verify(actor, reference, read_github)


async def authorize(actor, reference):
    return await _verify(actor, reference, partial(read_github, require_revision=False))


async def _verify(actor, reference, provider_read):
    if (
        reference.record_type not in ("epic", "story", "release")
        or not re.fullmatch(r"[A-Za-z0-9_+=/-]{1,128}", reference.record_id)
        or not re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}Z", reference.record_revision)
    ):
        return None
    try:
        async with asyncio.timeout(15), get_session_factory()() as db:
            selected = await sources(db, actor, reference)
            if selected is None:
                return None
            if not selected:
                return False
            result = await provider_read(actor, reference, selected)
            if result is not True:
                return result
            # A provider reply cannot preserve access revoked during the read.
            db.expire_all()
            return await sources(db, actor, reference) == selected
    except HTTPException as error:
        return False if error.status_code in (401, 403, 404) else None
    except (
        TimeoutError,
        httpx.HTTPError,
        BotoCoreError,
        ClientError,
        OSError,
        ValueError,
        TypeError,
        KeyError,
        AttributeError,
        RuntimeError,
        SQLAlchemyError,
    ):
        return None
