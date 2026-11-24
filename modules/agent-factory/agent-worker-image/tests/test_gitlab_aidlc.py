"""Real git persistence and lifecycle; model and provider boundaries isolated."""

import copy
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
    generate = Mock(return_value={"report": "Reviewed scope", "questions": [], "stories": stories})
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
