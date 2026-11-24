"""AI-DLC issue publication through current Product-scoped GitLab bindings.

Sibling project credentials stay in the gateway. This surface publishes planning
issues only; it cannot accept a flow, dispatch work, merge, or deploy.
"""

import hashlib
import json
from typing import Literal

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, ConfigDict, Field
from starlette.concurrency import run_in_threadpool
from starlette.responses import JSONResponse

from src.agentauth.adapter import CREDENTIAL_HEADER
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.gitlab_execution import project_credential, resolve_product, validate_execution
from src.agentauth.grants import AUTHORITY_GITLAB_EVENT
from src.agentauth.root_bindings import root_bindings
from src.agentauth.routes import AgentRuntime, get_agent_runtime
from src.agentauth.workload import WORKLOAD_HEADER
from src.shared.database import get_session_factory

router = APIRouter()


class AuthoringRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    operation: Literal["context", "publish", "link", "note"]
    project_id: int | None = Field(default=None, gt=0)
    key: str | None = Field(default=None, min_length=1, max_length=512)
    title: str | None = Field(default=None, min_length=1, max_length=300)
    description: str | None = Field(default=None, max_length=8192)
    parent: int | None = Field(default=None, gt=0)
    issue: int | None = Field(default=None, gt=0)


def candidate_bindings(context, bindings):
    return [
        binding
        for binding in bindings
        if binding.source == "gitlab"
        and binding.tenant_id == context["tenant_id"]
        and binding.instance == context["instance"]
        and binding.product_id == context["product_id"]
        and binding.adp_project_id == context["adp_project_id"]
        and ("agent-codex-developer" in binding.personas or binding.project_id == context["project_id"])
    ]


def issue_marker(context, key):
    identity = [context["instance"], context["project_id"], context["issue"], key]
    return "<!-- adp-aidlc:" + hashlib.sha256(json.dumps(identity).encode()).hexdigest() + " -->"


def provider(context, operation, target, request):
    """Bounded API operations; no URL, token or HTTP method supplied by a worker."""
    if operation in {"context", "note"} and target["project_id"] != context["project_id"]:
        raise BootstrapRefusedError("Intent reads must use the launch project")
    credential = project_credential(target)
    with httpx.Client(timeout=30, follow_redirects=False, trust_env=False, headers={"PRIVATE-TOKEN": credential["token"]}) as client:
        root = f"{target['instance']}/api/v4/projects/{target['project_id']}"

        def api(method, suffix, **kwargs):
            response = client.request(method, root + suffix, **kwargs)
            if response.status_code not in {200, 201}:
                raise BootstrapRefusedError(f"GitLab planning operation failed (HTTP {response.status_code})")
            return response.json()

        def pages(suffix, **params):
            result = []
            for page in range(1, 21):
                batch = api("GET", suffix, params={**params, "per_page": 100, "page": page})
                if not isinstance(batch, list):
                    raise BootstrapRefusedError("Invalid GitLab planning response")
                result.extend(batch)
                if len(batch) < 100:
                    return result
            raise BootstrapRefusedError("GitLab planning read exceeds bound")

        if operation == "context":
            issue = api("GET", f"/issues/{context['issue']}")
            if issue.get("iid") != context["issue"] or issue.get("project_id") != context["project_id"]:
                raise BootstrapRefusedError("GitLab intent identity changed")
            note_id = context.get("trigger_note_id")
            trigger = api("GET", f"/issues/{context['issue']}/notes/{note_id}") if note_id else None
            if trigger and (str(trigger.get("author", {}).get("id")) != context["subject"] or trigger.get("system")):
                raise BootstrapRefusedError("GitLab trigger author changed")
            return {
                "issue": {key: issue.get(key) for key in ("iid", "title", "description", "state")},
                "trigger": {key: trigger.get(key) for key in ("id", "body", "created_at")} if trigger else None,
                "subject": context["subject"],
            }
        if operation == "note":
            if not request.key or not request.description:
                raise BootstrapRefusedError("Note key and description required")
            marker = issue_marker(context, "note:" + request.key)
            body = request.description + "\n\n" + marker
            if len(body.encode()) > 8192:
                raise BootstrapRefusedError("Planning note exceeds 8192 bytes")
            matches = [row for row in pages(f"/issues/{context['issue']}/notes") if row.get("body") == body]
            result = matches[0] if matches else api("POST", f"/issues/{context['issue']}/notes", json={"body": body})
            return {"url": f"{target['instance']}/{target['repo']}/-/issues/{context['issue']}#note_{result['id']}"}
        if operation == "publish":
            if not request.key or not request.title or request.description is None:
                raise BootstrapRefusedError("Planning issue key, title and description required")
            marker = issue_marker(context, request.key)
            description = request.description + "\n\n" + marker
            if len(description.encode()) > 8192:
                raise BootstrapRefusedError("Planning issue exceeds 8192 bytes")
            matches = [row for row in pages("/issues", search=marker, scope="all") if marker in (row.get("description") or "")]
            if len(matches) > 1:
                raise BootstrapRefusedError("Duplicate planning issue marker requires reconciliation")
            result = matches[0] if matches else api("POST", "/issues", json={"title": request.title, "description": description})
            if result.get("state") != "opened":
                raise BootstrapRefusedError("Planning issue is closed; reconcile it before proceeding")
            if result.get("title") != request.title or result.get("description") != description:
                raise BootstrapRefusedError("Existing planning issue differs from reviewed draft")
            if result.get("project_id") != target["project_id"] or type(result.get("iid")) is not int:
                raise BootstrapRefusedError("GitLab publication identity changed")
            return {
                "number": result["iid"],
                "url": f"{target['instance']}/{target['repo']}/-/issues/{result['iid']}",
                "project_id": target["project_id"],
                "repository": target["repo"],
            }
        raise BootstrapRefusedError("Unsupported planning operation")


