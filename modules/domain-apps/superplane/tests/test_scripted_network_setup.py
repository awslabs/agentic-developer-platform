"""Networking advances without model decisions; observations never imply readiness."""

import copy
import importlib.util
import json
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[1]


def load(name, path):
    spec = importlib.util.spec_from_file_location(name, ROOT / path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


runner = load("setup_network", "agent/skills/skypilot/scripts/setup_network.py")
progress_api = load(
    "setup_progress", "src/superplane-api/app/services/hybrid_setup_progress.py"
)


def receipt(nodes=2):
    return {
        "deployment_id": "deployment-a",
        "operation_id": "operation-a",
        "cluster_name": "capacity-a",
        "management_namespace": True,
        "operation_state": "running",
        "requests": [
            {
                "action": "launch",
                "observed": True,
                "status": "SUCCEEDED",
                "request_id": "launch-a",
            }
        ],
        "next_actions": [
            f"{stage}-{i}" for i in range(nodes) for stage in runner.STAGES
        ]
        + ["delete_cluster"]
        + [f"cleanup-node-{i}" for i in range(nodes)],
        "nodes": [
            {"name": f"node-{i}", "ready": True, "gpus": 1} for i in range(nodes)
        ],
    }


def settle(detail, action, *, observed=True):
    detail["next_actions"].remove(action)
    detail["requests"].append(
        {
            "action": action,
            "status": "SUCCEEDED",
            "observed": observed,
            "request_id": action + "-request",
        }
    )


def finish(detail):
    for action in list(detail["next_actions"]):
        if runner.ACTION.fullmatch(action):
            settle(detail, action)


class Clock:
    def __init__(self):
        self.now = 0

    def __call__(self):
        return self.now

    def sleep(self, seconds):
        self.now += seconds


def test_ready_gpu_does_not_skip_unfinished_second_node_route():
    detail = receipt()
    finish(detail)
    detail["requests"][-1]["observed"] = False
    assert runner.choose(detail)[0] == "wait"
    meta = {
        "steps": {"finalize-node-1": {"node_prepared": True}},
        "nodes": {"1": {"name": "node-1", "ready": True, "gpus": 1}},
        "pod_routes": {
            "1": {"binding": {"pod_cidr": "192.0.2.0/24"}, "request_id": "route-1"}
        },
    }
    progress = progress_api.snapshot(meta, detail["requests"], 2, routed=True)
    assert not progress["ready"]
    assert progress["nodes"][0]["phase"] == "ready"
    assert progress["nodes"][1]["phase"] == "waiting_for_gateway_pod_route"
    assert progress["nodes"][1]["pod_route_request_id"] == "route-1"
    detail["requests"][-1]["observed"] = True
    detail["setup_progress"] = progress_api.snapshot(
        meta, detail["requests"], 2, routed=True
    )
    assert runner.choose(detail)[0] == "ready"


def test_server_admitted_prefix_is_preserved_across_nodes():
    detail = receipt()
    assert runner.choose(detail) == ("submit", "wireguard-node-0")
    settle(detail, "wireguard-node-0", observed=False)
    # The other node is not a reason to jump the API's confirmed prefix.
    assert runner.choose(detail)[0] == "wait"
    detail["requests"][-1]["observed"] = True
    assert runner.choose(detail) == ("submit", "wireguard-gateway-0")


def test_runner_completes_two_nodes_with_lost_response_and_resumes(tmp_path, capsys):
    detail = receipt()
    settle(
        detail, "wireguard-node-0"
    )  # Already submitted in an earlier runner invocation.
    submissions = []
    clock = Clock()
    progress = runner.Progress(
        "workspace-a", "deployment-a", tmp_path / "progress.jsonl", 2, clock
    )
    pending_reads = 0

    def call(action=None):
        nonlocal pending_reads
        if action:
            submissions.append(action)
            settle(detail, action, observed=False)
            pending_reads = 2
            return None  # Submission reached the server, reply was lost.
        if pending_reads:
            pending_reads -= 1
            if not pending_reads:
                detail["requests"][-1]["observed"] = True
        return copy.deepcopy(detail)

    runner.run(call, progress, 100, 1, clock=clock, sleep=clock.sleep)
    progress.stream.close()
    assert (
        submissions == [f"{stage}-{i}" for i in range(2) for stage in runner.STAGES][1:]
    )
    events = [
        json.loads(line)
        for line in (tmp_path / "progress.jsonl").read_text().splitlines()
    ]
    assert events[-1]["event"] == "ready"
    assert all(row["observed"] for row in events[-1]["requests"])
    assert events == [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert (tmp_path / "progress.jsonl").stat().st_mode & 0o777 == 0o600


def test_unknown_submission_is_not_replayed(capsys):
    detail = receipt(1)
    actions = []
    clock = Clock()
    progress = runner.Progress("workspace-a", "deployment-a", None, 2, clock)

    def call(action=None):
        if action:
            actions.append(action)
            return None  # No journal appeared; do not guess that nothing happened.
        return detail

    with pytest.raises(runner.SetupError, match="outcome remains unknown"):
        runner.run(call, progress, 20, 1, clock=clock, sleep=clock.sleep)
    assert actions == ["wireguard-node-0"]
    assert '"event": "ready"' not in capsys.readouterr().out


@pytest.mark.parametrize(
    "change,reason",
    [
        ({"operation_state": "cancelled"}, "not running"),
        ({"management_namespace": False}, "management namespace"),
        ({"requests": []}, "Submit the approved launch"),
        ({"requests": [{"action": "down"}]}, "Teardown has started"),
        (
            {
                "requests": [
                    {
                        "action": "launch",
                        "status": "FAILED",
                        "request_id": "failed-launch",
                    }
                ]
            },
            "failed-launch",
        ),
    ],
)
def test_stops_on_original_failure_or_incompatible_execution(change, reason):
    detail = receipt()
    detail.update(change)
    with pytest.raises(runner.SetupError, match=reason):
        runner.choose(detail)


def test_stall_and_deadline_report_real_unchanged_state(capsys):
    detail = receipt()
    detail["requests"][0]["observed"] = False
    clock = Clock()
    progress = runner.Progress("workspace-a", "deployment-a", None, 2, clock)
    with pytest.raises(runner.SetupError, match="time limit"):
        runner.run(lambda: detail, progress, 5, 1, clock=clock, sleep=clock.sleep)
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert events[-1]["stalled"] and events[-1]["unchanged_seconds"] == 4
    assert events[-1]["observation_age_seconds"] == 0
    assert all(e["event"] != "ready" for e in events)


def test_changed_operation_cannot_be_resumed():
    clock = Clock()
    progress = runner.Progress("workspace-a", "deployment-a", None, 2, clock)
    first = receipt()
    first["requests"][0]["observed"] = False
    second = {**first, "operation_id": "replacement"}
    values = iter([first, second])
    with pytest.raises(runner.SetupError, match="identity changed"):
        runner.run(
            lambda: next(values), progress, 10, 1, clock=clock, sleep=clock.sleep
        )


@pytest.mark.parametrize(
    "phase,step,route",
    [
        ("node_labels_and_certificates", {}, {}),
        ("waiting_for_pod_range", {"node_prepared": True}, {}),
        (
            "submitting_gateway_pod_route",
            {"node_prepared": True},
            {"binding": {"pod_cidr": "192.0.2.0/24"}},
        ),
        (
            "waiting_for_gateway_pod_route",
            {"node_prepared": True},
            {"binding": {}, "request_id": "route-a"},
        ),
        (
            "verifying_node_and_gpu",
            {"node_prepared": True},
            {
                "binding": {"pod_cidr": "192.0.2.0/24"},
                "request_id": "route-a",
                "configured": True,
            },
        ),
    ],
)
def test_each_finalization_milestone_has_distinct_visibility(phase, step, route):
    detail = receipt(1)
    finish(detail)
    detail["requests"][-1]["observed"] = False
    if route.get("request_id") and not route.get("binding"):
        route["binding"] = {"pod_cidr": "192.0.2.0/24"}
    value = progress_api.snapshot(
        {"steps": {"finalize-node-0": step}, "pod_routes": {"0": route}},
        detail["requests"],
        1,
        routed=True,
    )
    assert value["nodes"][0]["phase"] == phase
    assert value["ready"] is False


def test_slow_cli_call_emits_heartbeat_and_exact_retryable_error(monkeypatch, capsys):
    clock = Clock()
    progress = runner.Progress("workspace-a", "deployment-a", None, 2, clock)

    class Process:
        returncode = 1
        count = 0

        def communicate(self, timeout):
            self.count += 1
            if self.count == 1:
                clock.sleep(10)
                raise subprocess.TimeoutExpired("adp", timeout)
            return json.dumps(
                {
                    "status": "failed",
                    "error": {"message": "ADP returned HTTP 503 (http_error)."},
                }
            ), "private stderr"

        def poll(self):
            return 1

    monkeypatch.setattr(runner.subprocess, "Popen", lambda *a, **kw: Process())
    cli = runner.CLI(
        "workspace-a", "deployment-a", progress, runner.time.monotonic() + 60
    )
    assert cli.call("finalize-node-0") is None
    events = [json.loads(line) for line in capsys.readouterr().out.splitlines()]
    assert [e["event"] for e in events] == [
        "api_call",
        "heartbeat",
        "response_uncertain",
    ]
    assert events[1]["waiting_for"] == "API response"
    assert events[1]["observation_age_seconds"] is None
    assert events[-1]["reason"] == "ADP returned HTTP 503 (http_error)."
    assert "private stderr" not in json.dumps(events)


def test_teardown_never_reports_network_setup_ready():
    detail = receipt(1)
    finish(detail)
    detail["requests"].append({"action": "down", "status": "RUNNING"})
    assert not progress_api.snapshot({}, detail["requests"], 1, routed=True)["ready"]


def test_node_phase_duration_and_stale_observation_age(capsys):
    clock = Clock()
    progress = runner.Progress("workspace-a", "deployment-a", None, 10, clock)
    detail = receipt(1)
    detail["setup_progress"] = {
        "ready": False,
        "nodes": [{"index": 0, "phase": "waiting_for_pod_range"}],
    }
    progress.observe(detail)
    clock.sleep(12)
    progress.emit("heartbeat")
    event = json.loads(capsys.readouterr().out)
    assert event["setup_progress"]["nodes"][0]["phase_elapsed_seconds"] == 12
    assert event["observation_age_seconds"] == 12
    assert event["stalled"]
    detail["setup_progress"]["nodes"][0]["phase"] = "waiting_for_gateway_pod_route"
    progress.observe(detail)
    progress.emit("progress")
    event = json.loads(capsys.readouterr().out)
    assert event["setup_progress"]["nodes"][0]["phase_elapsed_seconds"] == 0
    assert not event["stalled"]
