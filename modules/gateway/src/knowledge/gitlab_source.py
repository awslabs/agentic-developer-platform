"""Product Knowledge reads through existing GitLab connections.

Only an authenticated registration can persist authorized_by. Every subsequent
read rechecks that human's current Product membership and connection authority.
OAuth/PAT credentials remain inside Gateway and never enter ingestion messages.
"""

import asyncio
import base64
import hashlib
import re
from contextlib import asynccontextmanager
from dataclasses import dataclass
from functools import wraps
from urllib.parse import quote

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from fastapi import HTTPException
from sqlalchemy import select

from src.knowledge.product_access import require_product_access
from src.products.models import ProductProjectBinding, ProductSourceBinding, Project
from src.shared.models.base import utcnow

MAX_ARCHIVE = 64 * 1024 * 1024
SHA = re.compile(r"[a-f0-9]{40}(?:[a-f0-9]{24})?")


def unavailable():
    return HTTPException(
        409,
        detail={"code": "knowledge_source_unavailable", "message": "GitLab source access changed or is unavailable. Check the Product connection."},
    )


@dataclass
class GitlabSource:
    binding: object
    connection: object
    relationship: object
    project: object
    actor: object
    instance: str
    connection_revision: str


async def resolve(db, tenant_id, product_id, binding_id, *, actor=None, actor_id=None, lock=False):
    from src.gitlab import service

    # This actor is reconstructed only from a server-owned Knowledge grant;
    # it carries no administrator override or provider token.
    from src.knowledge.profile_source_sync import delegated_actor
    from src.products.source_routes import connection_access

    actor = actor or delegated_actor(tenant_id, actor_id)
    access = await require_product_access(db, actor, product_id, write=True, lock=lock)
    query = (
        select(ProductSourceBinding, ProductProjectBinding, Project)
        .join(
            ProductProjectBinding,
            (ProductProjectBinding.tenant_id == ProductSourceBinding.tenant_id)
            & (ProductProjectBinding.project_id == ProductSourceBinding.project_id),
        )
        .join(Project, (Project.tenant_id == ProductSourceBinding.tenant_id) & (Project.id == ProductSourceBinding.project_id))
        .where(
            ProductSourceBinding.tenant_id == tenant_id,
            ProductSourceBinding.id == binding_id,
            ProductSourceBinding.provider == "gitlab",
            ProductSourceBinding.kind == "repository",
            ProductSourceBinding.unlinked_at.is_(None),
            ProductSourceBinding.status != "revoked",
            ProductProjectBinding.product_id == product_id,
            ProductProjectBinding.valid_to.is_(None),
            Project.archived_at.is_(None),
        )
        .execution_options(populate_existing=True)
    )
    if lock:
        query = query.with_for_update(read=True)
    row = (await db.execute(query)).first()
    if row is None or access.product.archived_at is not None:
        raise unavailable()
    binding, relationship, project = row
    connection = await connection_access(db, actor, binding, lock=lock)
    if connection is None or not re.fullmatch(r"[1-9][0-9]{0,19}", binding.native_id):
        raise unavailable()
    if binding.managed_gitlab_product_id:
        instance, revision = connection.instance_url, connection.revision
    else:
        approved, config = await service.provider(db, actor)
        association = config.get("projects", {}).get(approved["id"] + ":" + binding.native_id)
        if (
            not association
            or not association.get("active")
            or association.get("owner") != connection.user_id
            or association.get("repo") != binding.namespace
            or association.get("instance") != approved["url"]
        ):
            raise unavailable()
        service.approved_project(actor, approved["url"], int(binding.native_id), binding.namespace)
        instance, revision = approved["url"], association["revision"]
    return GitlabSource(binding, connection, relationship, project, actor, instance, revision)


def identity(source):
    return {
        "service_id": "knowledge-ingestion",
        "provider": "gitlab",
        "binding_id": source.binding.id,
        "binding_generation": source.binding.generation,
        "project_id": source.project.id,
        "relationship_id": source.relationship.id,
        "connection_id": source.connection.id,
        "connection_revision": source.connection_revision,
        "instance_url": source.instance,
        "repository_id": source.binding.native_id,
        "namespace": source.binding.namespace,
    }


