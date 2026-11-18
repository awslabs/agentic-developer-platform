"""Resolve a scanned managed GitLab repository through current Product rights."""

from fastapi import HTTPException
from starlette.concurrency import run_in_threadpool

from src.agentauth.root_bindings import RootBinding, root_bindings
from src.agentauth.task_gitlab_connection import connection_id, resolve_connection
from src.gitlab.automation_registry import read_rows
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
        # An enrolled, active registration whose health lease needs renewal is
        # unavailable, not an owner revocation. Never use it for authorization;
        # let the bounded controller retry the same read after reconciliation.
        try:
            pending_rows = await run_in_threadpool(read_rows, refresh=True) if not candidates else []
        except Exception:
            raise HTTPException(503, detail={"code": "remediation_gitlab_registration_refresh_required"}) from None
        for row in pending_rows:
            pending = RootBinding.model_validate_json(row["binding"])
            if (
                row.get("active")
                and pending.source == "gitlab"
                and pending.tenant_id == actor.org_id
                and pending.product_id == run.product_id
                and pending.adp_project_id == run.project_id
                and str(pending.project_id) == binding.native_id
                and pending.repo == value["path_with_namespace"]
                and pending.instance == connection.instance_url
            ):
                raise HTTPException(503, detail={"code": "remediation_gitlab_registration_refresh_required"})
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
