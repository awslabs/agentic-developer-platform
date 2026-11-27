"""Delivery retries preserve completed work and release local worker resources."""
from contextlib import nullcontext
import json
import sys
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from lib.agent_process import run_agent as real_run_agent


@pytest.fixture
def worker(monkeypatch):
    import entrypoint as entry
    from lib import agent_process, gitlab_checkout, gitlab_flow_delivery, gitlab_result, run_identity, status_gateway_client, task_board_reporter
    envelope = dict(message_id="run-a", arrived_at="now", tenant_id="tenant", persona="agent-codex-developer",
                    correlation={"root_human_id": "human"}, source_ref={"repo": "tenant/product/repo", "issue": 3})
    identity, heartbeat = Mock(), Mock()
    monkeypatch.setattr(entry, "_protected_worker", lambda: True)
    monkeypatch.setattr(run_identity, "bootstrap_run_identity", lambda _: identity)
    monkeypatch.setattr(gitlab_flow_delivery, "prepare", Mock(return_value={"cycle": None}))
    finish = Mock(return_value="MR recorded")
    monkeypatch.setattr(gitlab_flow_delivery, "finish", finish)
    session = Mock(return_value={"instance": "https://gitlab.example.test"})
    monkeypatch.setattr(status_gateway_client, "post_self", session)
    monkeypatch.setattr(gitlab_checkout, "prepare", lambda *args: {
        "ADP_REPOSITORY_PROVIDER": "gitlab", "ADP_GITLAB_INSTANCE": "https://gitlab.example.test",
        "ADP_GITLAB_PROJECT_ID": "5", "ADP_GITLAB_TOKEN_FILE": "/fixture", "TARGET_REPO": "tenant/product/repo", "ISSUE_NUMBER": "3"})
    for name in ("_stage_personas_and_skills", "_record_session_id", "_stop_sigv4_proxy", "_teardown_agent_control"):
        monkeypatch.setattr(entry, name, Mock())
    monkeypatch.setattr(entry, "_setup_agent_control", lambda *a: True)
    monkeypatch.setattr(entry, "_start_sigv4_proxy", lambda *a: object())
    monkeypatch.setattr(entry, "_read_result_metadata", lambda: {})
    monkeypatch.setattr(entry, "_read_run_reports", lambda: ("", ""))
    monkeypatch.setattr(entry, "_upload_transcript_to_s3", lambda *a: None)
    monkeypatch.setattr(entry, "_resolve_abort_outcome", lambda *a: None)
    monkeypatch.setattr(entry, "worker_command", lambda *a, **k: ["fixture-worker"])
    monkeypatch.setattr(task_board_reporter, "TaskBoardReporter", lambda *a: nullcontext())
    monkeypatch.setattr(gitlab_result, "published_result", lambda *a: "https://gitlab.example.test/tenant/product/repo/-/merge_requests/9")
    agent = Mock(return_value=SimpleNamespace(returncode=0, stdout="", stderr=""))
    monkeypatch.setattr(agent_process, "run_agent", agent)
    monkeypatch.setattr(entry, "resume_pr_handoff", Mock(return_value=False))
    monkeypatch.setattr(entry.run_report, "enabled", lambda: True)
    for name in ("begin_delivery", "report_block", "spool_undelivered_failure", "terminal"):
        monkeypatch.setattr(entry.run_report, name, Mock())
    monkeypatch.setattr(entry, "update_invocation_status", Mock(return_value=True))
    monkeypatch.setattr(entry, "_delete_message", Mock())
    return SimpleNamespace(entry=entry, envelope=envelope, identity=identity, heartbeat=heartbeat, agent=agent, session=session, finish=finish)


def run(worker):
    return worker.entry._run_gitlab_developer(worker.envelope, "queue", "region", "receipt", worker.heartbeat)


def test_completed_report_replay_never_clones_or_launches_agent(worker, monkeypatch):
    worker.entry.resume_pr_handoff.return_value = True
    monkeypatch.setattr(worker.entry.run_report, "request", lambda: {"terminal_receipt": {"outcome": "complete"}})
    assert run(worker) == 0
    worker.session.assert_not_called()
    worker.agent.assert_not_called()
    worker.entry._delete_message.assert_called_once()
    worker.identity.close.assert_called_once()
    worker.heartbeat.stop.assert_called_once()