@asynccontextmanager
async def client_for(source):
    from src.gitlab.managed_source import native_oauth
    from src.shared.services.secrets_manager import SecretsManagerHelper

    if source.binding.managed_gitlab_product_id:
        async with native_oauth(source.connection) as (client, headers):
            yield client, headers
    else:
        token = await asyncio.to_thread(SecretsManagerHelper().get_secret, source.connection.secret_arn)
        if not isinstance(token, str) or not token or len(token) > 65536:
            raise unavailable()
        async with httpx.AsyncClient(timeout=60, follow_redirects=False, trust_env=False) as client:
            yield client, {"PRIVATE-TOKEN": token}


async def read_json(client, url, headers):
    from src.gitlab.managed_source import response_json

    value, _ = await response_json(client, "GET", url, headers=headers)
    return value


def provider_errors(function):
    @wraps(function)
    async def wrapped(*args, **kwargs):
        try:
            return await function(*args, **kwargs)
        except (httpx.HTTPError, BotoCoreError, ClientError):
            raise HTTPException(503, "GitLab is unavailable. Retry this source.") from None

    return wrapped


@provider_errors
async def describe(source):
    from src.gitlab.managed_source import validate_repository

    async with client_for(source) as (client, headers):
        base = source.instance + "/api/v4/projects/" + source.binding.native_id
        repo = await read_json(client, base, headers)
        if str(repo.get("id")) != source.binding.native_id:
            raise unavailable()
        if source.binding.managed_gitlab_product_id:
            validate_repository(source.connection, repo)
        elif repo.get("path_with_namespace") != source.binding.namespace:
            raise unavailable()
        name = repo.get("path_with_namespace", "")
        if not re.fullmatch(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+", name) or any(part in {".", ".."} for part in name.split("/")):
            raise unavailable()
        pinned = (source.binding.desired or {}).get("source_revision")
        ref = pinned or repo.get("default_branch")
        if not ref or (pinned and not SHA.fullmatch(pinned)):
            raise HTTPException(409, "GitLab source does not identify a commit or a default branch")
        commit = await read_json(client, base + "/repository/commits/" + quote(ref, safe=""), headers)
        revision = commit.get("id", "")
        if not SHA.fullmatch(revision) or (pinned and pinned != revision):
            raise unavailable()
        return {
            "provider": "gitlab",
            "name": name,
            "source_ref": source.instance + "/" + name,
            "connection_name": source.instance,
            "source_revision": revision,
            "tracks_default_branch": not bool(pinned),
        }


async def grant(db, tenant_id, product_id, binding_id, actor_id):
    source = await resolve(db, tenant_id, product_id, binding_id, actor_id=actor_id, lock=True)
    return {**identity(source), **await describe(source), "authorized_by": actor_id, "authorized_at": utcnow().isoformat()}


async def current(db, tenant_id, product_id, grant, *, lock=True):
    source = await resolve(db, tenant_id, product_id, grant.get("binding_id"), actor_id=grant.get("authorized_by"), lock=lock)
    if any(grant.get(key) != value for key, value in identity(source).items()):
        raise unavailable()
    return source


@provider_errors
async def archive(db, authority, revision):
    if not isinstance(revision, str) or not SHA.fullmatch(revision):
        raise unavailable()
    source = await current(db, authority.tenant_id, authority.product_id, authority.product_source)
    # Reattest the repository identity before reading the exact admitted commit.
    details = await describe(source)
    if details["source_ref"] != authority.source_ref:
        raise unavailable()
    url = source.instance + "/api/v4/projects/" + source.binding.native_id + "/repository/archive.zip"
    async with client_for(source) as (client, headers):
        async with client.stream("GET", url, headers=headers, params={"sha": revision}) as response:
            if response.status_code != 200:
                raise unavailable()
            data = bytearray()
            async for part in response.aiter_bytes():
                data.extend(part)
                if len(data) > MAX_ARCHIVE:
                    raise HTTPException(413, "Repository archive exceeds the ingestion limit")
    return {"archive": base64.b64encode(data).decode(), "sha256": hashlib.sha256(data).hexdigest(), "source_revision": revision}
