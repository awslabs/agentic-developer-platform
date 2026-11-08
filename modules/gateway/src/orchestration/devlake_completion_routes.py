"""Plan-approver readback of native closure and its original campaign inventory."""

import asyncio
import hashlib
import json
import re
import zipfile
from datetime import UTC, datetime
from types import SimpleNamespace
from typing import Annotated

import httpx
from fastapi import APIRouter, Depends, HTTPException, Path
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from src.admin.access_control import AccessControl
from src.admin.config import Permission
from src.auth.dependencies import get_current_user
from src.shared.database import get_db
from src.shared.schemas.auth import TokenContext

from .compile import plan_hash as accepted_plan_hash
from .devlake_completion import read_machine_verdict
from .dispatch_pass import resolve_installation_id
from .evaluation_issue_provider import EvaluationIssueProvider
from .evaluation_plan import accepted_evaluation
from .execution_state import ActionStatus
from .models import OrchestrationAcceptedPlan, OrchestrationAction, OrchestrationCompletionIntent, OrchestrationExecution, OrchestrationNode
from .proposal import LoopProposal
from .repository_evaluation_provider import RepositoryEvidenceProvider, parse_document, verified_archive
from .review_cycle import CycleBlockedError

router = APIRouter()

ORIGINAL_44 = frozenset(
    f"S{story:02}-AC-{criterion:02}"
    for story, count in ((1, 3), (2, 5), (3, 3), (4, 3), (5, 3), (6, 3), (7, 4), (8, 3), (9, 3), (10, 4), (11, 4), (12, 3), (13, 3))
    for criterion in range(1, count + 1)
)
EPIC_STORIES = {
    "EC-01": (1,),
    "EC-02": (2, 3, 9),
    "EC-03": (4,),
    "EC-04": (5,),
    "EC-05": (6,),
    "EC-06": (7,),
    "EC-07": (8,),
    "EC-08": (10,),
    "EC-09": (11,),
    "EC-10": (2, 7, 12, 13),
}


SUPPLEMENT_5 = {
    "S14-AC-01": {"EC-08"},
    "S14-AC-02": {"EC-08"},
    "S14-AC-03": {"EC-09"},
    "S14-AC-04": {"EC-11"},
    "S14-AC-05": {"EC-08", "EC-09", "EC-11"},
}


def mapped_epic_outcomes(criteria):
    groups = {
        epic: [criterion_id for criterion_id in ORIGINAL_44 if int(criterion_id[1:3]) in stories]
        + [criterion_id for criterion_id, mapped in SUPPLEMENT_5.items() if epic in mapped]
        for epic, stories in {**EPIC_STORIES, "EC-11": ()}.items()
    }
    return {epic: "pass" if all(criteria[key]["outcome"] == "pass" for key in members) else "not-run" for epic, members in groups.items()}


class SelectedClosure(BaseModel):
    model_config = ConfigDict(extra="forbid")
    workflow_path: str = Field(pattern=r"^\.github/workflows/insights-poc-finalize\.yml$")
    source_revision: str = Field(pattern=r"^[a-f0-9]{40}$")
    definition_revision: str = Field(pattern=r"^[a-f0-9]{40}$")
    run_id: int = Field(gt=0)
    run_attempt: int = Field(gt=0)


class ClosurePreview(BaseModel):
    model_config = ConfigDict(extra="forbid")
    node_id: str = Field(min_length=1, max_length=36)
    decision_id: str = Field(min_length=1, max_length=36)
    plan_hash: str = Field(pattern=r"^[a-f0-9]{64}$")
    selected: SelectedClosure


class ClosureWrite(ClosurePreview):
    issue_number: int = Field(gt=0, le=2_147_483_647)


