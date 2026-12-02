"""Real git persistence and lifecycle; model and provider boundaries isolated."""

import copy
from datetime import datetime, timedelta, timezone
import json
import os
import subprocess
from unittest.mock import Mock
import pytest
from lib import gitlab_aidlc as host


@pytest.fixture
def flow(tmp_path, monkeypatch):
    remote, work = tmp_path / "remote.git", tmp_path / "work"
    subprocess.run(["git", "init", "--bare", str(remote)], check=True, capture_output=True)
    subprocess.run(["git", "clone", str(remote), str(work)], check=True, capture_output=True)
    env = {**os.environ, "ISSUE_NUMBER": "7", "ADP_TENANT_ID": "tenant"}
    for args in [("config", "user.name", "Test"), ("config", "user.email", "test@example.test")]:
        host.git(work, env, *args)
    (work / "README.md").write_text("Sample service")
    for args in [
        ("add", "."),
        ("commit", "-m", "initial"),
        ("checkout", "-b", "agent/aidlc-issue-7"),
        ("push", "-u", "origin", "HEAD"),
    ]:
        host.git(work, env, *args)
    context = {
        "instance": "https://gitlab.example",
        "repository": "group/planning",
        "repository_id": 1,
        "product_id": "product",
        "project_id": "project",
        "issue": {
            "iid": 7,
            "title": "Add feature",
            "description": "Useful change",
            "state": "opened",
        },
        "trigger": None,
        "repositories": [
            {"repository": "group/one", "project_id": 2, "instance": "https://gitlab.example"},
            {"repository": "group/two", "project_id": 3, "instance": "https://gitlab.example"},
        ],
    }
    profile = {
        "repository_context": {
            "status": "resolved",
            "product": {"id": "product"},
            "project": {"id": "project"},
        },
        "project_budget": {"accounting_status": "current", "available_usd": "25"},
    }
    publications, calls = {}, []

    def broker(operation, **kwargs):
        calls.append((operation, kwargs))
        if operation == "context":
            return copy.deepcopy(context)
        if operation == "publish":
            publications.setdefault(
                kwargs["key"],
                {"number": len(publications) + 10, "url": "https://gitlab.example/issue"},
            )
            return publications[kwargs["key"]]
        return {"url": "https://gitlab.example/note"}

    monkeypatch.setattr(host, "broker", broker)
    monkeypatch.setattr(host, "profile_context", lambda: profile)
    monkeypatch.setattr(
        host.flow_authoring, "preview_document", Mock(return_value={"plan_hash": "hash"})
    )
    register = Mock(return_value={"flow_id": "flow", "plan_version": 1})
    monkeypatch.setattr(host.engine_registration, "register_loop_proposal", register)
    stories = [
        {
            "key": "api",
            "repository": "group/one",
            "title": "API",
            "description": "Implement and test API",
            "depends_on": [],
        },
        {
            "key": "ui",
            "repository": "group/two",
            "title": "UI",
            "description": "Use API and test UI",
            "depends_on": ["api"],
        },
    ]
    generate = Mock(
        return_value={
            "report": "Reviewed scope",
            "questions": [],
            "stories": stories,
            "execution_bounds": {
                "max_spend_usd": "25",
                "expires_at": (datetime.now(timezone.utc) + timedelta(days=3)).isoformat(),
            },
        }
    )
    return (
        work,
        env,
        context,
        generate,
        work / "aidlc/spaces/issue-7/gitlab-state.json",
        calls,
        register,
        profile,
    )


def advance(flow):
    work, env, context, generate, path, *_ = flow
    if path.exists():
        state = json.loads(path.read_text())
        context["trigger"] = {
            "id": 100,
            "body": f"@agent-aidlc approve {state['stage']} {host.digest(state)}",
        }
    return host.run(work, env, generate)


