import json
import sys
from pathlib import Path
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).parents[1]))
from lib import run_report
from lib.task_board_reporter import TaskBoardReporter


def event():
    return {"version": 1, "invocation_id": "run", "generation": 1, "sequence": 2,
            "timestamp": "2026-10-30T10:00:00Z", "kind": "explanation",
            "payload": {"text": "- ☐ Check recovery", "progress": {"category": "plan"}}}


def test_flushes_same_live_board_on_exit_and_retries_only_unacknowledged_updates(tmp_path, monkeypatch):
    path = tmp_path / "board.json"
    send = Mock(side_effect=[run_report.RunReportError("offline"), {"recorded": True}])
    monkeypatch.setattr(run_report, "request", send)
    monkeypatch.setattr(run_report, "enabled", lambda: True)
    with TaskBoardReporter(path, "run", interval=60) as reporter:
        path.write_text(json.dumps(event()))
        reporter.publish()
    assert send.call_count == 2
    assert send.call_args.args[1]["text"] == event()["payload"]["text"]
    reporter.publish()
    assert send.call_count == 2


def test_rejects_foreign_malformed_and_non_plan_snapshots(tmp_path, monkeypatch):
    path = tmp_path / "board.json"
    send = Mock()
    monkeypatch.setattr(run_report, "request", send)
    reporter = TaskBoardReporter(path, "run")
    for value in [[], {**event(), "invocation_id": "other"}, {**event(), "payload": []}, {**event(), "kind": "terminal"}]:
        path.write_text(json.dumps(value))
        reporter.publish()
    send.assert_not_called()


def test_optional_reporting_failure_does_not_replace_the_agent_outcome(tmp_path, monkeypatch):
    path = tmp_path / "board.json"
    path.write_text(json.dumps(event()))
    monkeypatch.setattr(run_report, "enabled", lambda: True)
    monkeypatch.setattr(run_report, "request", Mock(side_effect=RuntimeError("credential provider unavailable")))
    with TaskBoardReporter(path, "run", interval=60):
        pass
