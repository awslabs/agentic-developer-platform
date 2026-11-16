"""Why a review cycle ended where it did, from the rows the engine already keeps (#9694).

The review-cycle handler records one `review_cycle_dispatch` action per attempt
(review or repair, with the head it was dispatched for) and the reviewer harness
records one `review_evidence` action per verdict (reviewed head, verdict, the
findings it left open, whether the review completed). Until #9694 nothing joined
them for a reader: a block said "attempts exhausted" and the person had to read
the database to learn that every attempt failed on the same CI check.

This module is pure. It never reads a provider, never authorizes anything and
adds no new way out of a block; it only narrates evidence that is already
durable. The engine uses the summary as the block detail when attempts run out;
the graph and activity reads attach the full history to the node.
"""

from __future__ import annotations

import json
from typing import Any

from pydantic import BaseModel, ConfigDict

DISPATCH_KIND = "review_cycle_dispatch"
EVIDENCE_KIND = "review_evidence"
MAX_ROWS = 100  # the engine's own `review_cycle.MAX_HISTORY`
MAX_LISTED = 5
SHORT = 8


class ReviewAttempt(BaseModel):
    model_config = ConfigDict(extra="forbid")

    sequence: int
    action: str
    head_sha: str | None
    run_id: str
    dispatched_at: str | None
    asked_to_fix: list[str]
    verdict: str | None
    reviewed_head_sha: str | None
    complete_review: bool
    failing_checks: list[str]
    findings: list[str]
    run_status: str | None
    outcome: str


class ReviewHistory(BaseModel):
    model_config = ConfigDict(extra="forbid")

    pull_request: str | None
    attempts: list[ReviewAttempt]
    summary: str
    truncated: bool = False


def short(sha: str | None) -> str:
    return (sha or "")[:SHORT] or "an unknown head"


def _detail(row) -> dict:
    detail = getattr(row, "detail", None)
    if isinstance(detail, str):
        try:
            detail = json.loads(detail)
        except (TypeError, ValueError):
            return {}
    return detail if isinstance(detail, dict) else {}


