"""Read-only projections of authorized source connections and repository metadata."""

import asyncio
import re
from datetime import UTC, datetime

import httpx
from fastapi import HTTPException
from sqlalchemy import or_, select

from src.admin.connections.github_client import GitHubAppClient, github_account_id
from src.admin.installations.resolver import InstallationOwnershipError, assert_installation_owned_by
from src.auth.vault_service import _visible_credential_filter
from src.shared.models.base import utcnow
from src.shared.models.vault import ChannelTenantMap, UserCredential

_UNSAFE_TEXT = re.compile(
    r"(?i)(?:https?://|\bBearer\s+\S+|\b(?:gh[pousr]_|glpat-)[A-Za-z0-9_-]+"
    r"|(?:token|password|secret|api[_-]?key)\s*[:=]\s*\S+)"
)


def safe_native(value, limit=512):
    return (
        isinstance(value, str)
        and 0 < len(value) <= limit
        and value == value.strip()
        and all(character.isprintable() for character in value)
        and not _UNSAFE_TEXT.search(value)
    )


def safe_name(value):
    if not isinstance(value, str) or not value.strip():
        return None
    if _UNSAFE_TEXT.search(value):
        return "[redacted]"
    return "".join(character if character.isprintable() else " " for character in value).strip()[:200]


async def authorized_connections(db, actor):
    mappings = (
        await db.scalars(select(ChannelTenantMap).where(ChannelTenantMap.org_id == actor.org_id, ChannelTenantMap.provider == "github"))
    ).all()
    visible = _visible_credential_filter(actor)
    credentials = (await db.scalars(select(UserCredential).where(UserCredential.org_id == actor.org_id, or_(*visible)))).all() if visible else []
    connections = []
    for mapping in mappings:
        if (
            not mapping.installation_id
            or mapping.ownership_disputed
            or (mapping.provider_scope_id.startswith("personal:") and mapping.installed_by_user_id != actor.user_id)
        ):
            continue
        try:
            await assert_installation_owned_by(actor.org_id, int(mapping.installation_id), db=db)
        except (InstallationOwnershipError, ValueError):
            continue
        connections.append(
            (
                {
                    "connection_ref": {"kind": "github_installation", "id": mapping.id},
                    "provider": "github",
                    "label": safe_name(mapping.provider_scope_id) or "[unavailable]",
                    "health": "unverified",
                    "capabilities": ["repository"],
                },
                mapping,
            )
        )
    for credential in credentials:
        if (credential.provider or credential.service) not in ("gitlab", "github"):
            continue
        expiry = credential.expires_at
        if expiry is not None and expiry.replace(tzinfo=expiry.tzinfo or UTC) <= utcnow():
            continue
        connections.append(
            (
                {
                    "connection_ref": {"kind": "credential", "id": credential.id},
                    "provider": credential.provider or credential.service,
                    "label": safe_name(credential.label) or "[unavailable]",
                    "health": "unverified",
                    "capabilities": ["repository"],
                },
                credential,
            )
        )
    return sorted(connections, key=lambda pair: (pair[0]["connection_ref"]["kind"], pair[0]["connection_ref"]["id"]))


def repository_resource(repository, account_id, observed_at):
    owner = repository.get("owner") or {}
    if not isinstance(owner, dict):
        return None
    native_id = github_account_id(repository.get("id"))
    owner_id = github_account_id(owner.get("id"))
    revision = repository.get("updated_at")
    name = repository.get("name")
    if not native_id or owner_id != account_id or not safe_native(revision) or safe_name(name) is None:
        return None
    resource = {
        "kind": "repository",
        "namespace": owner_id,
        "native_id": native_id,
        "name": safe_name(name),
        "source_revision": revision,
        "observed_at": observed_at.isoformat().replace("+00:00", "Z"),
    }
    branch = repository.get("default_branch")
    if isinstance(branch, str) and branch:
        resource["default_branch"] = safe_name(branch)
    return resource


async def github_resources(mapping, *, page=1, limit=100, client=None):
    """Only fetch fixed GitHub API paths using the installation's own authority."""
    from src.admin.connections.service import _get_github_app_credentials

    installation_id = github_account_id(mapping.installation_id)
    if not installation_id:
        return [], None, "denied"
    close_client = client is None
    if client is None:
        app_id, private_key = _get_github_app_credentials()
        if not app_id or not private_key:
            return [], None, "unavailable"
        client = GitHubAppClient(app_id, private_key)
    try:
        async with asyncio.timeout(30):
            installation = await client.get_installation(int(installation_id))
            if not isinstance(installation, dict):
                return [], None, "unavailable"
            account = installation.get("account") or {}
            if not isinstance(account, dict):
                return [], None, "unavailable"
            account_id = github_account_id(account.get("id"))
            if (
                github_account_id(installation.get("id")) != installation_id
                or not account_id
                or mapping.provider_scope_id not in (account_id, account.get("login"))
            ):
                return [], None, "denied"
            data = await client.list_installation_repositories_page(int(installation_id), page, limit)
            if not isinstance(data, dict):
                return [], None, "unavailable"
            repositories = data.get("repositories")
            if not isinstance(repositories, list) or len(repositories) > limit:
                return [], None, "unavailable"
            observed_at = utcnow()
            resources = [repository_resource(repository, account_id, observed_at) for repository in repositories if isinstance(repository, dict)]
            valid = [resource for resource in resources if resource is not None]
            total = data.get("total_count")
            next_cursor = str(page + 1) if len(repositories) == limit and (not isinstance(total, int) or page * limit < total) else None
            if len(valid) != len(repositories):
                return valid, str(page), "unavailable"
            return valid, next_cursor, "partial" if next_cursor else "complete"
    except (TimeoutError, httpx.HTTPError, ValueError, TypeError) as exc:
        if isinstance(exc, httpx.HTTPStatusError) and exc.response.status_code in (401, 403, 404):
            return [], None, "denied"
        return [], None, "unavailable"
    finally:
        if close_client:
            await client.aclose()