def test_multi_repository_lifecycle_registers_only_final_review(flow):
    work, env, context, generate, path, calls, register, profile = flow
    for stage in host.STAGES:
        advance(flow)
        assert json.loads(path.read_text())["stage"] == stage
        register.assert_not_called()
    state = json.loads(path.read_text())
    document = state["proposal"]
    host.flow_authoring.check(document)
    assert {n["repository_identity"] for n in document["nodes"] if n["kind"] == "story"} == {
        "group/one",
        "group/two",
    }
    assert document["proposed_execution_policy"]["limits"]["max_spend_usd"] == "25"
    assert (
        document["proposed_execution_policy"]["expires_at"]
        == generate.return_value["execution_bounds"]["expires_at"]
    )
    evaluation = next(node for node in document["nodes"] if node["kind"] == "eval")
    assert evaluation["issue_ref"] == str(state["publications"]["eval"]["number"])
    assert evaluation["repository_identity"] == "group/planning"
    assert evaluation["provider_repository_id"] == 1
    assert evaluation["repository_connection"] == {
        "provider": "gitlab",
        "instance": "https://gitlab.example",
        "project_id": 1,
    }
    assert document["proposed_execution_policy"]["repository_ids"] == [
        "group/one",
        "group/planning",
        "group/two",
    ]
    assert document["origin_ref"]["project_id"] == 1
    assert [
        args["project_id"] for op, args in calls if op == "publish" and "project_id" in args
    ] == [2, 3]
    advance(flow)
    advance(flow)
    assert register.call_count == 2 and generate.call_count == 3
    assert json.loads(path.read_text()) == state
    assert host.git(work, env, "rev-parse", "HEAD") == host.git(
        work, env, "rev-parse", "origin/agent/aidlc-issue-7"
    )


@pytest.mark.parametrize(
    "body",
    [
        "@agent-aidlc",
        "@agent-aidlc approve intent-capture stale",
        "> @agent-aidlc approve intent-capture {digest}",
    ],
)
def test_unmatched_trigger_does_not_advance(flow, body):
    advance(flow)
    work, env, context, generate, path, *_ = flow
    state = json.loads(path.read_text())
    context["trigger"] = {"id": 1, "body": body.format(digest=host.digest(state))}
    host.run(work, env, generate)
    assert generate.call_count == 1 and json.loads(path.read_text()) == state


def test_questions_require_revision_with_answers(flow):
    work, env, context, generate, path, *_ = flow
    generate.return_value["questions"] = ["Which repository owns the API?"]
    advance(flow)
    advance(flow)
    assert generate.call_count == 1
    state = json.loads(path.read_text())
    context["trigger"] = {
        "id": 3,
        "body": f"@agent-aidlc revise intent-capture {host.digest(state)} group/one owns it",
    }
    generate.return_value["questions"] = []
    host.run(work, env, generate)
    assert generate.call_count == 2
    assert json.loads(path.read_text())["stage"] == "intent-capture"
    assert "group/one owns it" in generate.call_args.args[0]


def test_registration_failure_preserves_exact_reviewed_proposal(flow):
    for _ in host.STAGES:
        advance(flow)
    register, path = flow[-2], flow[4]
    before = path.read_bytes()
    register.side_effect = RuntimeError("temporarily unavailable")
    with pytest.raises(RuntimeError):
        advance(flow)
    assert path.read_bytes() == before
    register.side_effect = None
    advance(flow)
    assert register.call_count == 2 and flow[3].call_count == 3


def test_revoked_target_prevents_publication(flow):
    for _ in range(3):
        advance(flow)
    flow[2]["repositories"].pop()
    with pytest.raises(ValueError, match="outside"):
        advance(flow)
    assert not any(op == "publish" for op, _ in flow[5])


def test_budget_change_before_registration_does_not_widen_approved_plan(flow):
    for _ in host.STAGES:
        advance(flow)
    flow[-1]["project_budget"]["available_usd"] = "2"
    with pytest.raises(ValueError, match="headroom"):
        advance(flow)
    flow[-2].assert_not_called()


def test_cyclic_dependencies_are_rejected(flow):
    value = copy.deepcopy(flow[3].return_value)
    value["stories"][0]["depends_on"] = ["ui"]
    with pytest.raises(ValueError, match="cycle"):
        host.validate_stage(value, "delivery-planning", {"group/one", "group/two"})