async def verified_original_inventory(provider, binding, selected, artifact):
    """Re-read the exact native artifact; a 25-predicate verdict cannot stand for the original 44."""
    artifact_id = artifact.artifact_id
    name = f"devlake-closure-{selected['run_id']}-{selected['run_attempt']}"
    metadata = (await provider.request(binding, "GET", f"/repos/{binding.repo}/actions/artifacts/{artifact_id}")).json()
    run = metadata.get("workflow_run") if isinstance(metadata, dict) else None
    if (
        not isinstance(run, dict)
        or metadata.get("id") != artifact_id
        or metadata.get("name") != name
        or metadata.get("expired") is not False
        or run.get("id") != selected["run_id"]
        or not isinstance(run.get("head_sha"), str)
        or not re.fullmatch(r"[a-f0-9]{40}", run["head_sha"])
        or metadata.get("digest") != "sha256:" + artifact.digest
        or artifact.path != "summary.json"
    ):
        raise ValueError("protected closure artifact identity differs from native evaluation")
    response = await provider.request(
        binding,
        "GET",
        f"/repos/{binding.repo}/actions/artifacts/{artifact_id}/zip",
        max_bytes=16 * 1024 * 1024,
        follow_redirects=True,
    )
    _, files = verified_archive(metadata, response.content)
    if set(files) != {"summary.json"} or hashlib.sha256(files["summary.json"]).hexdigest() != artifact.sha256:
        raise ValueError("original closure summary differs from native evaluated artifact")
    summary = parse_document(files["summary.json"])
    criteria = summary.get("criteria") if isinstance(summary, dict) else None
    if (
        not isinstance(criteria, dict)
        or set(criteria) != ORIGINAL_44 | set(SUPPLEMENT_5) | set(EPIC_STORIES) | {"EC-11"}
        or any(not isinstance(criteria[key], dict) or criteria[key].get("outcome") != "pass" for key in ORIGINAL_44 | set(SUPPLEMENT_5))
        or any(criteria[epic] != {"outcome": outcome} for epic, outcome in mapped_epic_outcomes(criteria).items())
        or summary.get("scope") != "live-evidence-evaluation"
        or summary.get("phase") != "closure"
        or summary.get("status") != "pass"
        or summary.get("independent_verification") != "confirmed"
        or summary.get("required_passed") != len(ORIGINAL_44) + len(SUPPLEMENT_5)
        or any(summary.get(key) != 0 for key in ("required_failed", "required_skipped", "required_not_run"))
        or summary.get("dispatch_revision") != run["head_sha"]
        or summary.get("gateway_revision") != selected["source_revision"]
        or any(
            summary.get(key) != selected[value]
            for key, value in (("source_revision", "source_revision"), ("definition_revision", "definition_revision"))
        )
        or summary.get("run_id") != str(selected["run_id"])
        or summary.get("run_attempt") != str(selected["run_attempt"])
    ):
        raise ValueError("closure outcomes including S14 lack qualified artifact provenance")
    return hashlib.sha256(files["summary.json"]).hexdigest(), run["head_sha"]