def _cycle_input(detail: dict) -> dict:
    raw = detail.get("cycle_input")
    if isinstance(raw, dict):
        return raw
    try:
        parsed = json.loads(raw or "{}")
    except (TypeError, ValueError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _text(value: Any, limit: int = 200) -> str:
    text = value if isinstance(value, str) else json.dumps(value, default=str) if value is not None else ""
    return text if len(text) <= limit else text[: limit - 1] + "…"


def _findings(findings) -> tuple[list[str], list[str]]:
    """(failing required checks, open blocking findings) named for a reader."""
    from .review_cycle import failing_required_checks, open_blocking_findings

    if not isinstance(findings, list):
        return [], []
    checks: list[str] = []
    for finding in findings:
        if isinstance(finding, dict) and finding.get("finding_id") == "delivery-blocked":
            # `failing_required_checks` names them "<check>: <state>"; a reader wants the check.
            checks.extend(name.rsplit(": ", 1)[0] for name in failing_required_checks([finding]) or [])
    defects = [_text(item.get("summary") or item.get("finding_id") or "unnamed finding") for item in open_blocking_findings(findings)]
    return list(dict.fromkeys(checks)), defects[:MAX_LISTED]


def _asked_to_fix(detail: dict) -> list[str]:
    findings = detail.get("findings")
    if not isinstance(findings, list):
        return []
    out = []
    for finding in findings[:MAX_LISTED]:
        if isinstance(finding, dict):
            out.append(_text(finding.get("summary") or finding.get("finding_id") or "unnamed finding"))
        elif finding is not None:
            out.append(_text(finding))
    return out


def _run_id(row, detail: dict) -> str:
    from .review_cycle_dispatch import continuation_run_id

    key = getattr(row, "operation_key", None)
    if key:
        return continuation_run_id(key)
    receipt = getattr(row, "receipt_ref", None) or ""
    return receipt.removeprefix("dispatch:") or str(detail.get("active_run_id") or "")


def _outcome(*, attempt_action: str, evidence: dict | None, cycle: dict | None, run_status: str | None, retired: bool) -> str:
    if retired:
        return "Retired before it started: the pull request head moved on. The attempt still counts."
    if evidence is None:
        if run_status == "failed":
            return "The worker exited failed without recording a verdict."
        if run_status in {"complete", "completed", "succeeded"}:
            return "The worker finished without recording a verdict."
        if run_status in {"budget_stopped", "cancelled", "revoked"}:
            return f"The worker stopped ({run_status}) without recording a verdict."
        return "No verdict was recorded for this attempt."
    verdict = evidence.get("verdict") or ("approve" if evidence.get("complete_review") == "true" else "no verdict")
    head = short(evidence.get("reviewed_head_sha"))
    checks, defects = _findings((cycle or {}).get("findings"))
    if evidence.get("publication_outstanding") == "true":
        return f"The reviewer reached '{verdict}' on head {head} but could not publish it."
    if evidence.get("complete_review") == "true":
        return f"Review of head {head} completed with '{verdict}'."
    parts = [f"Reviewer posted '{verdict}' on head {head}"]
    if checks:
        parts.append(f"required check{'s' if len(checks) > 1 else ''} {', '.join(checks)} failed")
    if defects:
        parts.append(f"{len(defects)} open finding{'s' if len(defects) > 1 else ''}: {'; '.join(defects)}")
    if len(parts) == 1:
        parts.append("the review did not complete" if attempt_action == "review" else "the repair did not clear the review")
    return parts[0] + ": " + "; ".join(parts[1:]) + "."


def review_history(rows, *, run_status: dict[str, str] | None = None, truncated: bool = False) -> ReviewHistory | None:
    """Narrate one execution's review cycle from its action rows, oldest first.

    `rows` are `OrchestrationAction`-shaped (kind, status, operation_key, detail,
    receipt_ref, created_at). Verdicts join attempts through the reviewer run id
    the dispatch key determines; an orphan verdict is never attributed to an
    attempt it did not come from. Returns None when no attempt was dispatched.
    """
    from .unstarted_review import retired_unstarted_dispatch

    statuses = run_status or {}
    rows = sorted(rows, key=lambda row: (str(getattr(row, "created_at", "") or ""), str(getattr(row, "id", "") or "")))
    if len(rows) > MAX_ROWS:
        rows, truncated = rows[:MAX_ROWS], True
    dispatches = [row for row in rows if getattr(row, "kind", None) == DISPATCH_KIND]
    if not dispatches:
        return None
    evidence_by_run: dict[str, tuple[dict, dict]] = {}
    for row in rows:
        if getattr(row, "kind", None) != EVIDENCE_KIND or getattr(row, "status", None) != "succeeded":
            continue
        detail = _detail(row)
        cycle = _cycle_input(detail)
        reviewer = cycle.get("reviewer_run_id")
        if isinstance(reviewer, str) and reviewer:
            evidence_by_run[reviewer] = (detail, cycle)  # the latest verdict for that run wins
    attempts: list[ReviewAttempt] = []
    pull_request = None
    for index, row in enumerate(dispatches, start=1):
        detail = _detail(row)
        run_id = _run_id(row, detail)
        if pull_request is None and detail.get("repo") and detail.get("pr_number"):
            pull_request = f"{detail['repo']}#{detail['pr_number']}"
        evidence, cycle = evidence_by_run.get(run_id, (None, None))
        action = str(detail.get("action") or "review")
        checks, defects = _findings((cycle or {}).get("findings")) if evidence else ([], [])
        status = statuses.get(run_id)
        attempts.append(
            ReviewAttempt(
                sequence=int(detail.get("sequence") or index),
                action=action,
                head_sha=detail.get("head_sha"),
                run_id=run_id,
                dispatched_at=str(getattr(row, "created_at", None) or detail.get("arrived_at") or "") or None,
                asked_to_fix=_asked_to_fix(detail) if action == "repair" else [],
                verdict=(evidence or {}).get("verdict"),
                reviewed_head_sha=(evidence or {}).get("reviewed_head_sha"),
                complete_review=(evidence or {}).get("complete_review") == "true",
                failing_checks=checks,
                findings=defects,
                run_status=status,
                outcome=_outcome(
                    attempt_action=action,
                    evidence=evidence,
                    cycle=cycle,
                    run_status=status,
                    retired=retired_unstarted_dispatch(row),
                ),
            )
        )
    return ReviewHistory(pull_request=pull_request, attempts=attempts, summary=summarize(attempts, pull_request), truncated=truncated)


def summarize(attempts: list[ReviewAttempt], pull_request: str | None) -> str:
    reviews = sum(1 for attempt in attempts if attempt.action == "review")
    repairs = len(attempts) - reviews
    where = f" on {pull_request}" if pull_request else ""
    count = (
        f"{len(attempts)} attempt{'s' if len(attempts) != 1 else ''}{where}: "
        f"{reviews} review{'s' if reviews != 1 else ''}, {repairs} repair{'s' if repairs != 1 else ''}."
    )
    judged = [attempt for attempt in attempts if attempt.verdict or attempt.complete_review]
    if not judged:
        return count + " No review verdict was recorded for any attempt."
    verdicts = {attempt.verdict or "approve" for attempt in judged}
    checks = [tuple(attempt.failing_checks) for attempt in judged]
    heads = list(dict.fromkeys(short(attempt.reviewed_head_sha) for attempt in judged if attempt.reviewed_head_sha))
    if len(judged) == len(attempts) and len(verdicts) == 1 and checks[0] and all(check == checks[0] for check in checks):
        names = ", ".join(checks[0])
        return (
            f"{count} Every attempt ended with '{next(iter(verdicts))}' because required check{'s' if len(checks[0]) > 1 else ''} "
            f"{names} failed (head{'s' if len(heads) > 1 else ''} {', '.join(heads)})."
        )
    return f"{count} Latest: {attempts[-1].outcome}"


async def review_rows_by_node(session, *, org_id: str, flow_id: str, attempts: dict[str, int]) -> dict[str, list]:
    """Review-cycle rows of each node's CURRENT attempt, bounded like the engine's own read.

    `attempts` maps node id → the node's current attempt; only the execution
    whose cycle equals it is read, so a retried node never shows an earlier
    cycle's verdicts as the history of the attempt it is on (review F1). One
    query for the executions, one for the rows (at most MAX_ROWS + 1 per
    execution so truncation is detectable). Tenant-filtered before anything is
    projected; nodes outside the flow are ignored.
    """
    from sqlalchemy import func, select

    from .models import OrchestrationAction, OrchestrationExecution

    if not attempts:
        return {}
    executions = await session.execute(
        select(OrchestrationExecution.id, OrchestrationExecution.node_id, OrchestrationExecution.cycle)
        .where(
            OrchestrationExecution.org_id == org_id,
            OrchestrationExecution.flow_id == flow_id,
            OrchestrationExecution.node_id.in_(list(attempts)),
        )
        .order_by(OrchestrationExecution.node_id, OrchestrationExecution.cycle.desc())
    )
    execution_node: dict[str, str] = {}
    for execution_id, node_id, cycle in executions.all():
        if cycle == attempts.get(node_id) and node_id not in execution_node.values():
            execution_node[execution_id] = node_id
    if not execution_node:
        return {}
    ranked = (
        select(
            OrchestrationAction,
            func.row_number()
            .over(partition_by=OrchestrationAction.execution_id, order_by=(OrchestrationAction.created_at, OrchestrationAction.id))
            .label("rank"),
        )
        .where(
            OrchestrationAction.org_id == org_id,
            OrchestrationAction.execution_id.in_(list(execution_node)),
            OrchestrationAction.kind.in_([DISPATCH_KIND, EVIDENCE_KIND, "merge_repair_request"]),
        )
        .subquery()
    )
    action = ranked.c
    rows = await session.execute(select(ranked).where(action.rank <= MAX_ROWS + 1).order_by(action.execution_id, action.rank))
    by_node: dict[str, list] = {}
    for row in rows.mappings().all():
        by_node.setdefault(execution_node[row["execution_id"]], []).append(_Row(row))
    return by_node


class _Row:
    """Attribute view over a mapped action row, so the pure builder sees one shape."""

    __slots__ = ("id", "kind", "status", "operation_key", "detail", "receipt_ref", "created_at")

    def __init__(self, mapping):
        for name in self.__slots__:
            setattr(self, name, mapping.get(name))
