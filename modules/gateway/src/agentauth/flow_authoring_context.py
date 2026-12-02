"""Current Product facts for the authenticated AI-DLC launch repository.

This route returns planning data only. It cannot mint a user session, change
configuration, register a plan, accept a gate, or dispatch work.
"""

from fastapi import APIRouter, Depends, HTTPException, Request, Response
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.execution import ExecutionStateError
from src.agentauth.grants import AUTHORITY_GITHUB_EVENT, AUTHORITY_GITLAB_EVENT
from src.agentauth.routes import AgentRuntime, get_agent_runtime, require_agent_transport
from src.agentauth.run_credential import CredentialError
from src.agentauth.store import AuthorityStoreError
from src.agentauth.workload import WORKLOAD_HEADER, WorkloadRefusedError
from src.products.budget_routes import budget_view
from src.products.repository_work_scope import resolve_source_work_context
from src.products.routes import get_profile, require_profile_admission
from src.products.work_scope import ProjectScopeError
from src.shared.database import get_session_factory
from src.shared.identity.product_authority import stored_product_actor

router = APIRouter(
    prefix="/internal/v1/agent/self",
    tags=["agent-authority"],
    dependencies=[Depends(require_agent_transport), Depends(require_profile_admission)],
)


class Selection(BaseModel):
    model_config = ConfigDict(extra="forbid")
    product_id: str | None = Field(default=None, min_length=1, max_length=255)
    project_id: str | None = Field(default=None, min_length=1, max_length=255)

    @model_validator(mode="after")
    def paired(self):
        if (self.product_id is None) != (self.project_id is None):
            raise ValueError("select both Product and Project")
        return self


def launch_scope(execution, grant):
    """Scope comes exclusively from the protected root launch and live grant."""
    try:
        repo = execution["repo"]["S"]
        if (
            execution["persona"]["S"] != "aidlc"
            or execution.get("parent_principal")
            or grant.authority.kind not in {AUTHORITY_GITHUB_EVENT, AUTHORITY_GITLAB_EVENT}
            or grant.authority.org_id != grant.tenant_id
            or repo not in grant.repo_scope
        ):
            raise ValueError()
        if grant.authority.kind == AUTHORITY_GITLAB_EVENT:
            import json

            binding = json.loads(execution["gitlab_binding"]["S"])
            if binding["repo"] != repo or binding["human_id"] != grant.authority.human_id:
                raise ValueError()
            return {
                "tenant_id": grant.tenant_id,
                "human_id": grant.authority.human_id,
                "source": {
                    "provider": "gitlab",
                    "instance": binding["instance"],
                    "repository_id": binding["project_id"],
                    "repository": repo,
                    "issue": binding["issue"],
                },
                "admitted_project": {key: binding[key] for key in ("product_id", "relationship_revision")}
                | {"project_id": binding["adp_project_id"]},
            }
        return {
            "tenant_id": grant.tenant_id,
            "human_id": grant.authority.human_id,
            "installation_id": int(execution["installation_id"]["N"]),
            "source": {
                "provider": "github",
                "instance": "https://github.com",
                "repository_id": int(execution["provider_repository_id"]["N"]),
                "repository": repo,
                "issue": int(execution["issue_number"]["N"]),
            },
        }
    except (KeyError, TypeError, ValueError):
        raise BootstrapRefusedError("authoring context unavailable") from None


def selected_pair(context, selection):
    choices = context.get("choices", [])
    if context["status"] == "resolved":
        choices = [{key: context[key] for key in ("product", "project")}]
    if selection.product_id is not None:
        for choice in choices:
            if choice["product"]["id"] == selection.product_id and choice["project"]["id"] == selection.project_id:
                return choice
        raise BootstrapRefusedError("authoring context unavailable")
    if context["status"] == "resolved":
        return choices[0]
    return None


async def read_context(db, scope, selection):
    context = await resolve_source_work_context(db, **scope)
    selected = selected_pair(context, selection)
    if selected is None:
        return {"schema_version": 1, "repository_context": context}
    actor = await stored_product_actor(db, user_id=scope["human_id"], tenant_id=scope["tenant_id"])
    product_id, project_id = selected["product"]["id"], selected["project"]["id"]
    profile = await get_profile(product_id, project_id, Response(), db, actor, None)
    budget = await budget_view(db, actor, project_id)
    # Re-read bindings and visibility before disclosure; never serve a cached
    # producer snapshot as current Product access or invent a missing binding.
    current = await resolve_source_work_context(db, **scope)
    if selected_pair(current, selection) != selected or profile["product_id"] != product_id or profile["project_id"] != project_id:
        raise BootstrapRefusedError("authoring context changed")
    return {
        "schema_version": 1,
        "repository_context": {**current, "status": "resolved", **selected},
        "project_profile": profile,
        "product_profile": profile["shared_profile"],
        "project_budget": {key: value for key, value in budget.items() if key != "flows"},
    }


@router.post("/flow-authoring-context")
async def flow_authoring_context(body: Selection, request: Request, runtime: AgentRuntime = Depends(get_agent_runtime)):
    if len(await request.body()) > 2048:
        raise HTTPException(413, "authoring selection exceeds limit")
    try:
        proofs = (request.headers.get("X-Adp-Run-Credential", ""), request.headers.get(WORKLOAD_HEADER, ""))
        _, caller, record, grant = await run_in_threadpool(runtime.authenticate, *proofs)
        await runtime.validate_flow(record, grant)
        execution = await run_in_threadpool(runtime.store._read, f"TENANT#{caller.tenant_id}", f"EXEC#{caller.invocation_id}")
        scope = launch_scope(execution, grant)
        async with get_session_factory()() as db:
            result = await read_context(db, scope, body)
        # A stopped/revoked/replaced run cannot receive the result of a read
        # that began while its authority was still live.
        _, _, current_record, current_grant = await run_in_threadpool(runtime.authenticate, *proofs)
        await runtime.validate_flow(current_record, current_grant)
        current_execution = await run_in_threadpool(runtime.store._read, f"TENANT#{caller.tenant_id}", f"EXEC#{caller.invocation_id}")
        if current_grant != grant or launch_scope(current_execution, current_grant) != scope:
            raise BootstrapRefusedError("authoring context changed")
        response = JSONResponse(jsonable_encoder(result), headers={"Cache-Control": "no-store"})
        if len(response.body) > 512 * 1024:
            raise HTTPException(503, "authoring context exceeds limit")
        return response
    except (BootstrapRefusedError, CredentialError, ExecutionStateError, AuthorityStoreError, WorkloadRefusedError, ProjectScopeError, HTTPException):
        raise HTTPException(404, "authoring context unavailable") from None
