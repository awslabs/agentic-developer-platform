"""Task-bound setup inspection and durable evidence visible to UI and CLI."""

import json
from copy import deepcopy
from typing import Literal, get_args

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from l5_services.models.setup_draft import SetupDraft
from pydantic import BaseModel, ConfigDict, Field, ValidationError, model_validator
from sqlalchemy import update
from starlette.concurrency import run_in_threadpool

from src.agentauth.routes import require_agent_transport
from src.agentauth.task_agent_runtime import get_task_agent_runtime
from src.agentauth.task_runtime_routes import TaskAttemptBody, authenticate_task_attempt, require_body_attempt, task_runtime
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.agentauth.task_tool_routes import authorize_tool
from src.l5_setup_task_scope import prepared_scope
from src.shared.database import get_db

router = APIRouter(prefix="/internal/v1/agent/task", dependencies=[Depends(require_agent_transport)])


InspectionKind = Literal["repository_tree", "repository_file", "repository_search", "deployment", "alarms", "reader", "security_configuration"]


class InspectionCandidate(BaseModel):
    """Bound the transport; validate the proposed read after current authority."""

    model_config = ConfigDict(extra="forbid", strict=True)
    kind: str = Field(min_length=1, max_length=64)
    path: str = Field(default="", max_length=512)
    query: str = Field(default="", max_length=100)
    offset: int = Field(default=0, ge=0, le=262144)
    target_id: str | None = Field(default=None, max_length=64)


class Inspection(InspectionCandidate):
    kind: InspectionKind

    @model_validator(mode="after")
    def selected_read(self):
        if self.kind == "security_configuration":
            if self.target_id or self.path or self.offset or self.query:
                raise ValueError("Security setup reads use the selected Product only")
        elif self.kind in {"deployment", "alarms", "reader"}:
            if not self.target_id or self.path or self.offset or self.query:
                raise ValueError("Select one evidenced workload")
        elif self.target_id is not None:
            raise ValueError("Repository reads use the selected repository")
        else:
            from src.l5_setup_repository_reader import safe_path

            safe_path(self.path, directory=self.kind in {"repository_tree", "repository_search"})
            if self.kind == "repository_search" and not self.query.strip():
                raise ValueError("Supply repository path search terms")
            if self.kind != "repository_search" and self.query:
                raise ValueError("Search terms require repository_search")
        return self


class ReadBody(BaseModel):
    model_config = ConfigDict(extra="forbid")
    schema_version: Literal["1.0"]
    attempt: TaskAttemptBody
    operation_id: str = Field(pattern=r"^[0-9a-f]{8}-[0-9a-f]{4}-4[0-9a-f]{3}-[89ab][0-9a-f]{3}-[0-9a-f]{12}$")
    operation: Literal["inspect"]
    payload: InspectionCandidate


async def execute_read(scope, query):
    security = scope.context.get("discovery", {}).get("version") == 3
    if query["kind"] == "security_configuration":
        if not security:
            raise HTTPException(403, detail={"code": "setup_inspection_not_prepared"})
        from src.l5_setup_security_evidence import inspect_security

        return await inspect_security(scope)
    if security and query["kind"] in {"deployment", "alarms", "reader"}:
        raise HTTPException(403, detail={"code": "setup_inspection_not_prepared"})
    if query["kind"] in {"deployment", "alarms", "reader"}:
        from src.l5_setup_deployment_reader import inspect_deployment

        return await inspect_deployment(scope, query)
    from src.l5_setup_repository_reader import inspect_repository

    repo_id = scope.context["selection"].get("repository_binding_id")
    repository = next((e["value"] for e in scope.context["evidence"] if e["id"] == "repository"), None)
    if not repo_id or not repository:
        raise HTTPException(409, detail={"code": "setup_repository_not_selected"})
    binding, connection = scope.resolved[repo_id]
    return await inspect_repository(binding, connection, query, revision=repository["head_revision"])


