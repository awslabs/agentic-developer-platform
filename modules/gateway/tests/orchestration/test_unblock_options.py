"""#9691: a node that stopped moving carries executable unblock options."""

from src.orchestration.delivery_progress import DeliveryProgress
from src.orchestration.unblock_options import BLOCK_WHY, unblock_options

FLOW = "276a50d5-2baa-4a9d-b9b9-2bb4cccbe287"
NODE = "bacd6b44-cdf0-4603-baf9-1ec26ab99108"
PR = {
    "repo": "aws-e/adp",
    "pr_number": 9689,
    "url": "https://github.com/aws-e/adp/pull/9689",
    "head_sha": "07ebe390" + "0" * 32,
    "role": "implementation",
    "state": "active",
}


def exhausted(**overrides):
    base = dict(
        stage="repairing",
        actor="orchestration-owner",
        detail="continuation_attempts_exhausted",
        blocker="attempts_exhausted",
        blockers=["attempts_exhausted"],
        next_action="Resolve review cycle condition: continuation_attempts_exhausted",
        scheduled_action="Reconcile this execution",
        next_check_at="2026-11-06T18:11:39Z",
        automation="blocked",
    )
    base.update(overrides)
    return DeliveryProgress(**base)


def by_code(options):
    return {o.code: o for o in options}


def test_exhausted_review_cycle_on_a_running_story_offers_review_recovery_and_pr_binding_and_explains_resume():
    """The 2026-11-06 case: display stalled, state running, PR bound, attempts exhausted."""
    options = unblock_options(
        flow_id=FLOW,
        node_id=NODE,
        kind="story",
        state="running",
        display_state="stalled",
        stalled=False,
        progress=exhausted(),
        bound_pull_request=PR,
        execution_paused=False,
    )
    codes = [o.code for o in options]
    assert codes[:2] == ["review_recovery", "recover_pr"], codes
    review = by_code(options)["review_recovery"]
    assert review.applicable is True and review.actor == "owner"
    assert review.why == BLOCK_WHY["attempts_exhausted"]
    assert review.cli.startswith(f"adp flow node review-recovery {NODE} --flow {FLOW} --head ")
    assert review.api.preview_path == f"/orchestration/nodes/{NODE}/review-recovery/preview"
    assert review.api.path == f"/orchestration/nodes/{NODE}/review-recovery/accept"
    assert {p.code: p.met for p in review.preconditions} == {
        "node_state_current": True,
        "pull_request_registered": True,
        "last_worker_exited": None,
        "current_head_named": None,
    }
    recover = by_code(options)["recover_pr"]
    assert recover.applicable and "recover-pr" in recover.cli and "aws-e/adp#9689" in recover.cli
    assert recover.api.path == f"/orchestration/flows/{FLOW}/nodes/{NODE}/pull-request-recovery"
    resume = by_code(options)["node_resume"]
    # Told up front, not by a 409: a running node cannot be resumed.
    assert resume.applicable is False
    assert resume.preconditions[0].met is False and "'running'" in resume.preconditions[0].detail
    # Applicable options come first; the non-applicable resume comes after them.
    assert codes.index("node_resume") > codes.index("recover_pr")


def test_a_failed_story_can_be_resumed_and_review_recovery_still_needs_a_pull_request():
    options = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="failed",
            display_state="failed",
            stalled=True,
            progress=None,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert options["node_resume"].applicable is True
    assert options["node_resume"].cli.startswith(f"adp flow node resume {NODE} --flow {FLOW} --reason ")
    assert options["review_recovery"].applicable is False
    assert any(p.code == "pull_request_registered" and p.met is False for p in options["review_recovery"].preconditions)
    assert "recover_pr" not in options  # nothing to bind without a registered PR on a plain failure


