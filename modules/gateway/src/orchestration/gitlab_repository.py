"""Resolve flow repositories through deployment-owned Product registrations."""

from __future__ import annotations

import re

import httpx
from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.gitlab_execution import project_credential, resolve_project
from src.agentauth.root_bindings import root_bindings

from .repository_binding import RepositoryBindingError, VerifiedRepository

_NAME = re.compile(r"[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+\Z")


async def resolve_registration(session, *, tenant_id, connection, product_id, project_id):
    if not product_id or not project_id:
        raise RepositoryBindingError("gitlab_product_binding_required")
    candidates = [
        binding
        for binding in root_bindings()
        if binding.source == "gitlab"
        and binding.tenant_id == tenant_id
        and binding.instance == connection.instance
        and binding.project_id == connection.project_id
        and binding.product_id == product_id
        and binding.adp_project_id == project_id
    ]
    if len(candidates) != 1:
        raise RepositoryBindingError("connection_not_owned" if not candidates else "repository_connection_ambiguous")
    binding = candidates[0]
    try:
        await resolve_project(session, binding)
    except BootstrapRefusedError as exc:
        raise RepositoryBindingError("gitlab_product_binding_unavailable") from exc
    return binding


async def resolve_gitlab_repository(
    session, *, tenant_id, connection, name, issue, operation, repository_id, permitted_names, product_id, project_id
):
    if not isinstance(name, str) or not _NAME.fullmatch(name) or any(part in {".", ".."} for part in name.split("/")):
        raise RepositoryBindingError("repository_invalid")
    if (issue is None and operation != "evaluate") or (issue is not None and (type(issue) is not int or issue <= 0)):
        raise RepositoryBindingError("repository_invalid")
    if repository_id is not None and (type(repository_id) is not int or repository_id != connection.project_id):
        raise RepositoryBindingError("repository_identity_mismatch")
    binding = await resolve_registration(session, tenant_id=tenant_id, connection=connection, product_id=product_id, project_id=project_id)
    if name != binding.repo:
        raise RepositoryBindingError("repository_identity_mismatch")
    if permitted_names is not None and name not in permitted_names:
        raise RepositoryBindingError("repository_not_permitted")
    try:
        context = {**binding.model_dump(mode="json"), "issue": issue or 0}
        credential = await run_in_threadpool(project_credential, context)
        metadata = None
        if issue is not None:
            async with httpx.AsyncClient(timeout=15, follow_redirects=False, trust_env=False) as client:
                response = await client.get(
                    f"{binding.instance}/api/v4/projects/{binding.project_id}/issues/{issue}",
                    headers={"PRIVATE-TOKEN": credential["token"]},
                )
                if response.status_code == 404:
                    raise RepositoryBindingError("repository_identity_mismatch")
                response.raise_for_status()
                metadata = response.json()
            # Recent GitLab versions return work-item UI links from the issue API.
            if (
                metadata.get("project_id") != binding.project_id
                or metadata.get("iid") != issue
                or type(metadata.get("id")) is not int
                or metadata["id"] <= 0
                or metadata.get("web_url") not in tuple(f"{binding.instance}/{binding.repo}/-/{kind}/{issue}" for kind in ("issues", "work_items"))
            ):
                raise RepositoryBindingError("repository_identity_mismatch")
    except RepositoryBindingError:
        raise
    except Exception:
        # Credential/provider responses never reach flow UI or logs.
        raise RepositoryBindingError("repository_verification_unavailable") from None
    return VerifiedRepository(
        "gitlab",
        binding.project_id,
        binding.repo,
        None,
        name,
        issue,
        operation,
        metadata["id"] if metadata else None,
        str(metadata["id"]) if metadata else None,
        binding.instance,
    )