def link_reference(context, target, request):
    """Cross-project backlinks without granting bots membership in sibling projects."""
    if not request.parent or not request.issue:
        raise BootstrapRefusedError("Both planning issue identities required")
    source_credential, target_credential = project_credential(context), project_credential(target)
    source_url = f"{context['instance']}/api/v4/projects/{context['project_id']}/issues/{request.parent}"
    target_url = f"{target['instance']}/api/v4/projects/{target['project_id']}/issues/{request.issue}"
    with httpx.Client(timeout=30, follow_redirects=False, trust_env=False) as client:
        source = client.get(source_url, headers={"PRIVATE-TOKEN": source_credential["token"]})
        child = client.get(target_url, headers={"PRIVATE-TOKEN": target_credential["token"]})
        if source.status_code != 200 or child.status_code != 200:
            raise BootstrapRefusedError("Planning link endpoints unavailable")
        parent, child = source.json(), child.json()
        marker = issue_marker(context, "epic")
        if marker not in (parent.get("description") or "") or parent.get("project_id") != context["project_id"]:
            raise BootstrapRefusedError("Planning epic is not owned by this intent")
        if child.get("project_id") != target["project_id"] or child.get("iid") != request.issue:
            raise BootstrapRefusedError("Planning child identity changed")
        url = f"{target['instance']}/{target['repo']}/-/issues/{request.issue}"
        if not request.key or issue_marker(context, request.key) not in (child.get("description") or ""):
            raise BootstrapRefusedError("Planning child is not owned by this intent")
        # A note leaves the reviewed epic body immutable, allowing exact retries.
        body = f"AI-DLC story: {url}\n\n" + issue_marker(context, "link:" + request.key)
        for page in range(1, 21):
            response = client.get(
                source_url + "/notes", headers={"PRIVATE-TOKEN": source_credential["token"]}, params={"per_page": 100, "page": page}
            )
            if response.status_code != 200 or not isinstance(response.json(), list):
                raise BootstrapRefusedError("Planning link read failed")
            notes = response.json()
            if any(note.get("body") == body for note in notes):
                break
            if len(notes) < 100:
                response = client.post(source_url + "/notes", headers={"PRIVATE-TOKEN": source_credential["token"]}, json={"body": body})
                if response.status_code != 201 or response.json().get("body") != body:
                    raise BootstrapRefusedError("Planning link publication unverified")
                break
        else:
            raise BootstrapRefusedError("Planning link read exceeds bound")
        return {"url": url, "relation": "issue_reference"}


@router.post("/gitlab/authoring")
async def authoring(body: AuthoringRequest, request: Request, runtime: AgentRuntime = Depends(get_agent_runtime)):
    from src.agentauth.run_services import _REFUSALS, live_context

    if len(await request.body()) > 16384:
        raise HTTPException(413, "Planning request exceeds limit")
    initial = await live_context(request, runtime)
    record, grant = initial[2:]
    if grant.authority.kind != AUTHORITY_GITLAB_EVENT:
        raise HTTPException(404, "not found")
    execution = await run_in_threadpool(runtime.store._read, f"TENANT#{record.tenant_id}", f"EXEC#{record.invocation_id}")
    try:
        if not execution or execution.get("persona") != {"S": "aidlc"} or execution.get("parent_principal"):
            raise BootstrapRefusedError("AI-DLC root required")
        async with get_session_factory()() as db:
            context = await validate_execution(db, execution, grant)
            bindings = candidate_bindings(context, root_bindings())
            if body.operation == "context":
                current = []
                for binding in bindings:
                    try:
                        await resolve_product(db, binding, context["subject"])
                        current.append(binding)
                    except BootstrapRefusedError:
                        continue
                bindings = current
            # Product row locks held by validation serialize publication retries.
            selected = next((binding for binding in bindings if binding.project_id == (body.project_id or context["project_id"])), None)
            if selected is None:
                raise BootstrapRefusedError("Planning target is outside the current Product")
            await resolve_product(db, selected, context["subject"])
            # validate_execution already holds the Product lock in this transaction.
            # live_context would open a second session and wait on our own lock.
            # Recheck run/workload authority without reopening Product validation.
            current = await run_in_threadpool(
                runtime.authenticate, request.headers.get(CREDENTIAL_HEADER, ""), request.headers.get(WORKLOAD_HEADER, "")
            )
            if current[1:] != initial[1:]:
                raise BootstrapRefusedError("Authoring authority changed")
            target = {**context, **selected.model_dump(mode="json")}
            result = (
                await run_in_threadpool(link_reference, context, target, body)
                if body.operation == "link"
                else await run_in_threadpool(provider, context, body.operation, target, body)
            )
            if body.operation == "context":
                result.update(
                    product_id=context["product_id"],
                    project_id=context["adp_project_id"],
                    instance=context["instance"],
                    repository=context["repo"],
                    repository_id=context["project_id"],
                    repositories=[
                        {"repository": item.repo, "project_id": item.project_id, "instance": item.instance}
                        for item in bindings
                        if "agent-codex-developer" in item.personas
                    ],
                )
            await db.commit()
        response = JSONResponse(result, headers={"Cache-Control": "no-store"})
        if len(response.body) > 512 * 1024:
            raise HTTPException(503, "Planning context exceeds limit")
        return response
    except (*_REFUSALS, httpx.HTTPError):
        raise HTTPException(409, "GitLab AI-DLC operation unavailable; verify current Product bindings and publication state") from None