@router.post("/l5-setup-read")
async def inspect_setup(body: ReadBody, request: Request, db=Depends(get_db)):
    identity = await authenticate_task_attempt(request)
    require_body_attempt(identity, body.attempt)
    repo = task_runtime(get_task_agent_runtime()).repository
    policies = TaskServicePolicyStore(table_name=repo.authority_table_name, client=repo._client)

    async def current():
        if await authenticate_task_attempt(request) != identity:
            raise HTTPException(403, "Setup Task identity changed")
        authorized = await run_in_threadpool(authorize_tool, repo, policies, identity, "l5_setup.inspect")
        # Reconstruct only the original public request, never its attribution fields.
        task = authorized["task"]
        submit = deepcopy(task["input_payload"])
        scope = await prepared_scope(db, tenant=identity.tenant, principal=identity.canonical_principal, submit=submit)
        return scope

    scope = await current()
    try:
        query = Inspection.model_validate(body.payload.model_dump()).model_dump()
    except ValidationError:
        # A confirmed argument rejection is safe to correct in the same Task.
        # Do not execute a read, consume a successful inspection, or retain
        # model-supplied text as evidence. Native scope/admission errors above
        # remain errors and are never converted into correction receipts.
        return {
            "evidence": [
                {
                    "id": "setup_inspection_validation",
                    "kind": "setup_inspection_validation",
                    "value": {
                        "valid": False,
                        "code": "setup_inspection_values_invalid",
                        "reads_performed": False,
                        "changes_made": False,
                        "allowed_kinds": list(get_args(InspectionKind)),
                        "message": (
                            "Use a supported inspection kind. For deployment, alarms or reader, supply kind and the workload evidence target_id. "
                            "For repository reads, use a permitted relative path and no target_id. "
                            "investigation_target is an evidence kind, not an inspection operation."
                        ),
                    },
                }
            ]
        }
    if not query["query"]:
        query.pop("query")
    discovery = scope.context["discovery"]
    limit = 8 if discovery["version"] == 1 else discovery.get("max_reads", 32)
    if type(limit) is not int or not 8 <= limit <= 64:
        raise HTTPException(409, detail={"code": "setup_inspection_limit_invalid"})
    if discovery["version"] == 1 and query["kind"] in {"repository_search", "reader"}:
        raise HTTPException(403, detail={"code": "setup_inspection_not_prepared"})
    prior = next((read for read in scope.draft.task.get("inspections", []) if read["operation_id"] == body.operation_id), None)
    if prior:
        if prior["query"] != query:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        return {"evidence": prior["evidence"]}
    if len(scope.draft.task.get("inspections", [])) >= limit:
        raise HTTPException(409, detail={"code": "setup_inspection_limit"})
    try:
        observed = jsonable_encoder(await execute_read(scope, query))
    except HTTPException as error:
        code = error.detail.get("code") if isinstance(error.detail, dict) else None
        if code not in {"setup_repository_read_unavailable", "setup_workload_read_unavailable"}:
            raise
        observed = [{"id": query["kind"], "kind": "access_gap", "value": {"read_kind": query["kind"], "code": code, "complete": False}}]
    for item in observed:
        item["id"] = "read:" + body.operation_id + ":" + item["id"]
    if len(json.dumps(observed, ensure_ascii=False).encode()) > 10000:
        raise HTTPException(413, detail={"code": "setup_inspection_too_large"})
    db.expire_all()
    scope = await current()
    previous = deepcopy(scope.draft.task)
    # Serialize concurrent readers and preserve independent form edits.
    reads = previous.get("inspections", [])
    prior = next((read for read in reads if read["operation_id"] == body.operation_id), None)
    if prior:
        if prior["query"] != query:
            raise HTTPException(409, detail={"code": "idempotency_conflict"})
        return {"evidence": prior["evidence"]}
    if len(reads) >= limit:
        raise HTTPException(409, detail={"code": "setup_inspection_limit"})
    changed = await db.execute(
        update(SetupDraft)
        .where(
            SetupDraft.tenant_id == scope.draft.tenant_id,
            SetupDraft.draft_id == scope.draft.draft_id,
            SetupDraft.task == previous,
        )
        .values(task={**previous, "inspections": [*reads, {"operation_id": body.operation_id, "query": query, "evidence": observed}]})
    )
    if changed.rowcount != 1:
        await db.rollback()
        raise HTTPException(409, detail={"code": "setup_inspection_changed"})
    await db.commit()
    return {"evidence": observed}
