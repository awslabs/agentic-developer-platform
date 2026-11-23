"""Optional, producer-authenticated planning metadata before queue sealing."""

import asyncio
import json
import re

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.responses import JSONResponse

from src.agentauth.bootstrap import envelope_digest
from src.agentauth.work_routes import PROOF_HEADER, verify_producer
from src.internal.domain_workspace_context import resolve_authorized_workspace_context
from src.products.repository_work_scope import resolve_source_work_context
from src.shared.database import get_session_factory

MAX_CONTEXT_BYTES = 16384
router = APIRouter(prefix="/internal/v1/agent/work", tags=["work-admission"])


class Source(BaseModel):
    model_config = ConfigDict(extra="forbid")
    provider: str = Field(pattern="^github$")
    instance: str = Field(pattern=r"^https://github\.com$")
    repository_id: int = Field(gt=0, strict=True)
    repository: str = Field(min_length=3, max_length=512)
    issue: int = Field(gt=0, strict=True)


class ContextRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(min_length=1, max_length=255)
    human_id: str = Field(min_length=1, max_length=255)
    installation_id: int = Field(gt=0, strict=True)
    source: Source


def bounded_context(context):
    """Keep only names/IDs and explicit statuses in bounded queue metadata."""
    source = {key: context["source"][key] for key in ("provider", "instance", "repository_id", "repository", "issue")}
    fallback = {"schema_version": 1, "status": "unavailable", "source": source, "choices": []}

    def named(row):
        result = {"id": row["id"], "name": row["name"]}
        if not isinstance(result["id"], str) or re.fullmatch(r"[A-Za-z0-9_.:-]{1,255}", result["id"]) is None:
            raise ValueError("invalid context ID")
        if (
            not isinstance(result["name"], str)
            or not 0 < len(result["name"]) <= 200
            or any(ord(char) < 32 or ord(char) == 127 for char in result["name"])
        ):
            raise ValueError("invalid context name")
        return result

    try:
        result = {"schema_version": 1, "status": context["status"], "source": source, "choices": []}
        if len(context.get("choices", [])) > 8:
            return fallback
        result["choices"] = [{key: named(choice[key]) for key in ("product", "project")} for choice in context.get("choices", [])]
        if "choices_truncated" in context:
            result["choices_truncated"] = context["choices_truncated"] is True
        for key in ("product", "project"):
            if key in context:
                result[key] = named(context[key])
        workspace = context.get("superplane")
        if workspace is not None:
            result["superplane"] = {key: workspace[key] for key in ("status", "selected_workspace_id", "code") if key in workspace}
            if len(workspace.get("workspaces", [])) > 64:
                return fallback
            result["superplane"]["workspaces"] = [named(row) for row in workspace.get("workspaces", [])]
        if len(json.dumps(result).encode()) > MAX_CONTEXT_BYTES:
            return fallback
    except (KeyError, TypeError, ValueError):
        return fallback
    return result


async def planning_context(*, tenant_id, human_id, source, installation_id=None, admitted_project=None):
    # Own session: cancellation/SQL failure cannot poison GitLab's admission.
    async with get_session_factory()() as db:
        context = await resolve_source_work_context(
            db,
            tenant_id=tenant_id,
            human_id=human_id,
            source=source,
            installation_id=installation_id,
            admitted_project=admitted_project,
        )
        workspace = await resolve_authorized_workspace_context(db, tenant_id=tenant_id, human_id=human_id, work_context=context)
        return bounded_context({**context, "superplane": workspace})


@router.post("/repository-context")
async def read_context(body: ContextRequest, request: Request):
    # The signed digest covers the entire identity tuple. A shared worker role
    # or internal API key cannot impersonate the trusted webhook producer.
    if len(await request.body()) > 4096:
        raise HTTPException(413, "context request too large")
    await verify_producer(request.headers.get(PROOF_HEADER, ""), envelope_digest(body.model_dump(mode="json")))
    try:
        async with asyncio.timeout(6):
            result = await planning_context(**body.model_dump(mode="json"))
    except Exception:
        # Lookup is advisory; never return provider details or credentials.
        result = {"schema_version": 1, "status": "unavailable", "source": body.source.model_dump(), "choices": []}
    return JSONResponse(result, headers={"Cache-Control": "no-store"})
