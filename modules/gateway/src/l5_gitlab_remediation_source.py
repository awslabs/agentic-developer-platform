"""Resolve a scanned managed GitLab repository through current Product rights."""

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.root_bindings import root_bindings
from src.agentauth.task_gitlab_connection import connection_id, resolve_connection
from src.gitlab.managed_source import ManagedGitlabConnection, read
from src.products.source_routes import connection_access


async def repository(db, actor, run, binding, *, lock=True):
    denied = HTTPException(404, detail={"code": "not_found"})
    connection = await connection_access(db, actor, binding, lock=lock, refresh=True)
    if not isinstance(connection, ManagedGitlabConnection) or connection.id != run.product_id:
        raise denied
    value, _ = await read(connection, "GET", "projects/" + binding.native_id, {})
    candidates = [
        row
        for row in await run_in_threadpool(root_bindings)
        if row.source == "gitlab"
        and row.tenant_id == actor.org_id
        and row.product_id == run.product_id
        and row.adp_project_id == run.project_id
        and str(row.project_id) == binding.native_id
        and row.repo == value["path_with_namespace"]
        and row.instance == connection.instance_url
    ]
    if len(candidates) != 1:
        raise HTTPException(409, detail={"code": "remediation_gitlab_automation_unavailable"})
    registration = candidates[0]
    expected = {
        "provider": "gitlab",
        "repository_id": binding.native_id,
        "repository": registration.repo,
        "connection_id": connection_id(registration),
        "provider_instance": registration.instance,
    }
    await resolve_connection(db, actor.org_id, expected)
    return expected
