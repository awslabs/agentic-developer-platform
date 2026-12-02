"""Native GitLab errors retain the same failure classification as GitHub."""
import json
import sys

import pytest

from lib.agent_process import run_agent as real_run_agent
from . import test_gitlab_flow_entrypoint as flow_entrypoint

worker = flow_entrypoint.worker
run = flow_entrypoint.run


@pytest.mark.parametrize("status,body,code,category", [
    ("402 Payment Required", {"error": "budget_exceeded", "details": {"entity_type": "project"}}, "budget_exceeded", "policy"),
    ("503 Service Unavailable", {"error": "budget_check_unavailable"}, "accounting_unavailable", "transport"),
])
def test_streamed_developer_failure_preserves_native_reason(worker, monkeypatch, tmp_path, status, body, code, category):
    from lib import agent_process

    message = "unexpected status " + status + ": " + json.dumps(body)
    diagnostic = json.dumps({"status": "agent_failed", "error": {"message": message}})
    monkeypatch.setattr(worker.entry, "WORK_DIR", str(tmp_path))
    monkeypatch.setattr(agent_process, "run_agent", real_run_agent)
    monkeypatch.setattr(worker.entry, "worker_command", lambda *a, **k: [
        sys.executable, "-c",
        "import os,pathlib,sys; "
        "pathlib.Path(os.environ['ADP_FAILURE_REPORT_FILE']).write_text(sys.argv[1]); "
        "sys.exit(1)", diagnostic,
    ])

    assert run(worker) == 1
    expected = {"version": 2, "code": code, "stage": "model_request", "category": category, "exit_code": 1}
    worker.entry.run_report.spool_undelivered_failure.assert_called_once_with(failure=expected)
    worker.entry.run_report.terminal.assert_called_once_with("failed", failure=expected)
    worker.finish.assert_not_called()
    worker.entry._delete_message.assert_called_once()
    worker.identity.close.assert_called_once()
    worker.heartbeat.stop.assert_called_once()


@pytest.mark.parametrize("diagnostic", [
    "budget_exceeded is not a native terminal envelope",
    "x" * (16 * 1024) + json.dumps({"status": "agent_failed", "error": {"message": '402 Payment Required: {"error":"budget_exceeded"}'}}),
])
def test_invalid_or_oversized_report_does_not_manufacture_policy_reason(worker, diagnostic):
    from pathlib import Path
    from types import SimpleNamespace

    def agent(command, **kwargs):
        assert kwargs["capture_output"] is False
        Path(kwargs["env"]["ADP_FAILURE_REPORT_FILE"]).write_text(diagnostic)
        return SimpleNamespace(returncode=1, stdout=None, stderr=None)

    worker.agent.side_effect = agent
    assert run(worker) == 1
    worker.entry.run_report.terminal.assert_called_once_with("failed", failure={"category": "unknown", "exit_code": 1})
    worker.finish.assert_not_called()
