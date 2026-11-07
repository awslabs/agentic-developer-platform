"""#9694: a review-cycle block names what the attempts did, from the engine's own rows."""

from __future__ import annotations

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

from src.orchestration.delivery_progress import DeliveryProgress
from src.orchestration.review_cycle_dispatch import continuation_run_id
from src.orchestration.review_history import MAX_ROWS, review_history
from src.orchestration.unblock_options import unblock_options

T0 = datetime(2026, 11, 6, 13, 30, tzinfo=UTC)
HEAD1 = "07ebe39061ba8e675f7ed0d65551e02915b6d066"
HEAD2 = "1732553d5e6c022d2b7812493c0943b47d8de1e0"
HEAD3 = "756e1489e63cdde2555492b1e2c34dc210406ee5"
PREVIOUS = "orch:4928bf3b-6226-5e3c-ab14-5b00dc408009"
REPAIR_ASK = "Repair the failing CI checks for this story and rerun validation: DevLake POC / verify: failure"


def ci_finding(head, check="DevLake POC / verify"):
    return {
        "disposition": "open",
        "evidence_refs": [],
        "finding_id": "delivery-blocked",
        "severity": "blocking",
        "stage": "functional",
        "summary": json.dumps(
            {"source": "required-checks", "evidence": {"state": "failed", "head_sha": head, "checks": [{"name": check, "state": "failure"}]}}
        ),
    }


def dispatch(sequence, action, head, previous_run, *, at, status="succeeded", receipt=True):
    key = (
        f"review_cycle_dispatch:execution=e1:cycle=1:plan=3:claim=c1:generation=1:6={action}:1={sequence}:40={head}:"
        f"{len(previous_run)}={previous_run}"
    )
    run_id = continuation_run_id(key)
    return SimpleNamespace(
        id=f"d{sequence}",
        kind="review_cycle_dispatch",
        status=status,
        operation_key=key,
        receipt_ref=f"dispatch:{run_id}" if receipt else None,
        created_at=at,
        detail={
            "repo": "aws-e/adp",
            "pr_number": 9689,
            "action": action,
            "head_sha": head,
            "sequence": sequence,
            "active_run_id": previous_run,
            "author_run_id": PREVIOUS,
            "findings": [{"summary": REPAIR_ASK}] if action == "repair" else [],
        },
    ), run_id


def evidence(reviewer_run, head, *, at, findings=None, verdict="request-changes", complete="false", unpublished="false"):
    return SimpleNamespace(
        id=f"ev-{at.timestamp()}",
        kind="review_evidence",
        status="succeeded",
        operation_key=f"record_review:n1:cycle-1:{head}:x",
        receipt_ref="artifact:review",
        created_at=at,
        detail={
            "verdict": verdict,
            "complete_review": complete,
            "publication_outstanding": unpublished,
            "reviewed_head_sha": head,
            "cycle_input": json.dumps(
                {"reviewer_run_id": reviewer_run, "author_run_id": PREVIOUS, "findings": findings or [], "observed_at": at.isoformat()}
            ),
        },
    )


def live_rows():
    """The 2026-11-06 story: one review, three repairs, every verdict blocked by the same check."""
    d1, r1 = dispatch(1, "review", HEAD1, PREVIOUS, at=T0)
    d2, r2 = dispatch(2, "repair", HEAD2, r1, at=T0 + timedelta(minutes=29))
    d3, r3 = dispatch(3, "repair", HEAD2, r2, at=T0 + timedelta(minutes=35))
    d4, r4 = dispatch(4, "repair", HEAD3, r3, at=T0 + timedelta(minutes=49))
    rows = [
        d1,
        evidence(r1, HEAD2, at=T0 + timedelta(minutes=28), findings=[ci_finding(HEAD2)]),
        d2,
        evidence(r2, HEAD2, at=T0 + timedelta(minutes=34), findings=[ci_finding(HEAD2)]),
        d3,
        evidence(r3, HEAD3, at=T0 + timedelta(minutes=48), findings=[ci_finding(HEAD3)]),
        d4,
        evidence(r4, HEAD3, at=T0 + timedelta(minutes=56), findings=[ci_finding(HEAD3)]),
    ]
    return rows, [r1, r2, r3, r4]


def test_every_attempt_names_its_verdict_head_and_failing_check():  # AC-01
    rows, runs = live_rows()
    history = review_history(rows, run_status={run: "failed" for run in runs})

    assert history.pull_request == "aws-e/adp#9689" and history.truncated is False
    assert [(a.sequence, a.action, a.head_sha[:8], a.run_id) for a in history.attempts] == [
        (1, "review", "07ebe390", runs[0]),
        (2, "repair", "1732553d", runs[1]),
        (3, "repair", "1732553d", runs[2]),
        (4, "repair", "756e1489", runs[3]),
    ]
    assert all(a.verdict == "request-changes" and a.failing_checks == ["DevLake POC / verify"] and a.run_status == "failed" for a in history.attempts)
    assert history.attempts[0].outcome == "Reviewer posted 'request-changes' on head 1732553d: required check DevLake POC / verify failed."
    assert history.attempts[3].reviewed_head_sha == HEAD3
    assert history.attempts[1].asked_to_fix == [REPAIR_ASK]
    assert history.summary == (
        "4 attempts on aws-e/adp#9689: 1 review, 3 repairs. Every attempt ended with 'request-changes' because required check "
        "DevLake POC / verify failed (heads 1732553d, 756e1489)."
    )