async def accepted_completion_targets(session, node, plan_hash, *, require_service=False):
    accepted = await accepted_evaluation(session, node)
    if accepted is None:
        raise ValueError("accepted completion plan is unavailable")
    plan, specification, address = accepted
    suffix = "/w03-closure/closure-evidence"
    if (
        plan.plan_hash != plan_hash
        or plan.superseded_at is not None
        or not address.endswith(suffix)
        or not plan.accepted_by_decision_id
        or accepted_plan_hash(LoopProposal.model_validate(plan.plan_document)) != plan.plan_hash
    ):
        raise ValueError("accepted completion plan has changed")
    if require_service:
        completion = LoopProposal.model_validate(plan.plan_document).post_verdict_completion
        if completion is None or completion.closure_address != address:
            raise ValueError("post-verdict service operation is not accepted")
        authorized = {
            (target.address, target.repository, target.provider_repository_id, target.issue_number, target.requirement_revision)
            for target in completion.targets
        }
    prefix = address[: -len(suffix)]
    expected = {
        prefix + "/w02-pilot/release-and-qualify": "story",
        prefix + "/w02-pilot/pilot-evidence": "eval",
    }
    nodes = (plan.plan_document or {}).get("nodes")
    if not isinstance(nodes, list) or len(nodes) > 200:
        raise ValueError("accepted completion issue inventory is unavailable")
    rows = [row for row in nodes if isinstance(row, dict) and row.get("address") in expected]
    if len(rows) != len(expected) or {row["address"] for row in rows} != set(expected):
        raise ValueError("accepted completion issue inventory has changed")
    targets = []
    for row in sorted(rows, key=lambda item: item["address"]):
        issue_ref = row.get("issue_ref")
        repository = row.get("repository_identity")
        if (
            row.get("kind") != expected[row["address"]]
            or not isinstance(repository, str)
            or repository != specification.runner.repository
            or row.get("provider_repository_id") != specification.runner.repository_id
            or not isinstance(issue_ref, str)
            or not re.fullmatch(r"[1-9][0-9]*", issue_ref)
        ):
            raise ValueError("accepted completion issue binding has changed")
        if (
            require_service
            and (row["address"], repository, specification.runner.repository_id, int(issue_ref), row.get("requirement_revision")) not in authorized
        ):
            raise ValueError("post-verdict service issue binding has changed")
        targets.append(
            {
                "repository": repository,
                "provider_repository_id": specification.runner.repository_id,
                "issue_number": int(issue_ref),
                "accepted_plan_revision": hashlib.sha256(
                    json.dumps(
                        {"plan_hash": plan.plan_hash, "address": row["address"], "requirement": row}, sort_keys=True, separators=(",", ":")
                    ).encode()
                ).hexdigest(),
                **({"requirement_revision": row["requirement_revision"]} if row.get("requirement_revision") else {}),
            }
        )
    if len({(target["repository"], target["issue_number"]) for target in targets}) != len(targets):
        raise ValueError("accepted completion issue bindings are duplicated")
    return targets


async def verified_completion_issues(provider, binding, targets):
    repository = (await provider.request(binding, "GET", f"/repos/{binding.repo}")).json()
    if (
        not isinstance(repository, dict)
        or type(repository.get("id")) is not int
        or repository["id"] != binding.provider_repository_id
        or repository.get("full_name") != binding.repo
    ):
        raise ValueError("accepted completion repository identity changed")

    async def snapshot():
        observed = []
        for target in targets:
            number = target["issue_number"]
            issue = (await provider.request(binding, "GET", f"/repos/{binding.repo}/issues/{number}")).json()
            if (
                not isinstance(issue, dict)
                or type(issue.get("id")) is not int
                or issue["id"] < 1
                or type(issue.get("number")) is not int
                or issue["number"] != number
                or target["repository"] != binding.repo
                or issue.get("repository_url") != f"https://api.github.com/repos/{binding.repo}"
                or issue.get("html_url") != f"https://github.com/{binding.repo}/issues/{number}"
                or issue.get("state") not in ("open", "closed")
                or not isinstance(issue.get("updated_at"), str)
                or not issue["updated_at"]
                or (issue.get("body") is not None and not isinstance(issue["body"], str))
                or "pull_request" in issue
            ):
                raise ValueError("accepted completion issue readback differs from bound identity")
            observed.append(
                (
                    {
                        "repository": binding.repo,
                        "issue_number": number,
                        "issue_id": issue["id"],
                        "state": issue["state"],
                        "accepted_plan_revision": target["accepted_plan_revision"],
                        **({"requirement_revision": target["requirement_revision"]} if target.get("requirement_revision") else {}),
                    },
                    issue["updated_at"],
                    issue.get("body"),
                )
            )
            if target.get("requirement_revision") and (
                not issue.get("body") or hashlib.sha256(issue["body"].encode()).hexdigest() != target["requirement_revision"]
            ):
                raise ValueError("accepted requirement body differs from approved revision")
        return observed

    observed = await snapshot()
    if observed != await snapshot():
        raise ValueError("accepted completion issue changed during readback")
    return [item[0] for item in observed]