async def gitlab_resources(db, actor, credential, *, page=1, limit=100):
    """Read only previously connected GitLab projects on an approved instance."""
    from src.gitlab import service as gitlab

    config = gitlab.state(await gitlab.organization(db, actor))
    try:
        approved = next(provider for provider in await gitlab.providers() if provider["id"] == config.get("provider_id"))
    except (StopIteration, HTTPException, ValueError):
        return [], None, "unavailable"
    associations = sorted(
        (
            row
            for row in config.get("projects", {}).values()
            if isinstance(row, dict) and row.get("active") and row.get("owner") == actor.user_id and row.get("instance") == approved["url"]
        ),
        key=lambda row: str(row.get("project_id")),
    )
    selected = associations[(page - 1) * limit : page * limit]
    resources = []
    coverage = "complete"
    try:
        async with asyncio.timeout(30):
            for row in selected:
                observed = await gitlab.probe(db, actor, approved, credential.id, row["repo"], row["project_id"])
                if str(observed["project_id"]) != str(row["project_id"]) or observed["repo"] != row["repo"]:
                    return resources, str(page), "denied"
                if not safe_native(row["repo"]) or not safe_native(str(row["project_id"])) or not safe_native(str(row["revision"])):
                    return [], str(page), "unavailable"
                resources.append(
                    {
                        "kind": "repository",
                        "namespace": row["repo"],
                        "native_id": str(row["project_id"]),
                        "name": safe_name(row["repo"].rsplit("/", 1)[-1]),
                        "source_revision": str(row["revision"]),
                        "observed_at": utcnow().isoformat().replace("+00:00", "Z"),
                    }
                )
    except (TimeoutError, HTTPException, ValueError, KeyError, TypeError) as exc:
        if isinstance(exc, HTTPException) and exc.status_code in (401, 403, 404):
            coverage = "denied"
        else:
            coverage = "unavailable"
    continuation = str(page + 1) if page * limit < len(associations) else None
    if coverage != "complete" and selected:
        continuation = str(page)
    elif continuation:
        coverage = "partial"
    return resources, continuation, coverage


async def associated_records(db, actor, project, connection_id):
    """Project-confirmed refs are reused only with a currently authorized verified binding."""
    from src.products.models import ProductSourceBinding
    from src.products.source_routes import binding_view, connection_access

    basic = (project.configuration or {}).get("basic") or {}
    known = [
        (kind, reference)
        for field, kind in (("trackers", "tracker"), ("documents", "document"))
        for reference in (basic.get(field) or [])
        if isinstance(reference, dict)
        and reference.get("tenant_id") == actor.org_id
        and reference.get("project_id") == project.id
        and reference.get("source_connection_id") == connection_id
    ]
    if not known:
        return []
    bindings = (
        await db.scalars(
            select(ProductSourceBinding).where(
                ProductSourceBinding.tenant_id == actor.org_id,
                ProductSourceBinding.project_id == project.id,
                ProductSourceBinding.unlinked_at.is_(None),
                ProductSourceBinding.status == "healthy",
            )
        )
    ).all()
    authorized = {
        (binding.kind, binding.native_id): binding
        for binding in bindings
        if (binding.installation_id or binding.credential_id) == connection_id
        and binding_view(binding, True)["status"] == "healthy"
        and (binding.observed or {}).get("namespace") == binding.namespace
        and await connection_access(db, actor, binding) is not None
    }
    records = []
    for kind, reference in known:
        binding = authorized.get((kind, reference.get("record_id")))
        if binding is None or not isinstance(reference.get("record_revision"), str):
            continue
        observed_at = datetime.fromisoformat(binding.observed["observed_at"].replace("Z", "+00:00"))
        records.append(
            {
                "kind": kind,
                "namespace": binding.namespace,
                "native_id": binding.native_id,
                "name": binding.native_id[:200],
                "source_revision": reference["record_revision"],
                "observed_at": observed_at.astimezone(UTC).isoformat().replace("+00:00", "Z"),
                "record_ref": reference,
            }
        )
    return records