def test_orphan_verdicts_are_not_attributed_and_silent_failures_are_named():  # AC-02
    d1, r1 = dispatch(1, "review", HEAD1, PREVIOUS, at=T0)
    d2, r2 = dispatch(2, "repair", HEAD1, r1, at=T0 + timedelta(minutes=10))
    stray = evidence("not-a-dispatched-run", HEAD1, at=T0 + timedelta(minutes=5), findings=[ci_finding(HEAD1)])
    history = review_history([d1, stray, d2], run_status={r1: "failed", r2: "complete"})

    assert [a.verdict for a in history.attempts] == [None, None]
    assert history.attempts[0].outcome == "The worker exited failed without recording a verdict."
    assert history.attempts[1].outcome == "The worker finished without recording a verdict."
    assert history.summary == "2 attempts on aws-e/adp#9689: 1 review, 1 repair. No review verdict was recorded for any attempt."


def test_open_defects_unpublished_verdicts_and_completed_reviews_read_differently():
    d1, r1 = dispatch(1, "review", HEAD1, PREVIOUS, at=T0)
    d2, r2 = dispatch(2, "repair", HEAD1, r1, at=T0 + timedelta(minutes=10))
    d3, r3 = dispatch(3, "review", HEAD2, r2, at=T0 + timedelta(minutes=20))
    defect = {"disposition": "open", "severity": "blocking", "finding_id": "f1", "stage": "functional", "summary": "Toggle ignores tenant scope"}
    rows = [
        d1,
        evidence(r1, HEAD1, at=T0 + timedelta(minutes=5), findings=[defect]),
        d2,
        evidence(r2, HEAD2, at=T0 + timedelta(minutes=15), unpublished="true"),
        d3,
        evidence(r3, HEAD2, at=T0 + timedelta(minutes=25), verdict="approve", complete="true"),
    ]
    history = review_history(rows)

    assert history.attempts[0].outcome == "Reviewer posted 'request-changes' on head 07ebe390: 1 open finding: Toggle ignores tenant scope."
    assert history.attempts[0].findings == ["Toggle ignores tenant scope"] and history.attempts[0].failing_checks == []
    assert history.attempts[1].outcome == "The reviewer reached 'request-changes' on head 1732553d but could not publish it."
    assert history.attempts[2].outcome == "Review of head 1732553d completed with 'approve'." and history.attempts[2].complete_review
    assert history.summary.endswith("Latest: Review of head 1732553d completed with 'approve'.")


def test_retired_unstarted_dispatches_still_count_and_say_so():
    d1, r1 = dispatch(1, "review", HEAD1, PREVIOUS, at=T0, status="failed", receipt=False)
    d1.receipt_ref = "unstarted-review:" + d1.id  # the retirement marker `unstarted_review.PREFIX + action.id`
    from src.orchestration import unstarted_review

    d1.receipt_ref = unstarted_review.PREFIX + d1.id
    history = review_history([d1])
    assert history.attempts[0].outcome.startswith("Retired before it started")
    assert history.attempts[0].run_id == r1


def test_history_is_bounded_and_marks_truncation():  # AC-04
    rows = []
    previous = PREVIOUS
    for index in range(MAX_ROWS + 5):
        row, previous = dispatch(index + 1, "repair", HEAD1, previous, at=T0 + timedelta(seconds=index))
        rows.append(row)
    history = review_history(rows)
    assert history.truncated is True and len(history.attempts) == MAX_ROWS
    assert review_history([], run_status={}) is None
    assert review_history([evidence("r", HEAD1, at=T0)]) is None


def test_unblock_option_observation_repeats_the_recorded_evidence():  # AC-03
    summary = (
        "4 attempts on aws-e/adp#9689: 1 review, 3 repairs. Every attempt ended with 'request-changes' because required check "
        "DevLake POC / verify failed (heads 1732553d, 756e1489). The allowed attempts are used up."
    )
    progress = DeliveryProgress(
        stage="repairing",
        actor="orchestration-owner",
        detail=summary,
        blocker="attempts_exhausted",
        blockers=["attempts_exhausted"],
        automation="blocked",
    )
    options = unblock_options(
        flow_id="f1",
        node_id="n1",
        kind="story",
        state="running",
        display_state="stalled",
        stalled=False,
        progress=progress,
        bound_pull_request={"repo": "aws-e/adp", "pr_number": 9689, "head_sha": HEAD3, "role": "implementation", "state": "active"},
        execution_paused=False,
    )
    assert next(o for o in options if o.code == "review_recovery").why == summary
    raw = progress.model_copy(update={"detail": "continuation_attempts_exhausted"})
    options = unblock_options(
        flow_id="f1",
        node_id="n1",
        kind="story",
        state="running",
        display_state="stalled",
        stalled=False,
        progress=raw,
        bound_pull_request=None,
        execution_paused=False,
    )
    assert next(o for o in options if o.code == "review_recovery").why.startswith("The review and repair cycle used up")
