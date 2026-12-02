"""Registered root PM delegation using the shared protected dispatch transaction."""

from __future__ import annotations

import json
import re
from datetime import UTC, datetime

import httpx
from starlette.concurrency import run_in_threadpool

from src.agentauth.bootstrap import BootstrapRefusedError, envelope_digest
from src.agentauth.coordinator import resolve_repository_fan_out
from src.agentauth.gitlab_execution import project_credential, validate_execution
from src.products.models import ProjectRun
from src.shared.database import get_session_factory


def eligible_child(context: dict, issue: int) -> None:
    """Re-read native parentage, membership, blockers and existing changes."""
    credential = project_credential(context)
    project = context["project_id"]
    root = f"{context['instance']}/api/v4/projects/{project}"
    with httpx.Client(timeout=15, follow_redirects=False, trust_env=False) as client:

        def read(path):
            response = client.get(root + path, headers={"PRIVATE-TOKEN": credential["token"]})
            if response.status_code != 200:
                raise BootstrapRefusedError("GitLab scheduling evidence unavailable")
            return response.json()

        def listing(path):
            values = read(path + "?per_page=100")
            if not isinstance(values, list) or len(values) >= 100:
                raise BootstrapRefusedError("GitLab scheduling inventory incomplete")
            return values

        member = read(f"/members/all/{context['subject']}")
        if str(member.get("id")) != context["subject"] or member.get("access_level", 0) < 30:
            raise BootstrapRefusedError("Current native developer membership required")
        parent = read(f"/issues/{context['issue']}")
        child = read(f"/issues/{issue}")
        links = listing(f"/issues/{context['issue']}/links")
        if (
            parent.get("iid") != context["issue"]
            or parent.get("project_id") != project
            or parent.get("state") != "opened"
            or child.get("iid") != issue
            or child.get("project_id") != project
            or child.get("state") != "opened"
            or f"ADP parent: {context['issue']}\n" not in (child.get("description") or "")
            or not any(link.get("project_id") == project and link.get("iid") == issue for link in links)
        ):
            raise BootstrapRefusedError("GitLab target is not an open linked child")
        dependencies = listing(f"/issues/{issue}/links")
        blockers = set()
        for marker in re.findall(r"<!--\s*adp-blocked-by:(.*?)-->", child.get("description") or "", re.DOTALL):
            marker = marker.strip()
            if not re.fullmatch(r"[1-9][0-9]*", marker) or len(marker) > 15:
                raise BootstrapRefusedError("Invalid GitLab dependency marker")
            blocker_id = int(marker)
            if not any(link.get("project_id") == project and link.get("iid") == blocker_id for link in dependencies):
                raise BootstrapRefusedError("GitLab dependency link unavailable")
            blockers.add(blocker_id)
        for link in dependencies:
            if link.get("link_type") == "is_blocked_by":
                if link.get("project_id") != project or type(link.get("iid")) is not int:
                    raise BootstrapRefusedError("GitLab dependency outside project")
                blockers.add(link["iid"])
        for blocker_id in blockers:
            blocker = read(f"/issues/{blocker_id}")
            if blocker.get("project_id") != project or blocker.get("iid") != blocker_id or blocker.get("state") != "closed":
                raise BootstrapRefusedError("GitLab child has an unresolved dependency")
        if any(change.get("state") == "opened" for change in listing(f"/issues/{issue}/related_merge_requests")):
            raise BootstrapRefusedError("GitLab child already has an open merge request")


async def dispatch_gitlab(runtime, body, credential_token, context):
    pod, _, record, grant = context
    pk = f"TENANT#{record.tenant_id}"
    execution = await run_in_threadpool(runtime.store._read, pk, f"EXEC#{record.invocation_id}")
    async with get_session_factory()() as session:
        bound = await validate_execution(session, execution, grant)
        if (
            execution.get("persona") != {"S": "agent-codex-pm"}
            or execution.get("parent_principal")
            or body.persona != "agent-codex-developer"
            or body.persona not in bound["personas"]
            or body.target.repo != bound["repo"]
            or body.target.issue == bound["issue"]
        ):
            raise BootstrapRefusedError("GitLab PM child assignment refused")
        # Flow-owned stories must retain their accepted graph/approval path.
        if not await resolve_repository_fan_out(
            session=session, execution=execution, grant=grant, target_repo=body.target.repo, target_issue=body.target.issue
        ):
            raise BootstrapRefusedError("GitLab child requires its delivery-flow assignment")
        request_key = envelope_digest({"principal": record.principal, "request_id": body.request_id})
        prior = await run_in_threadpool(runtime.store._read, pk, f"DISPATCH#{request_key}")
        if prior is None:
            await run_in_threadpool(eligible_child, bound, body.target.issue)
        child = {**bound, "issue": body.target.issue, "persona": body.persona, "delegated_parent_issue": bound["issue"]}
        command, active_grant, caller = await run_in_threadpool(
            runtime.dispatcher.prepare,
            body=body,
            credential_token=credential_token,
            workload_binding=pod.uid,
            gitlab=child,
        )
        if json.loads(command["gitlab_binding"]["S"]) != child:
            raise BootstrapRefusedError("GitLab dispatch binding changed")
        invocation = command["invocation_id"]["S"]
        attribution = dict(
            product_id=bound["product_id"],
            project_id=bound["adp_project_id"],
            owner_user_id=bound["human_id"],
            relationship_revision=bound["relationship_revision"],
        )
        existing = await session.get(ProjectRun, (record.tenant_id, invocation))
        if existing is None:
            session.add(ProjectRun(tenant_id=record.tenant_id, run_id=invocation, **attribution))
        elif any(getattr(existing, key) != value for key, value in attribution.items()):
            raise BootstrapRefusedError("GitLab child Product attribution conflict")
        await session.commit()
        # Revalidate membership and registration after reservation, before publish.
        await validate_execution(session, execution, active_grant)
        await run_in_threadpool(
            runtime.store.live_grant,
            invocation_id=record.invocation_id,
            tenant_id=record.tenant_id,
            attempt=record.current_attempt,
            now=datetime.now(UTC),
        )
        return await run_in_threadpool(runtime.dispatcher._publish, command, active_grant, caller)
