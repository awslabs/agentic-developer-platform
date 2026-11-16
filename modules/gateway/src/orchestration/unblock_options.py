"""Executable unblock options for a node that stopped moving (issue #9691).

The engine already records why it stopped: a ``DeliveryProgress`` blocker, the node
state, a flow pause, a gate waiting for a human. What it never did was tell the person
looking at the node what they can *do*. This module turns those observations into a
short list of options, each naming the engine's observation, the effect of taking it,
who may take it, whether its preconditions hold right now, and the exact CLI command,
API call and dashboard location. The graph route attaches the list to every node that
needs attention; the dashboard renders it and ``adp flow show`` prints it.

Rules are pure functions of the already-computed node read model, so the dashboard and
the CLI can never disagree with each other or with the engine. Nothing here performs a
recovery: every option points at an existing, revision-fenced server operation, and an
option whose preconditions are known to fail is still listed, marked not applicable,
with the reason, so a person is told up front instead of by a 409.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from .delivery_progress import DeliveryProgress

# The server's canonical resumable states (controls._RESUMABLE_STATES); "rejected" is not a node state.
RESUMABLE_STATES = ("failed", "halted", "rejected_at_gate", "awaiting_merge")
# Nothing is ever owed on a node the engine has finished with or replaced (dev 2026-11-06:
# fourteen superseded stories of a re-planned flow were listed as needing attention).
TERMINAL_STATES = ("superseded", "passed", "waived", "skipped", "cancelled", "complete", "completed")
ATTENTION_STATES = ("failed", "halted", "rejected", "rejected_at_gate")
REVIEW_RECOVERY_STATES = ("running", "awaiting_merge", "failed")

# What the engine's block vocabulary means to a reader. Codes come from
# ``execution_state.BlockCode``, ``delivery_progress`` outcomes and the review-cycle
# block reasons; the CLI and dashboard show these words, never the code alone.
BLOCK_WHY = {
    "attempts_exhausted": "The review and repair cycle used up its allowed attempts without a verified result.",
    "continuation_attempts_exhausted": "The review and repair cycle used up its allowed attempts without a verified result.",
    "budget_exhausted": "A run was refused at a spend ceiling of the flow's budget.",
    "human_gate_required": "A gate in this flow is waiting for a human decision.",
    "human_input_required": "The worker asked a question only the requester can answer.",
    "human_refused": "A human declined the previous proposal.",
    "dependency_unsatisfied": "A predecessor node has not passed yet.",
    "authority_unverifiable": "The engine could not confirm the policy or claim this work runs under.",
    "credential_unavailable": "A scoped credential this step needs is not connected.",
    "review_bootstrap_failing": "The reviewer failed to start repeatedly.",
    "provider_unavailable": "GitHub or another provider is not answering.",
    "ownership_lost": "The work claim moved on; this run is stale.",
    "changes_requested": "The reviewer requested changes on the current pull request.",
    "review_stale": "The approval applies to an older commit than the pull request head.",
    "review_required": "The current pull request head has no approval yet.",
    "review_unverified": "The review evidence could not be verified.",
    "ci_failed": "Required checks failed on the pull request head.",
    "ci_pending": "Required checks are still running on the pull request head.",
    "ci_missing": "No successful required check exists for the pull request head.",
    "head_changed": "The pull request head differs from the revision the engine registered.",
    "pr_identity_changed": "The pull request's identity changed since registration.",
    "pr_binding_missing": "No pull request is registered for this attempt.",
    "bound_delivery_missing": "The registered pull request no longer matches this story.",
    "merge_conflict": "The pull request has merge conflicts.",
    "github_merge_blocked": "GitHub's merge requirements are not met.",
    "policy_expired": "The accepted execution policy has expired.",
    "flow_deadline_exhausted": "The flow's approved execution window is exhausted.",
    "flow_not_active": "The flow is paused or no longer active.",
    "repair_requires_approval": "The accepted policy does not allow autonomous repair.",
    "failure_requires_operator": "The recorded failure needs an operator to inspect it.",
    "worker_failed_or_halted": "The worker failed or was halted.",
    "wall_clock_limit_exceeded": "The flow's wall-clock limit was exceeded.",
    "review_worker_budget_exhausted": "The reviewer's run budget was exhausted.",
    "execution_stale": "The recorded execution belongs to a previous attempt or plan; the engine continues it under the current one.",
    "budget_wait": "The current worker is waiting for model budget admission.",
    "budget_reservations_pending": "The current worker is waiting for earlier budget reservations to settle.",
    "budget_unavailable": "Budget enforcement could not verify spend for the current worker's request; the worker retries.",
    "report_assignment_expired": "The worker's assignment expired before it reported back.",
}


class UnblockPrecondition(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    # True: holds now. False: known not to hold (the option is not applicable).
    # None: only the server operation's preview can tell; the option stays applicable.
    met: bool | None
    detail: str


class UnblockApi(BaseModel):
    model_config = ConfigDict(extra="forbid")

    method: Literal["GET", "POST"]
    path: str
    body_fields: list[str] = Field(default_factory=list)
    # A preview call that must precede the committing call, when the operation has one.
    preview_path: str | None = None


class UnblockOption(BaseModel):
    model_config = ConfigDict(extra="forbid")

    code: str
    title: str
    why: str
    effect: str
    actor: Literal["owner", "platform_admin", "engine"]
    applicable: bool
    preconditions: list[UnblockPrecondition] = Field(default_factory=list)
    cli: str | None = None
    api: UnblockApi | None = None
    ui: str | None = None


def _why(progress: DeliveryProgress | None, fallback: str) -> str:
    if progress is None:
        return fallback
    if progress.blocker == "attempts_exhausted" and progress.detail and " " in progress.detail:
        # #9694: the engine recorded what the attempts did; that beats the generic sentence.
        return progress.detail
    codes = [progress.blocker, *progress.blockers, progress.detail]
    for code in codes:
        if code and code in BLOCK_WHY:
            return BLOCK_WHY[code]
    if progress.blocker:
        return f"The engine stopped on '{progress.blocker}'."
    return fallback


def _node_resume(*, flow_id: str, node_id: str, state: str) -> UnblockOption:
    resumable = state in RESUMABLE_STATES
    return UnblockOption(
        code="node_resume",
        title="Resume the node",
        why="Resume moves a failed, halted or rejected node back to ready; the engine then dispatches it again.",
        effect="The node returns to ready and the engine dispatches the next attempt. Attempts are not reset.",
        actor="owner",
        applicable=resumable,
        preconditions=[
            UnblockPrecondition(
                code="node_state_resumable",
                met=resumable,
                detail=(
                    f"Node state is '{state}'."
                    if resumable
                    else f"Node state is '{state}'; only a failed, halted, rejected-at-gate or awaiting-merge node can be resumed."
                ),
            )
        ],
        cli=(
            f'adp flow node resume {node_id} --flow {flow_id} --reason "<why it is safe to continue>"  '
            "# dry run first; then repeat with --yes --expect-revision REV --operation-id UUID"
        ),
        api=UnblockApi(
            method="POST",
            path=f"/orchestration/nodes/{node_id}/resume",
            body_fields=["reason", "reconciled", "expected_flow_id", "expected_revision"],
        ),
        ui="Flow page → this node → Resume",
    )


def _review_recovery(*, flow_id: str, node_id: str, state: str, progress: DeliveryProgress | None, bound_pr: dict | None) -> UnblockOption:
    state_ok = state in REVIEW_RECOVERY_STATES
    has_pr = bool(bound_pr) and bound_pr.get("state", "active") == "active"
    pr_text = f"pull request #{bound_pr['pr_number']} in {bound_pr['repo']}" if has_pr else "the registered pull request"
    return UnblockOption(
        code="review_recovery",
        title="Re-review the current pull request head",
        why=_why(progress, "The review cycle stopped before a verified review of the current head."),
        effect=(
            f"Records the last reviewer run as exited and starts a fresh review of the current head of {pr_text}. "
            "Attempts and receipts are preserved; nothing is marked complete."
        ),
        actor="owner",
        applicable=state_ok and has_pr,
        preconditions=[
            UnblockPrecondition(
                code="node_state_current",
                met=state_ok,
                detail=f"Node state is '{state}'."
                if state_ok
                else f"Node state is '{state}'; review recovery needs running, awaiting_merge or failed.",
            ),
            UnblockPrecondition(
                code="pull_request_registered",
                met=has_pr,
                detail=f"{pr_text[0].upper()}{pr_text[1:]} is registered." if has_pr else "No active pull request is registered for this attempt.",
            ),
            UnblockPrecondition(code="last_worker_exited", met=None, detail="The previous reviewer run must have exited; the preview checks this."),
            UnblockPrecondition(
                code="current_head_named", met=None, detail="Pass the pull request's current head SHA; the preview refuses an outdated one."
            ),
        ],
        cli=f'adp flow node review-recovery {node_id} --flow {flow_id} --head <current PR head SHA> --reason "<why the head is ready for review>"',
        api=UnblockApi(
            method="POST",
            path=f"/orchestration/nodes/{node_id}/review-recovery/accept",
            preview_path=f"/orchestration/nodes/{node_id}/review-recovery/preview",
            body_fields=["expected_attempt", "expected_plan_version", "expected_run_id", "expected_head_sha", "reason", "expected_snapshot"],
        ),
        ui="Flow page → this node → Unblock → Re-review current head",
    )


def _recover_pr(*, flow_id: str, node_id: str, kind: str, bound_pr: dict | None) -> UnblockOption:
    is_story = kind == "story"
    return UnblockOption(
        code="recover_pr",
        title="Bind the reviewed pull request head",
        why="The engine continues from the exact pull request head a human names; it never guesses which revision was reviewed.",
        effect="Registers that repository, pull request and head SHA as the implementation the engine verifies and merges.",
        actor="owner",
        applicable=is_story,
        preconditions=[
            UnblockPrecondition(
                code="story_node", met=is_story, detail="Only story nodes carry an implementation pull request." if not is_story else "Story node."
            ),
            UnblockPrecondition(
                code="head_reviewed",
                met=None,
                detail="The head you bind must be the one that was reviewed; the engine re-verifies checks and review on it.",
            ),
        ],
        cli=(
            f"adp flow recover-pr {flow_id} --node {node_id} --request-file recover.json  "
            '# recover.json: {"repo": "owner/name", "pr_number": N, "head_sha": "<40-hex>", "reason": "<10+ chars>"}; '
            "the first run is a dry run, then repeat with --yes --expect-revision REV --operation-id UUID"
            + (f"  # current binding: {bound_pr['repo']}#{bound_pr['pr_number']}" if bound_pr else "")
        ),
        api=UnblockApi(
            method="POST",
            path=f"/orchestration/flows/{flow_id}/nodes/{node_id}/pull-request-recovery",
            body_fields=["repo", "pr_number", "head_sha", "reason", "expected_revision"],
        ),
        ui="Flow page → this node → Unblock → Bind reviewed PR",
    )


def _resume_continuation(
    *, node_id: str, kind: str, state: str, blockers: set, progress: DeliveryProgress | None, bound_pr: dict | None
) -> UnblockOption:
    """Restore the current assignment after an engine-recorded outer timeout.

    Applicability follows ``lifecycle_recovery.resume_continuation``: a story whose node
    is running (same assignment) or failed by an outer timeout; the shared path refuses an
    expired report assignment outright. What the read model cannot see (the last decision
    kind, the claim) stays an unknown precondition for the server to check.
    """
    is_story = kind == "story"
    state_ok = state in ("running", "failed")
    expired = "report_assignment_expired" in blockers
    has_pr = bool(bound_pr) and bound_pr.get("state", "active") == "active"
    return UnblockOption(
        code="resume_continuation",
        title="Restore the current worker assignment",
        why=_why(progress, "The engine recorded a timeout or a stale claim on the current assignment."),
        effect=(
            "Restores only the current assignment after an engine-recorded timeout. It does not take over a claim, "
            "mark a worker finished, reset attempts or create a dispatch."
        ),
        actor="owner",
        applicable=is_story and state_ok and not expired and has_pr,
        preconditions=[
            UnblockPrecondition(
                code="story_node", met=is_story, detail="Story node." if is_story else "Only story nodes carry a worker assignment to restore."
            ),
            UnblockPrecondition(
                code="pull_request_registered",
                met=has_pr,
                detail="A current pull request is registered."
                if has_pr
                else "No active pull request is registered for this attempt; the continuation path refuses a missing binding.",
            ),
            UnblockPrecondition(
                code="node_state_current_or_outer_timeout",
                met=state_ok,
                detail=(
                    f"Node state is '{state}'."
                    if state_ok
                    else f"Node state is '{state}'; the assignment is restored only for a running node or one failed by an outer timeout."
                ),
            ),
            UnblockPrecondition(
                code="assignment_not_expired",
                met=not expired,
                detail="The worker's report assignment expired; the continuation path refuses it. Resume the node instead once it fails."
                if expired
                else "The assignment has not expired.",
            ),
            UnblockPrecondition(
                code="assignment_current",
                met=None,
                detail="The assignment must still be the current one for this attempt and plan; the server checks this.",
            ),
        ],
        cli=None,
        api=UnblockApi(
            method="POST",
            path=f"/orchestration/nodes/{node_id}/resume-continuation",
            body_fields=["expected_attempt", "expected_plan_version", "expected_run_id", "reason"],
        ),
        ui=None,
    )


def _gate_decision(*, node_id: str) -> UnblockOption:
    return UnblockOption(
        code="gate_decision",
        title="Decide the gate",
        why=BLOCK_WHY["human_gate_required"],
        effect="Approving lets the engine continue past the gate; rejecting stops it and records your reason.",
        actor="owner",
        applicable=True,
        cli=f"adp flow gate approve {node_id} --expect-plan-hash <hash from 'adp flow plans'>   # or: adp flow gate reject {node_id} --reason ...",
        api=UnblockApi(method="POST", path=f"/orchestration/gates/{node_id}/approve", body_fields=["reason", "expected_plan_hash"]),
        ui="Flow page → this gate → Approve / Reject",
    )


def _flow_resume(*, flow_id: str) -> UnblockOption:
    return UnblockOption(
        code="flow_resume",
        title="Resume flow execution",
        why="New work is paused for the whole flow; the engine dispatches nothing while it is paused.",
        effect="The engine resumes dispatching eligible nodes. Existing attempts and progress are kept.",
        actor="owner",
        applicable=True,
        cli=None,
        api=UnblockApi(method="POST", path=f"/orchestration/flows/{flow_id}/execution", body_fields=["paused"]),
        ui="Flow page → Settings → Flow execution → Resume",
    )


def _budget_increase(*, flow_id: str) -> UnblockOption:
    return UnblockOption(
        code="budget_increase",
        title="Raise the flow's budget limits",
        why=BLOCK_WHY["budget_exhausted"],
        effect="A recorded increase lets the engine recheck on its own; no resume is needed.",
        actor="platform_admin",
        applicable=True,
        cli=None,
        api=UnblockApi(
            method="POST",
            path=f"/orchestration/flows/{flow_id}/budget/accept",
            preview_path=f"/orchestration/flows/{flow_id}/budget/preview",
            body_fields=["expected_plan_version", "expected_plan_hash", "limits", "reason", "expected_snapshot"],
        ),
        ui="Flow page → Budget panel → Increase",
    )


def _connect_credential() -> UnblockOption:
    return UnblockOption(
        code="connect_credential",
        title="Connect the missing credential",
        why=BLOCK_WHY["credential_unavailable"],
        effect="Once the connection is verified the engine rechecks and continues.",
        actor="owner",
        applicable=True,
        ui="Settings → Connections",
    )


def _answer_required_input(*, issue_url: str | None, required_input: str | None) -> UnblockOption:
    return UnblockOption(
        code="answer_required_input",
        title="Answer the worker's question",
        why=required_input or BLOCK_WHY["human_input_required"],
        effect="The engine rechecks once the answer is recorded on the story issue.",
        actor="owner",
        applicable=True,
        cli=None,
        ui=f"Story issue: {issue_url}" if issue_url else "Story issue (link in the node panel)",
    )


def _wait_for_engine(*, progress: DeliveryProgress | None) -> UnblockOption:
    when = progress.next_check_at if progress and progress.next_check_at else None
    action = progress.scheduled_action if progress and progress.scheduled_action else "recheck"
    return UnblockOption(
        code="wait_for_engine",
        title="Wait for the engine's next check",
        why=_why(progress, "The engine owns the next step."),
        effect=f"The engine will {action.lower()}" + (f" at {when}." if when else " on its schedule."),
        actor="engine",
        applicable=True,
    )


def _report_block(*, flow_id: str, node_id: str, code: str) -> UnblockOption:
    return UnblockOption(
        code="report_block",
        title="Report this block",
        why=f"The engine stopped on '{code}', which has no documented owner action yet.",
        effect="A platform issue with the node id, flow id and this code lets the platform team add the missing option.",
        actor="owner",
        applicable=True,
        cli=f"adp flow show {flow_id} --json   # attach the node {node_id} and code '{code}' to the issue",
    )


def needs_attention(
    *, kind: str, state: str, display_state: str | None, stalled: bool, progress: DeliveryProgress | None, execution_paused: bool
) -> bool:
    if state in TERMINAL_STATES:
        return False
    if state in ATTENTION_STATES or stalled or display_state == "stalled":
        return True
    if kind == "gate" and state == "awaiting_gate":
        return True
    if progress is not None and (progress.blocker or progress.automation == "blocked" or progress.required_input):
        return True
    # A paused flow is actionable only where work would otherwise run; pending nodes stay quiet.
    return execution_paused and state in ("ready", "running")


def unblock_options(
    *,
    flow_id: str,
    node_id: str,
    kind: str,
    state: str,
    display_state: str | None,
    stalled: bool,
    progress: DeliveryProgress | None,
    bound_pull_request: dict | None,
    execution_paused: bool,
    issue_url: str | None = None,
) -> list[UnblockOption]:
    """The options for one node, applicable first; empty when nothing needs attention."""
    if not needs_attention(
        kind=kind, state=state, display_state=display_state, stalled=stalled, progress=progress, execution_paused=execution_paused
    ):
        return []
    options: list[UnblockOption] = []
    blockers = set()
    if progress is not None:
        blockers.update(code for code in [progress.blocker, *progress.blockers, progress.detail] if code)

    if kind == "gate" and state == "awaiting_gate":
        options.append(_gate_decision(node_id=node_id))
    if execution_paused and state in ("ready", "running"):
        options.append(_flow_resume(flow_id=flow_id))
    if "budget_exhausted" in blockers or "review_worker_budget_exhausted" in blockers:
        options.append(_budget_increase(flow_id=flow_id))
    if "credential_unavailable" in blockers:
        options.append(_connect_credential())
    if "human_input_required" in blockers or (progress is not None and progress.required_input and progress.actor not in ("engine",)):
        options.append(_answer_required_input(issue_url=issue_url, required_input=progress.required_input if progress else None))

    review_codes = {
        "attempts_exhausted",
        "continuation_attempts_exhausted",
        "changes_requested",
        "review_stale",
        "review_required",
        "review_unverified",
        "ci_failed",
        "ci_missing",
        "review_bootstrap_failing",
        "worker_failed_or_halted",
    }
    pr_codes = {
        "head_changed",
        "pr_identity_changed",
        "pr_binding_missing",
        "bound_delivery_missing",
        "attempts_exhausted",
        "continuation_attempts_exhausted",
    }
    if kind == "story" and (blockers & review_codes or state in ATTENTION_STATES or display_state == "stalled" or stalled):
        options.append(_review_recovery(flow_id=flow_id, node_id=node_id, state=state, progress=progress, bound_pr=bound_pull_request))
    if kind == "story" and (blockers & pr_codes or (state in ATTENTION_STATES and bound_pull_request)):
        options.append(_recover_pr(flow_id=flow_id, node_id=node_id, kind=kind, bound_pr=bound_pull_request))
    runtime_waits = blockers & {"budget_wait", "budget_reservations_pending", "budget_unavailable"}
    if blockers & {"execution_stale", "ownership_lost", "authority_unverifiable", "report_assignment_expired"}:
        options.append(
            _resume_continuation(node_id=node_id, kind=kind, state=state, blockers=blockers, progress=progress, bound_pr=bound_pull_request)
        )
    # Gates are decided while awaiting; a rejected gate is resumed like any other node.
    if kind != "gate" or state == "rejected_at_gate":
        options.append(_node_resume(flow_id=flow_id, node_id=node_id, state=state))

    if runtime_waits:
        # A live worker's budget wait is the engine's to clear; the owner raises limits only on an actual refusal.
        options.append(_wait_for_engine(progress=progress))
        if "budget_unavailable" in blockers:
            options.append(_report_block(flow_id=flow_id, node_id=node_id, code="budget_unavailable"))
    engine_owned = (
        progress is not None
        and (progress.actor == "engine" or progress.scheduled_action)
        and not any(o.applicable and o.actor != "engine" for o in options)
    )
    known = blockers & set(BLOCK_WHY) or blockers & {"dependency_unsatisfied", "provider_unavailable", "ownership_lost", "authority_unverifiable"}
    if (engine_owned or (progress is not None and progress.next_check_at and not any(o.applicable for o in options))) and not any(
        o.code == "wait_for_engine" for o in options
    ):
        options.append(_wait_for_engine(progress=progress))
    if blockers and not known and not any(o.applicable and o.actor != "engine" for o in options):
        options.append(_report_block(flow_id=flow_id, node_id=node_id, code=sorted(blockers)[0]))

    options.sort(key=lambda o: (not o.applicable, o.actor == "engine"))
    return options


RUNTIME_WAIT_CODES = ("budget_wait", "budget_reservations_pending", "budget_unavailable")


def options_when_waiting(
    *,
    flow_id: str,
    node_id: str,
    kind: str,
    state: str,
    display_state: str | None,
    stalled: bool,
    progress: DeliveryProgress | None,
    bound_pull_request: dict | None,
    execution_paused: bool,
    issue_url: str | None = None,
) -> dict[str, list[UnblockOption]]:
    """The options the node would carry under each live-worker budget wait the overlay can apply.

    The dashboard reads the graph without activity and applies ``with_runtime_budget_wait``
    itself; it then needs the options for the overlaid node without recomputing server
    logic. This precomputes them in the graph route, from the very progress and context
    the graph serves, by applying the same overlay the server would: blocker, blockers and
    automation from the wait, everything else (scheduled action, next check, stage) kept.
    Empty when the overlay cannot apply to this node.
    """
    if kind != "story" or state not in ("running", "awaiting_merge") or progress is None or progress.blocker or progress.automation != "engine":
        return {}
    options: dict[str, list[UnblockOption]] = {}
    for code in RUNTIME_WAIT_CODES:
        overlaid = progress.model_copy(update={"blocker": code, "blockers": [code], "automation": "blocked", "detail": BLOCK_WHY[code]})
        options[code] = unblock_options(
            flow_id=flow_id,
            node_id=node_id,
            kind=kind,
            state=state,
            display_state=display_state,
            stalled=stalled,
            progress=overlaid,
            bound_pull_request=bound_pull_request,
            execution_paused=execution_paused,
            issue_url=issue_url,
        )
    return options