def test_budget_refusal_points_at_the_budget_increase_and_credential_gaps_at_connections():
    progress = exhausted(stage="development", blocker="budget_exhausted", blockers=["budget_exhausted"], detail="budget_exhausted")
    options = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=progress,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert options["budget_increase"].actor == "platform_admin"
    assert options["budget_increase"].api.preview_path == f"/orchestration/flows/{FLOW}/budget/preview"
    progress = exhausted(blocker="credential_unavailable", blockers=["credential_unavailable"], detail="credential_unavailable")
    options = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=progress,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert options["connect_credential"].ui == "Settings → Connections"


def test_gates_and_paused_flows_name_their_single_human_action():
    gate = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id="gate-1",
            kind="gate",
            state="awaiting_gate",
            display_state="gate",
            stalled=False,
            progress=None,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert list(gate) == ["gate_decision"] and gate["gate_decision"].cli.startswith("adp flow gate approve gate-1")
    paused = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="ready",
            display_state="ready",
            stalled=False,
            progress=None,
            bound_pull_request=None,
            execution_paused=True,
        )
    )
    assert paused["flow_resume"].ui == "Flow page → Settings → Flow execution → Resume"
    assert paused["flow_resume"].api.path == f"/orchestration/flows/{FLOW}/execution"


def test_an_unknown_block_code_still_yields_an_option_never_silence():
    progress = exhausted(
        blocker="something_new",
        blockers=["something_new"],
        detail="something_new",
        actor="orchestration-owner",
        scheduled_action=None,
        next_check_at=None,
    )
    options = unblock_options(
        flow_id=FLOW,
        node_id=NODE,
        kind="eval",
        state="running",
        display_state="stalled",
        stalled=False,
        progress=progress,
        bound_pull_request=None,
        execution_paused=False,
    )
    codes = [o.code for o in options]
    assert "report_block" in codes
    assert by_code(options)["report_block"].why == "The engine stopped on 'something_new', which has no documented owner action yet."


def test_a_healthy_node_has_no_options():
    assert (
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="running",
            stalled=False,
            progress=DeliveryProgress(stage="development", actor="engine", detail="working", automation="engine"),
            bound_pull_request=None,
            execution_paused=False,
        )
        == []
    )


def test_a_rejected_gate_can_be_resumed_while_a_waiting_gate_is_only_decided():
    rejected = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id="gate-1",
            kind="gate",
            state="rejected_at_gate",
            display_state="stalled",
            stalled=False,
            progress=None,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert rejected["node_resume"].applicable is True and "gate_decision" not in rejected
    waiting = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id="gate-1",
            kind="gate",
            state="awaiting_gate",
            display_state="gate",
            stalled=False,
            progress=None,
            bound_pull_request=None,
            execution_paused=False,
        )
    )
    assert list(waiting) == ["gate_decision"]


def test_continuation_restore_follows_the_servers_contract():
    stale = exhausted(
        blocker="execution_stale",
        blockers=["execution_stale"],
        detail="execution_stale",
        stage="continuation",
        scheduled_action=None,
        next_check_at=None,
    )
    running_story = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=stale,
            bound_pull_request=PR,
            execution_paused=False,
        )
    )["resume_continuation"]
    assert running_story.applicable is True and running_story.ui is None and running_story.cli is None
    assert running_story.api.body_fields == ["expected_attempt", "expected_plan_version", "expected_run_id", "reason"]
    ready_story = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="ready",
            display_state="stalled",
            stalled=False,
            progress=stale,
            bound_pull_request=PR,
            execution_paused=False,
        )
    )["resume_continuation"]
    assert ready_story.applicable is False
    assert any(p.code == "node_state_current_or_outer_timeout" and p.met is False and "'ready'" in p.detail for p in ready_story.preconditions)
    eval_node = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="eval",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=stale,
            bound_pull_request=None,
            execution_paused=False,
        )
    )["resume_continuation"]
    assert eval_node.applicable is False and any(p.code == "story_node" and p.met is False for p in eval_node.preconditions)
    expired = exhausted(
        blocker="report_assignment_expired",
        blockers=["report_assignment_expired"],
        detail="report_assignment_expired",
        stage="continuation",
        scheduled_action=None,
        next_check_at=None,
    )
    expired_story = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=expired,
            bound_pull_request=PR,
            execution_paused=False,
        )
    )["resume_continuation"]
    assert expired_story.applicable is False and any(p.code == "assignment_not_expired" and p.met is False for p in expired_story.preconditions)