def test_gitlab_queue_context_reaches_the_real_agent_environment(worker):
    fixture = {"channel": "gitlab", "product_id": "product-a", "project_id": "project-a",
        "model_requested": "gpt6-luna", "model_resolved": "openai.gpt-6-luna",
        "source_ref": {"repo": "tenant/product/repo", "issue": 3, "provider_repository_id": 5},
        "payload": {"provider": "gitlab", "source": {"instance": "https://gitlab.example.test", "project_id": 5}},
        "repository_context": {"schema_version": 1, "status": "resolved",
            "source": {"provider": "gitlab", "instance": "https://gitlab.example.test", "repository_id": 5,
                       "repository": "tenant/product/repo", "issue": 3},
            "product": {"id": "product-a", "name": "Product"}, "project": {"id": "project-a", "name": "Project"}}}
    worker.envelope.update(fixture)
    assert run(worker) == 0
    actual = worker.agent.call_args.kwargs["env"]["ADP_REPOSITORY_CONTEXT"]
    assert json.loads(actual) == fixture["repository_context"]
    assert worker.agent.call_args.kwargs["env"]["ADP_MODEL_REQUESTED"] == "gpt6-luna"
    assert worker.agent.call_args.kwargs["env"]["ADP_MODEL_RESOLVED"] == "openai.gpt-6-luna"


def test_unknown_handoff_outcome_preserves_queue_and_durable_work(worker):
    worker.finish.side_effect = RuntimeError("delivery acknowledgement unavailable")
    assert run(worker) == worker.entry.AGENT_EXIT_RETRYABLE
    worker.entry._delete_message.assert_not_called()
    worker.entry.run_report.terminal.assert_not_called()
    assert all(call.args[2] == "in_progress" for call in worker.entry.update_invocation_status.call_args_list)
    worker.identity.close.assert_called_once()
    worker.heartbeat.stop.assert_called_once()
    worker.entry._stop_sigv4_proxy.assert_called_once()


def test_failed_agent_reports_failure_before_queue_ack(worker):
    worker.agent.return_value.returncode = 1
    assert run(worker) == 1
    worker.finish.assert_not_called()
    worker.entry.run_report.spool_undelivered_failure.assert_called_once()
    worker.entry.run_report.terminal.assert_called_once_with("failed", failure={"category": "unknown", "exit_code": 1})
    worker.entry._delete_message.assert_called_once()
    worker.identity.close.assert_called_once()


def test_reviewer_result_survives_real_subprocess_handoff(worker, monkeypatch, tmp_path):
    from lib import agent_process

    worker.envelope["persona"] = "agent-codex-reviewer"
    worker.envelope["source_ref"]["pr"] = 9
    monkeypatch.setattr(worker.entry, "WORK_DIR", str(tmp_path))
    monkeypatch.setattr(agent_process, "run_agent", real_run_agent)
    monkeypatch.setattr(worker.entry, "worker_command", lambda *a, **k: [
        sys.executable, "-c",
        "import json,sys; request=json.load(sys.stdin); "
        "print(json.dumps({'status':'engine_reviewed','run':request['message_id']}))",
    ])

    def finish(envelope, context, *, output, **kwargs):
        # The real supervisor returns stdout only when it owns the pipe.
        # Losing it previously discarded a successful independent review.
        assert json.loads(output) == {"status": "engine_reviewed", "run": "run-a"}
        return "Review evidence recorded"

    worker.finish.side_effect = finish
    assert run(worker) == 0
    worker.finish.assert_called_once()
    worker.entry._delete_message.assert_called_once()


def test_aidlc_runs_host_with_claude_gateway_and_uses_native_planning_result(worker, monkeypatch):
    from pathlib import Path
    from lib import gitlab_aidlc, gitlab_flow_delivery
    worker.envelope['persona'] = 'aidlc'
    monkeypatch.setattr(gitlab_flow_delivery, 'prepare', lambda _: None)
    def agent(command, **kwargs):
        assert command == ['node', '/app/dist/gitlab-aidlc-entry.js']
        env = kwargs['env']
        assert env['CLAUDE_CODE_USE_BEDROCK'] == '1'
        assert env['CLAUDE_CODE_SKIP_BEDROCK_AUTH'] == '1'
        assert env['ANTHROPIC_BEDROCK_BASE_URL'].startswith('http://127.0.0.1:')
        assert json.loads(kwargs['input']) == {'prompt': 'Plan'}
        Path(env['ADP_AIDLC_STAGE_OUTPUT']).write_text('{"report":"Plan"}')
        return SimpleNamespace(returncode=0)
    worker.agent.side_effect = agent
    def planning(workspace, env, generate):
        assert generate('Plan') == {'report': 'Plan'}
        return 'https://gitlab.example.test/group/planning/-/issues/3#note_1'
    monkeypatch.setattr(gitlab_aidlc, 'run', planning)
    assert run(worker) == 0
    worker.finish.assert_not_called()
    worker.agent.assert_called_once()
    assert '#note_1' in worker.entry.update_invocation_status.call_args.kwargs['summary']