def test_repository_symlink_cannot_redirect_artifacts(flow, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (flow[0] / "aidlc").symlink_to(outside, target_is_directory=True)
    with pytest.raises(RuntimeError, match="symlink"):
        advance(flow)
    assert list(outside.iterdir()) == []


@pytest.mark.parametrize("available", ["600", None])
def test_reviewed_limits_survive_larger_or_uncapped_project_headroom(flow, available):
    flow[-1]["project_budget"]["available_usd"] = available
    original = copy.deepcopy(flow[3].return_value["execution_bounds"])
    for _ in host.STAGES:
        advance(flow)
    state = json.loads(flow[4].read_text())
    policy = state["proposal"]["proposed_execution_policy"]
    assert policy["limits"]["max_spend_usd"] == original["max_spend_usd"] == "25"
    assert policy["expires_at"] == original["expires_at"]
    assert all(
        "USD 25" in args["description"] and original["expires_at"] in args["description"]
        for op, args in flow[5]
        if op == "note" and args["key"].startswith("gate:")
    )


@pytest.mark.parametrize("field", ["max_spend_usd", "expires_at"])
def test_model_cannot_change_bounds_between_approved_stages(flow, field):
    advance(flow)
    before = flow[4].read_bytes()
    flow[3].return_value["execution_bounds"][field] = (
        "600"
        if field == "max_spend_usd"
        else (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    )
    with pytest.raises(ValueError, match="changed reviewed"):
        advance(flow)
    assert flow[4].read_bytes() == before
    assert not any(op == "publish" for op, _ in flow[5])


def test_explicit_revision_proposes_new_bounds_for_fresh_review(flow):
    advance(flow)
    state = json.loads(flow[4].read_text())
    old_digest = host.digest(state)
    flow[2]["trigger"] = {
        "id": 101,
        "body": f"@agent-aidlc revise intent-capture {old_digest} Reduce cap to USD 10",
    }
    flow[3].return_value["execution_bounds"]["max_spend_usd"] = "10"
    host.run(flow[0], flow[1], flow[3])
    revised = json.loads(flow[4].read_text())
    assert revised["stage"] == "intent-capture"
    assert revised["execution_bounds"]["max_spend_usd"] == "10"
    assert revised["previous_stage"] == state
    assert host.digest(revised) != old_digest
    assert not any(op == "publish" for op, _ in flow[5])
    # Approval of the superseded artifact cannot advance the revised one.
    flow[2]["trigger"]["body"] = f"@agent-aidlc approve intent-capture {old_digest}"
    host.run(flow[0], flow[1], flow[3])
    assert json.loads(flow[4].read_text()) == revised
    advance(flow)
    assert json.loads(flow[4].read_text())["execution_bounds"] == revised["execution_bounds"]


def test_shrinking_headroom_before_publication_preserves_approved_work(flow):
    for _ in range(3):
        advance(flow)
    before = flow[4].read_bytes()
    flow[-1]["project_budget"]["available_usd"] = "2"
    with pytest.raises(ValueError, match="headroom"):
        advance(flow)
    assert flow[4].read_bytes() == before
    assert not any(op == "publish" for op, _ in flow[5])
    flow[-2].assert_not_called()


@pytest.mark.parametrize("stage_count", [3, 4])
def test_expired_review_cannot_publish_register_or_renew(flow, monkeypatch, stage_count):
    for _ in range(stage_count):
        advance(flow)
    before = flow[4].read_bytes()
    expires = datetime.fromisoformat(flow[3].return_value["execution_bounds"]["expires_at"])

    class ExpiredClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return expires + timedelta(seconds=1)

    monkeypatch.setattr(host, "datetime", ExpiredClock)
    writes = len([op for op, _ in flow[5] if op in {"publish", "link"}])
    with pytest.raises(ValueError, match="expired.*revise"):
        advance(flow)
    assert flow[4].read_bytes() == before
    assert len([op for op, _ in flow[5] if op in {"publish", "link"}]) == writes
    flow[-2].assert_not_called()


@pytest.mark.parametrize(
    "bounds",
    [
        None,
        {"max_spend_usd": "NaN", "expires_at": "2026-11-28T00:00:00Z"},
        {"max_spend_usd": "Infinity", "expires_at": "2026-11-28T00:00:00Z"},
        {"max_spend_usd": "0", "expires_at": "2026-11-28T00:00:00Z"},
        {"max_spend_usd": True, "expires_at": "2026-11-28T00:00:00Z"},
        {"max_spend_usd": "25", "expires_at": "not-a-date"},
        {"max_spend_usd": "25", "expires_at": "2099-01-01T00:00:00Z"},
        {"max_spend_usd": "25", "expires_at": "2026-11-28T00:00:00"},
        {"max_spend_usd": "25", "expires_at": "2026-11-28T00:00:00+01:00"},
    ],
)
def test_invalid_structured_bounds_cannot_be_saved_as_approvable(flow, bounds):
    flow[3].return_value["execution_bounds"] = bounds
    with pytest.raises(ValueError):
        advance(flow)
    assert not flow[4].exists()
    assert not any(op == "publish" for op, _ in flow[5])


def test_unknown_bounds_require_answered_revision(flow):
    flow[3].return_value.update(
        execution_bounds=None, questions=["What spend cap and expiry should apply?"]
    )
    advance(flow)
    advance(flow)
    assert flow[3].call_count == 1
    notes = [args["description"] for op, args in flow[5] if op == "note"]
    assert all("Approve this exact artifact" not in text for text in notes)


@pytest.mark.parametrize("stage_count", [1, 4])
def test_legacy_artifact_requires_revision_and_retains_committed_work(flow, stage_count):
    for _ in range(stage_count):
        advance(flow)
    state = json.loads(flow[4].read_text())
    legacy_plan = state["approved_plan"] if stage_count == 4 else state
    legacy_plan.pop("execution_bounds")
    host.persist(flow[0], flow[1], state)
    before = flow[4].read_bytes()
    with pytest.raises(ValueError, match="Committed work is retained; use @agent-aidlc revise"):
        advance(flow)
    assert flow[4].read_bytes() == before
    flow[-2].assert_not_called()
    flow[2]["trigger"] = {"id": 102, "body": "@agent-aidlc"}
    host.run(flow[0], flow[1], flow[3])
    note = flow[5][-1][1]["description"]
    assert "Approve this exact artifact" not in note
    assert f"@agent-aidlc revise {state['stage']} {host.digest(state)}" in note
    flow[2]["trigger"]["body"] = (
        f"@agent-aidlc revise {state['stage']} {host.digest(state)} Use USD25 and the three-day expiry"
    )
    host.run(flow[0], flow[1], flow[3])
    revised = json.loads(flow[4].read_text())
    assert revised["previous_stage"] == state
    assert revised["execution_bounds"] == flow[3].return_value["execution_bounds"]
    flow[-2].assert_not_called()


def test_evaluation_publication_reuses_issue_after_preview_failure(flow):
    for _ in range(3):
        advance(flow)
    before = flow[4].read_bytes()
    approved_commit = host.git(flow[0], flow[1], "rev-parse", "HEAD")
    host.flow_authoring.preview_document.side_effect = RuntimeError("preview unavailable")
    with pytest.raises(RuntimeError, match="preview unavailable"):
        advance(flow)
    assert flow[4].read_bytes() == before
    # An unrelated commit on the planning branch must not change the evaluation
    # publication body or require a second issue for the same reviewed artifact.
    (flow[0] / "README.md").write_text("Unrelated planning repository note")
    host.git(flow[0], flow[1], "add", "README.md")
    host.git(flow[0], flow[1], "commit", "-m", "Unrelated note")
    host.flow_authoring.preview_document.side_effect = None
    advance(flow)
    requests = [args for op, args in flow[5] if op == "publish" and args["key"].endswith(":eval")]
    assert len(requests) == 2 and requests[0] == requests[1]
    assert (
        f"/-/blob/{approved_commit}/aidlc/spaces/issue-7/gitlab-state.json"
        in requests[0]["description"]
    )
    state = json.loads(flow[4].read_text())
    evaluation = next(node for node in state["proposal"]["nodes"] if node["kind"] == "eval")
    assert evaluation["issue_ref"] == str(state["publications"]["eval"]["number"])
    flow[-2].assert_not_called()


@pytest.mark.parametrize(
    "amount,valid",
    [("0.25", True), ("25.50", True), ("25", True), ("25x50", False), ("25\\50", False)],
)
def test_decimal_spend_validation_matches_sdk_schema(flow, amount, valid):
    bounds = {**flow[3].return_value["execution_bounds"], "max_spend_usd": amount}
    if valid:
        assert host.validate_bounds(bounds)[0] == host.Decimal(amount)
    else:
        with pytest.raises(ValueError, match="decimal"):
            host.validate_bounds(bounds)


@pytest.mark.parametrize("field", ["max_spend_usd", "expires_at", "evaluation_binding"])
def test_final_registration_refuses_unreviewed_policy_or_unbound_evaluation(flow, field):
    for _ in host.STAGES:
        advance(flow)
    state = json.loads(flow[4].read_text())
    policy = state["proposal"]["proposed_execution_policy"]
    if field == "max_spend_usd":
        policy["limits"][field] = "600"
    elif field == "expires_at":
        policy[field] = (datetime.now(timezone.utc) + timedelta(days=10)).isoformat()
    else:
        next(node for node in state["proposal"]["nodes"] if node["kind"] == "eval").pop("issue_ref")
    host.persist(flow[0], flow[1], state)
    with pytest.raises(ValueError, match="reviewed execution bounds|evaluation issue binding"):
        advance(flow)
    flow[-2].assert_not_called()