async def lock_current_contract(session, org_id, flow_id, body):
    node = await session.scalar(
        select(OrchestrationNode)
        .where(
            OrchestrationNode.org_id == org_id,
            OrchestrationNode.flow_id == flow_id,
            OrchestrationNode.id == body.node_id,
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    plan = await session.scalar(
        select(OrchestrationAcceptedPlan)
        .where(
            OrchestrationAcceptedPlan.org_id == org_id,
            OrchestrationAcceptedPlan.flow_id == flow_id,
            OrchestrationAcceptedPlan.plan_hash == body.plan_hash,
            OrchestrationAcceptedPlan.superseded_at.is_(None),
        )
        .execution_options(populate_existing=True)
        .with_for_update()
    )
    if plan is None or not plan.accepted_by_decision_id or node is None or node.state != "passed":
        raise ValueError("protected closure authority changed after intent")


async def close_one(session, org_id, flow_id, body, *, read_provider=None, write_provider=None, service_completion=False):
    verified = await preview(session, org_id, flow_id, body, provider=read_provider, require_service=service_completion)
    matches = [target for target in verified["accepted_issue_bindings"] if target["issue_number"] == body.issue_number]
    if len(matches) != 1 or "requirement_revision" not in matches[0]:
        raise ValueError("accepted requirement body revision is not pinned")
    target = matches[0]
    identity = next((item for item in verified["issue_readback"] if item["issue_number"] == body.issue_number), None)
    if (
        identity is None
        or (identity["state"] != "open" and not service_completion)
        or identity.get("requirement_revision") != target["requirement_revision"]
    ):
        raise ValueError("accepted issue is not open at the approved revision")
    if service_completion:
        version = verified["native"].get("accepted_plan_version")
        if type(version) is not int or version < 1:
            raise ValueError("accepted closure plan version is unavailable")
        key = hashlib.sha256(
            json.dumps(
                [
                    org_id,
                    flow_id,
                    body.node_id,
                    verified["native"]["cycle"],
                    body.decision_id,
                    body.plan_hash,
                    version,
                    target["repository"],
                    target["provider_repository_id"],
                    body.issue_number,
                    target["requirement_revision"],
                ],
                separators=(",", ":"),
            ).encode()
        ).hexdigest()
        previous = await session.scalar(
            select(OrchestrationCompletionIntent).where(
                OrchestrationCompletionIntent.org_id == org_id,
                OrchestrationCompletionIntent.flow_id == flow_id,
                OrchestrationCompletionIntent.node_id == body.node_id,
                OrchestrationCompletionIntent.id == key,
            )
        )
        if previous is not None:
            if (
                previous.status == ActionStatus.SUCCEEDED.value
                and previous.receipt_ref == f"github/issues/{body.issue_number}"
                and (previous.org_id, previous.flow_id, previous.node_id, previous.decision_id) == (org_id, flow_id, body.node_id, body.decision_id)
                and (previous.cycle, previous.accepted_plan_hash, previous.accepted_plan_version)
                == (verified["native"]["cycle"], body.plan_hash, version)
                and (previous.repository, previous.provider_repository_id, previous.issue_number, previous.requirement_revision, previous.issue_id)
                == (target["repository"], target["provider_repository_id"], body.issue_number, target["requirement_revision"], identity["issue_id"])
                and identity["state"] == "closed"
            ):
                return {
                    "scope": "protected-post-verdict",
                    "issue_number": body.issue_number,
                    "status": "replayed",
                    "requirement_revision": target["requirement_revision"],
                }
            raise ValueError("closure write already attempted; independent reconciliation is required")
        if identity["state"] != "open":
            raise ValueError("closure is not attributable to this service operation")
        action = OrchestrationCompletionIntent(
            id=key,
            org_id=org_id,
            flow_id=flow_id,
            node_id=body.node_id,
            decision_id=body.decision_id,
            accepted_plan_hash=body.plan_hash,
            accepted_plan_version=version,
            cycle=verified["native"]["cycle"],
            repository=target["repository"],
            provider_repository_id=target["provider_repository_id"],
            issue_number=body.issue_number,
            requirement_revision=target["requirement_revision"],
            issue_id=identity["issue_id"],
            status=ActionStatus.PREPARED.value,
        )
    else:
        execution = await session.scalar(
            select(OrchestrationExecution).where(
                OrchestrationExecution.org_id == org_id,
                OrchestrationExecution.flow_id == flow_id,
                OrchestrationExecution.node_id == body.node_id,
                OrchestrationExecution.cycle == verified["native"]["cycle"],
            )
        )
        if execution is None:
            raise ValueError("closure execution ledger is unavailable")
        key = f"devlake-close:{body.decision_id}:{body.issue_number}:{target['requirement_revision']}"
        previous = await session.scalar(
            select(OrchestrationAction).where(
                OrchestrationAction.org_id == org_id,
                OrchestrationAction.execution_id == execution.id,
                OrchestrationAction.operation_key == key,
            )
        )
        if previous is not None:
            raise ValueError("closure write already attempted; independent reconciliation is required")
        action = OrchestrationAction(
            org_id=org_id,
            execution_id=execution.id,
            operation_key=key,
            kind="devlake_close_issue",
            status=ActionStatus.PREPARED.value,
            attempt=execution.attempts,
            detail={"repository": target["repository"], "issue_number": body.issue_number, "requirement_revision": target["requirement_revision"]},
        )
    installation = await resolve_installation_id(session, org_id=org_id)
    if installation is None:
        raise ValueError("scoped closure issue installation is unavailable")
    binding = SimpleNamespace(
        org_id=org_id,
        installation_id=installation,
        repo=target["repository"],
        provider_repository_id=target["provider_repository_id"],
    )
    write_provider = write_provider or EvaluationIssueProvider()
    token, app_id = await write_provider.credentials(binding, write=True)
    path = f"/repos/{binding.repo}/issues/{body.issue_number}"

    session.add(action)
    try:
        await session.commit()
    except IntegrityError:
        await session.rollback()
        raise ValueError("closure write already attempted; independent reconciliation is required") from None

    def check(issue, state):
        if (
            not isinstance(issue, dict)
            or issue.get("id") != identity["issue_id"]
            or issue.get("number") != body.issue_number
            or issue.get("repository_url") != f"https://api.github.com/repos/{binding.repo}"
            or issue.get("html_url") != f"https://github.com/{binding.repo}/issues/{body.issue_number}"
            or "pull_request" in issue
            or issue.get("state") != state
            or not isinstance(issue.get("body"), str)
            or not issue["body"]
            or hashlib.sha256((issue.get("body") or "").encode()).hexdigest() != target["requirement_revision"]
        ):
            raise ValueError("closure issue readback differs from accepted requirement")

    try:
        await lock_current_contract(session, org_id, flow_id, body)
        if await preview(session, org_id, flow_id, body, provider=read_provider, require_service=service_completion) != verified:
            raise ValueError("protected closure authority changed before write")
        await write_provider.repository(binding, token)
        check((await write_provider.request(binding, "GET", path, token=token)).json(), "open")
        updated = (await write_provider.request(binding, "PATCH", path, token=token, json={"state": "closed"})).json()
        check(updated, "closed")
        readback = (await write_provider.request(binding, "GET", path, token=token)).json()
        check(readback, "closed")
        closer = updated.get("closed_by")
        if (
            type(app_id) is not int
            or app_id <= 0
            or readback.get("closed_by") != closer
            or not await EvaluationIssueProvider.app_owns_issue(write_provider, binding, {"user": closer}, app_id, token=token)
        ):
            raise ValueError("closure is not attributable to this service operation")
        final = await preview(session, org_id, flow_id, body, provider=read_provider, require_service=service_completion)
        expected = {
            **verified,
            "issue_readback": [
                {**item, "state": "closed"} if item["issue_number"] == body.issue_number else item for item in verified["issue_readback"]
            ],
        }
        if final != expected:
            raise ValueError("protected closure authority changed during write")
    except (ValueError, CycleBlockedError, zipfile.BadZipFile, httpx.HTTPError, asyncio.CancelledError):
        action.status = ActionStatus.UNKNOWN.value
        await session.commit()
        raise
    action.status = ActionStatus.SUCCEEDED.value
    action.receipt_ref = f"github/issues/{body.issue_number}"
    action.observed_at = datetime.now(UTC)
    await session.commit()
    return {
        "scope": "protected-post-verdict",
        "issue_number": body.issue_number,
        "status": "closed",
        "requirement_revision": target["requirement_revision"],
    }


async def preview(session, org_id, flow_id, body, *, provider=None, require_service=False):
    node = await session.scalar(
        select(OrchestrationNode)
        .where(
            OrchestrationNode.id == body.node_id,
            OrchestrationNode.flow_id == flow_id,
            OrchestrationNode.org_id == org_id,
        )
        .execution_options(populate_existing=True)
    )
    if node is None:
        raise ValueError("closure node is unavailable")
    installation = await resolve_installation_id(session, org_id=org_id)
    if installation is None:
        raise ValueError("scoped closure issue installation is unavailable")
    selected = body.selected.model_dump()
    provider = provider or RepositoryEvidenceProvider()
    binding = None
    digest = dispatch_revision = None

    async def read_artifact(runner, artifact):
        nonlocal digest, dispatch_revision, binding
        binding = SimpleNamespace(org_id=org_id, installation_id=installation, repo=runner.repository, provider_repository_id=runner.repository_id)
        digest, dispatch_revision = await verified_original_inventory(provider, binding, selected, artifact)

    native = await read_machine_verdict(
        session,
        node,
        decision_id=body.decision_id,
        plan_hash=body.plan_hash,
        selected=selected,
        verify_artifact=read_artifact,
    )
    if digest is None:
        raise ValueError("original closure artifact has not been read")
    targets = await accepted_completion_targets(session, node, body.plan_hash, require_service=require_service)
    issues = await verified_completion_issues(provider, binding, targets)
    return {
        "native": native,
        "original_44_artifact_sha256": digest,
        "dispatch_revision": dispatch_revision,
        "accepted_issue_bindings": targets,
        "issue_readback": issues,
        "completion": "pending",
    }


@router.post("/flows/{flow_id}/devlake-completion/preview")
async def preview_route(
    flow_id: Annotated[str, Path(min_length=1, max_length=36)],
    body: ClosurePreview,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await AccessControl(db).check_permission(current_user, Permission.PLAN_APPROVE, target_org_id=current_user.org_id)
    try:
        return await preview(db, current_user.org_id, flow_id, body)
    except (ValueError, CycleBlockedError, zipfile.BadZipFile, httpx.HTTPError):
        raise HTTPException(409, {"code": "devlake_closure_unverified"}) from None


@router.post("/flows/{flow_id}/devlake-completion/close")
async def close_route(
    flow_id: Annotated[str, Path(min_length=1, max_length=36)],
    body: ClosureWrite,
    current_user: Annotated[TokenContext, Depends(get_current_user)],
    db: Annotated[AsyncSession, Depends(get_db)],
):
    await AccessControl(db).check_permission(current_user, Permission.PLAN_APPROVE, target_org_id=current_user.org_id)
    from src.agentauth.bootstrap import BootstrapRefusedError
    from src.agentauth.human_control import authorize_human_session

    try:
        human = await authorize_human_session(current_user, db)
    except BootstrapRefusedError:
        raise HTTPException(403, "An authenticated human plan approver is required.") from None
    if human.tenant_id != current_user.org_id:
        raise HTTPException(403, "An authenticated human plan approver is required.")
    try:
        return await close_one(db, current_user.org_id, flow_id, body)
    except (ValueError, CycleBlockedError, zipfile.BadZipFile, httpx.HTTPError):
        raise HTTPException(409, {"code": "devlake_closure_unverified"}) from None