def test_continuation_restore_needs_a_registered_pull_request():
    stale = exhausted(
        blocker="execution_stale",
        blockers=["execution_stale"],
        detail="execution_stale",
        stage="continuation",
        scheduled_action=None,
        next_check_at=None,
    )
    option = by_code(
        unblock_options(
            flow_id=FLOW,
            node_id=NODE,
            kind="story",
            state="running",
            display_state="stalled",
            stalled=False,
            progress=stale,
            bound_pull_request=None,
            execution_paused=False,
        )
    )["resume_continuation"]
    assert option.applicable is False
    assert any(p.code == "pull_request_registered" and p.met is False and "refuses a missing binding" in p.detail for p in option.preconditions)


def test_a_live_workers_budget_wait_is_the_engines_to_clear_and_the_precomputed_map_matches_the_real_overlay():
    from types import SimpleNamespace

    from src.orchestration.delivery_progress import with_runtime_budget_wait
    from src.orchestration.unblock_options import RUNTIME_WAIT_CODES, options_when_waiting
    from src.shared.model_admission import RuntimeBudgetWait

    healthy = DeliveryProgress(
        stage="awaiting_review",
        actor="reviewer",
        detail="Review is running",
        automation="engine",
        next_check_at="2026-11-06T18:30:00Z",
        scheduled_action="Reconcile this execution",
    )
    context = dict(
        flow_id=FLOW,
        node_id=NODE,
        kind="story",
        state="running",
        display_state="running",
        stalled=False,
        bound_pull_request=PR,
        execution_paused=True,
        issue_url=None,
    )
    precomputed = options_when_waiting(progress=healthy, **context)
    assert set(precomputed) == set(RUNTIME_WAIT_CODES)
    for code in RUNTIME_WAIT_CODES:
        wait = RuntimeBudgetWait(
            blocker=code, detail="Model admission is waiting", next_action="Wait for reconciliation", observed_at="2026-11-06T18:29:00Z"
        )
        activity = SimpleNamespace(runtime_budget_wait=wait, persona="agent-codex-reviewer")
        overlaid = with_runtime_budget_wait(healthy, activity)
        live = unblock_options(progress=overlaid, **context)
        # Same options, same wording, same scheduled check: the dashboard overlay can trust the map.
        assert [o.model_dump() for o in precomputed[code]] == [o.model_dump() for o in live], code
        codes = [o.code for o in live]
        assert "flow_resume" in codes and codes.count("wait_for_engine") == 1
        assert "budget_increase" not in codes and "review_recovery" not in codes
        assert "at 2026-11-06T18:30:00Z" in by_code(live)["wait_for_engine"].effect
    assert "report_block" in [o.code for o in precomputed["budget_unavailable"]]
    # No map for a node the overlay cannot apply to.
    assert options_when_waiting(progress=healthy, **{**context, "state": "ready"}) == {}
    assert options_when_waiting(progress=healthy.model_copy(update={"blocker": "attempts_exhausted"}), **context) == {}


def test_superseded_and_passed_nodes_never_carry_options_even_with_a_recorded_blocker():
    """Live 2026-11-06: fourteen superseded stories of a re-planned flow were listed as needing attention."""
    stale = exhausted(
        blocker="This story was superseded.",
        blockers=["This story was superseded."],
        detail="This story was superseded.",
        stage="superseded",
        automation="blocked",
    )
    for state in ("superseded", "passed", "waived"):
        assert (
            unblock_options(
                flow_id=FLOW,
                node_id=NODE,
                kind="story",
                state=state,
                display_state="stalled",
                stalled=True,
                progress=stale,
                bound_pull_request=PR,
                execution_paused=True,
            )
            == []
        ), state