@pytest.mark.parametrize("persona", [
    "agent-codex-developer", "agent-codex-architect", "agent-codex-reviewer",
    "agent-codex-product", "agent-codex-intent-refinement", "agent-codex-pm",
    "agent-codex-operations",
])
@pytest.mark.parametrize("requested", [None, "gpt6-luna"])
def test_gitlab_codex_launch_preserves_dispatch_model(worker, monkeypatch, persona, requested):
    import os
    from lib import gitlab_checkout

    inherited = {
        "ADP_MODEL_RESOLVED": "openai.gpt-6-astra",
        "ADP_MODEL_REQUESTED": "gpt6-astra",
        "ANTHROPIC_MODEL": "global.anthropic.claude-sonnet-5",
        "CODEX_DEVELOPER_MODEL": "openai.gpt-6-sol",
        "CODEX_REVIEWER_MODEL": "openai.gpt-6-sol",
        "CODEX_ARCHITECT_MODEL": "openai.gpt-6-sol",
    }
    for name, value in inherited.items():
        monkeypatch.setenv(name, value)
    prepare = gitlab_checkout.prepare
    monkeypatch.setattr(gitlab_checkout, "prepare", lambda *args: {**prepare(*args), **inherited})
    worker.envelope.update(persona=persona, model_resolved="openai.gpt-6-luna")
    if requested is not None:
        worker.envelope["model_requested"] = requested

    assert run(worker) == 0
    launched = worker.agent.call_args.kwargs["env"]
    assert launched["ADP_MODEL_RESOLVED"] == "openai.gpt-6-luna"
    assert launched["ANTHROPIC_MODEL"] == "openai.gpt-6-luna"
    assert launched.get("ADP_MODEL_REQUESTED") == requested
    for name in ("CODEX_DEVELOPER_MODEL", "CODEX_REVIEWER_MODEL", "CODEX_ARCHITECT_MODEL"):
        assert launched[name] == inherited[name]
    # The selected model belongs to this child, not to a later run or the host.
    assert {name: os.environ.get(name) for name in inherited} == inherited


def test_gitlab_without_assignment_does_not_reuse_prior_model_hints(worker, monkeypatch):
    from lib import gitlab_checkout

    prepare = gitlab_checkout.prepare
    monkeypatch.setattr(gitlab_checkout, "prepare", lambda *args: {
        **prepare(*args), "ADP_MODEL_RESOLVED": "openai.gpt-6-astra",
        "ADP_MODEL_REQUESTED": "gpt6-astra", "ANTHROPIC_MODEL": "deployment-default",
        "CODEX_DEVELOPER_MODEL": "openai.gpt-6-sol",
    })
    assert run(worker) == 0
    launched = worker.agent.call_args.kwargs["env"]
    assert "ADP_MODEL_RESOLVED" not in launched
    assert "ADP_MODEL_REQUESTED" not in launched
    assert launched["ANTHROPIC_MODEL"] == "deployment-default"
    assert launched["CODEX_DEVELOPER_MODEL"] == "openai.gpt-6-sol"


def test_gitlab_aidlc_stages_inherit_the_dispatch_model(worker, monkeypatch):
    import os
    from pathlib import Path
    from lib import gitlab_aidlc, gitlab_checkout, gitlab_flow_delivery

    selected = "global.anthropic.claude-opus-5-5"
    worker.envelope.update(persona="aidlc", model_resolved=selected, model_requested="opus")
    monkeypatch.setenv("ANTHROPIC_MODEL", "global.anthropic.claude-sonnet-5")
    prepare = gitlab_checkout.prepare
    monkeypatch.setattr(gitlab_checkout, "prepare", lambda *args: {
        **prepare(*args), "ANTHROPIC_MODEL": os.environ["ANTHROPIC_MODEL"],
    })
    monkeypatch.setattr(gitlab_flow_delivery, "prepare", lambda _: None)
    monkeypatch.setattr(gitlab_aidlc, "broker", Mock())

    def agent(command, **kwargs):
        assert command == ["node", "/app/dist/gitlab-aidlc-entry.js"]
        env = kwargs["env"]
        assert env["ANTHROPIC_MODEL"] == selected
        assert env["ADP_MODEL_RESOLVED"] == selected
        assert env["ADP_MODEL_REQUESTED"] == "opus"
        Path(env["ADP_AIDLC_STAGE_OUTPUT"]).write_text('{"report":"Plan"}')
        return SimpleNamespace(returncode=0)

    worker.agent.side_effect = agent

    def planning(workspace, env, generate):
        assert generate("Plan") == {"report": "Plan"}
        assert generate("Revise") == {"report": "Plan"}
        return "https://gitlab.example.test/group/planning/-/issues/3#note_1"

    monkeypatch.setattr(gitlab_aidlc, "run", planning)
    assert run(worker) == 0
    assert worker.agent.call_count == 2
    assert os.environ["ANTHROPIC_MODEL"] == "global.anthropic.claude-sonnet-5"
