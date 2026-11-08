"""Offline checks for the dispatch-only Smart Endpoint verification cycle."""

import importlib.util
import json
import subprocess
from pathlib import Path

import pytest
import yaml


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/live_verify.py"
spec = importlib.util.spec_from_file_location("live_verify", SCRIPT)
verify = importlib.util.module_from_spec(spec)
spec.loader.exec_module(verify)


def test_five_stages_write_result_and_measure_accuracy(monkeypatch, tmp_path):
    operations = []
    monkeypatch.setattr(verify, "cli_operation", lambda action, env, timeout=120: operations.append(action))
    monkeypatch.setattr(verify, "poll_replicas", lambda expected, timeout=900: operations.append(expected))
    monkeypatch.setattr(verify, "verify_health", lambda: {"latency_ms": 52})
    monkeypatch.setattr(verify, "verify_routing", lambda url, token: {"enabled_model": "claude-opus-5", "opted_out_model": "anthropic.claude-haiku-4-5-20251001-v1:0"})
    monkeypatch.setattr(verify, "verify_accuracy", lambda: {"correct": 3, "total": 4, "accuracy": 0.75})

    output = tmp_path / "smart-endpoint-verify.json"
    result = verify.run("https://gateway.example.test/api", "test-token", {}, output)

    assert json.loads(output.read_text()) == result
    assert result["stage_id"] == "smart-endpoint-live"
    assert [(item["criterion_id"], item["phase_status"]) for item in result["criteria"]] == [
        (stage, "pass") for stage in verify.STAGES
    ]
    assert result["accuracy"] == 0.75
    assert result["cleanup_status"] == "confirmed"
    assert operations == ["enable", 1, "disable", 0]


def test_failed_stage_records_failure_and_skips_later_stages(monkeypatch, tmp_path):
    operations = []
    monkeypatch.setattr(verify, "cli_operation", lambda action, env, timeout=120: operations.append(action))
    monkeypatch.setattr(verify, "poll_replicas", lambda expected, timeout=900: None)
    monkeypatch.setattr(verify, "verify_health", lambda: (_ for _ in ()).throw(ValueError("too slow")))
    monkeypatch.setattr(verify, "verify_routing", lambda url, token: pytest.fail("routing should not run"))
    output = tmp_path / "smart-endpoint-verify.json"

    result = verify.run("https://gateway.example.test/api", "test-token", {}, output)

    assert json.loads(output.read_text()) == result
    assert [item["phase_status"] for item in result["criteria"]] == ["pass", "fail", "fail", "fail", "pass"]
    assert result["criteria"][1]["detail"] == "too slow"
    assert result["accuracy"] is None
    assert operations == ["enable", "disable"]


def test_von_request_uses_server_contract(monkeypatch):
    sent = []

    def respond(url, body, token=None):
        sent.append((url, body, token))
        return {"answers": {"route": {"choice": "opus"}}}

    monkeypatch.setattr(verify, "request_json", respond)
    assert verify.classify("Coding query") == "opus"
    assert sent == [(verify.VON_URL, {"state": "Coding query", "questions": {"route": verify.CHOICE}}, None)]


def test_routing_checks_enabled_model_and_test_principal_opt_out(monkeypatch):
    requests = []
    monkeypatch.setattr(verify, "classify", lambda state: "opus")

    def respond(url, body, token=None, method="POST"):
        requests.append((url, body, token, method))
        if url.endswith("/me/smart-endpoint"):
            return {"enabled": body["enabled"]}
        return {"model": "claude-opus-5" if len(requests) == 2 else "anthropic.claude-haiku-4-5-20251001-v1:0"}

    monkeypatch.setattr(verify, "request_json", respond)
    result = verify.verify_routing("https://gateway.example.test/api", "test-token")
    assert result["classified_tier"] == "opus"
    assert result["enabled_model"] == "claude-opus-5" and "haiku" in result["opted_out_model"]
    assert len(requests) == 4
    assert all(token == "test-token" for _, _, token, _ in requests)
    assert requests[1][1]["messages"][0]["content"] == verify.ROUTING_QUERY
    assert requests[0][1] == {"persona_key": "claude-code", "enabled": True}
    assert requests[2][1] == {"persona_key": "claude-code", "enabled": False}
    assert requests[0][3] == requests[2][3] == "PUT"
    assert requests[1][0] == requests[3][0]


def test_routing_opts_out_even_if_enabled_request_fails(monkeypatch):
    preferences = []
    monkeypatch.setattr(verify, "classify", lambda state: "opus")

    def respond(url, body, token=None, method="POST"):
        if method == "PUT":
            preferences.append(body["enabled"])
            return {"enabled": body["enabled"]}
        raise ValueError("invoke failed")

    monkeypatch.setattr(verify, "request_json", respond)
    with pytest.raises(ValueError, match="invoke failed"):
        verify.verify_routing("https://gateway.example.test/api", "test-token")
    assert preferences == [True, False]


def test_accuracy_uses_every_labeled_row(monkeypatch):
    predictions = []

    def classify(state):
        predictions.append(state)
        return "opus"

    monkeypatch.setattr(verify, "classify", classify)
    rows = [json.loads(line) for line in (verify.MODULE / "eval/model_routing_eval.jsonl").read_text().splitlines()]
    result = verify.verify_accuracy()
    assert predictions == [row["state"] for row in rows]
    assert result == {"correct": sum(row["gold"] == "opus" for row in rows),
                      "total": len(rows), "accuracy": sum(row["gold"] == "opus" for row in rows) / len(rows)}


def test_healthcheck_rejects_two_hundred_milliseconds(monkeypatch):
    times = iter((0, .2))
    monkeypatch.setattr(verify, "classify", lambda state: "opus")
    monkeypatch.setattr(verify.time, "monotonic", lambda: next(times))
    with pytest.raises(ValueError, match="target <200ms"):
        verify.verify_health()


def test_disable_confirmation_requires_zero_ready_replicas(monkeypatch, tmp_path):
    actions = []
    monkeypatch.setattr(verify, "cli_operation", lambda action, env, timeout=120: actions.append(action))

    def poll(expected, timeout=900):
        assert timeout == (60 if expected == 0 else 900)
        if expected == 0:
            raise TimeoutError("von still ready 1/1")

    monkeypatch.setattr(verify, "poll_replicas", poll)
    monkeypatch.setattr(verify, "verify_health", lambda: {"latency_ms": 10})
    monkeypatch.setattr(verify, "verify_routing", lambda url, token: {})
    monkeypatch.setattr(verify, "verify_accuracy", lambda: {"accuracy": 1.0})
    report = verify.run("https://gateway.example.test/api", "test-token", {}, tmp_path / "result.json")
    assert actions == ["enable", "disable"]
    assert report["cleanup_status"] == "failed"
    assert report["criteria"][-1] == {"criterion_id": "disable", "phase_status": "fail", "detail": "von still ready 1/1"}


def test_interrupt_after_enable_still_disables_and_writes_result(monkeypatch, tmp_path):
    actions = []
    monkeypatch.setattr(verify, "cli_operation", lambda action, env, timeout=120: actions.append(action))
    monkeypatch.setattr(verify, "poll_replicas", lambda expected, timeout=900: None)
    monkeypatch.setattr(verify, "verify_health", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    output = tmp_path / "smart-endpoint-verify.json"
    report = verify.run("https://gateway.example.test/api", "test-token", {}, output)
    assert actions == ["enable", "disable"]
    assert report["cleanup_status"] == "confirmed"
    assert report["criteria"][1] == {"criterion_id": "healthcheck", "phase_status": "fail", "detail": "KeyboardInterrupt"}
    assert report["criteria"][-1]["phase_status"] == "pass"
    assert json.loads(output.read_text()) == report


@pytest.mark.parametrize("enable_completes_after", [0, 5, None])
def test_abort_during_pending_enable_reconciles_cleanup(monkeypatch, tmp_path, enable_completes_after):
    actions = []
    clock = {"now": 0}
    state = {"active_operation_id": "enable-operation", "disable_admitted": False}

    def command(*args, env=None, timeout=120):
        assert 0 < timeout <= 120
        if args[0] == "kubectl":
            if not state["disable_admitted"]:
                raise KeyboardInterrupt()
            return json.dumps({"spec": {"replicas": 0}, "status": {"readyReplicas": 0}})
        action = args[4]
        actions.append(action)
        if action == "status" and enable_completes_after is not None and clock["now"] >= enable_completes_after:
            state["active_operation_id"] = None
        if action == "disable":
            if state["active_operation_id"]:
                raise subprocess.CalledProcessError(5, args, output=json.dumps({
                    "status": "failed", "error": {"code": "http_error", "message": "ADP returned HTTP 409 (http_error)."}
                }))
            state["disable_admitted"] = True
        detail = ({"active_operation_id": state["active_operation_id"]} if action == "status"
                  else {"id": action + "-operation", "action": action, "status": "pending"})
        return json.dumps({"status": "verified" if action == "status" else "configured", "detail": detail})

    def sleep(seconds):
        clock["now"] += seconds

    monkeypatch.setattr(verify, "command", command)
    monkeypatch.setattr(verify.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(verify.time, "sleep", sleep)
    output = tmp_path / "result.json"
    report = verify.run("https://gateway.example.test/api", "test-token", {}, output)

    assert json.loads(output.read_text()) == report
    assert report["criteria"][0] == {"criterion_id": "enable", "phase_status": "fail", "detail": "KeyboardInterrupt"}
    assert [item["criterion_id"] for item in report["criteria"]] == list(verify.STAGES)
    if enable_completes_after is not None:
        assert report["cleanup_status"] == "confirmed"
        assert report["criteria"][-1]["phase_status"] == "pass"
        assert state["disable_admitted"]
        statuses = ["status"] if enable_completes_after == 0 else ["status", "status"]
        assert actions == ["enable", "disable", *statuses, "disable"]
    else:
        assert report["cleanup_status"] == "failed"
        assert report["criteria"][-1]["phase_status"] == "fail"
        assert "cleanup" in report["criteria"][-1]["detail"]
        assert "960s" in report["criteria"][-1]["detail"]
        assert clock["now"] == 960
        assert not state["disable_admitted"]
        assert actions.count("disable") == 1


def test_cleanup_repeated_rejections_stop_at_deadline(monkeypatch):
    clock = {"now": 0}
    attempts = []

    def cli(action, env, timeout=120):
        attempts.append((action, timeout))
        if action == "disable":
            raise subprocess.CalledProcessError(5, ["adp", "admin", "smart-endpoint", action])
        return {"active_operation_id": None}

    monkeypatch.setattr(verify, "cli_operation", cli)
    monkeypatch.setattr(verify.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(verify.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    with pytest.raises(TimeoutError, match="cleanup did not complete within 12s"):
        verify.disable_and_wait({}, timeout=12)
    assert clock["now"] == 12
    assert attempts == [(action, timeout) for timeout in (12, 7, 2) for action in ("disable", "status")]


def test_cleanup_replica_poll_uses_remaining_deadline(monkeypatch):
    clock = {"now": 0}
    command_timeouts = []

    def command(*args, env=None, timeout=120):
        command_timeouts.append(timeout)
        if args[0] == "bash":
            clock["now"] += 8
            return json.dumps({"status": "configured", "detail": {"id": "disable-operation"}})
        return json.dumps({"spec": {"replicas": 0}, "status": {"readyReplicas": 1}})

    monkeypatch.setattr(verify, "command", command)
    monkeypatch.setattr(verify.time, "monotonic", lambda: clock["now"])
    monkeypatch.setattr(verify.time, "sleep", lambda seconds: clock.update(now=clock["now"] + seconds))
    with pytest.raises(TimeoutError, match="von did not reach 0/0 within 4s"):
        verify.disable_and_wait({}, timeout=12)
    assert clock["now"] == 12
    assert command_timeouts == [12, 4]


def test_disable_failure_after_abort_is_reported(monkeypatch, tmp_path):
    actions = []

    def cli(action, env, timeout=120):
        actions.append(action)
        if action == "disable":
            raise RuntimeError("disable rejected")

    monkeypatch.setattr(verify, "cli_operation", cli)
    monkeypatch.setattr(verify, "poll_replicas", lambda expected, timeout=900: None)
    monkeypatch.setattr(verify, "verify_health", lambda: (_ for _ in ()).throw(KeyboardInterrupt()))
    output = tmp_path / "result.json"
    report = verify.run("https://gateway.example.test/api", "test-token", {}, output)
    assert actions == ["enable", "disable"]
    assert report["cleanup_status"] == "failed"
    assert report["criteria"][-1] == {"criterion_id": "disable", "phase_status": "fail", "detail": "disable rejected"}
    assert json.loads(output.read_text()) == report


def test_live_verify_workflow_is_dispatch_only_and_uploads_result():
    workflow = yaml.load((verify.MODULE.parents[2] / ".github/workflows/smart-endpoint.yml").read_text(), Loader=yaml.BaseLoader)
    assert "workflow_dispatch" in workflow["on"]
    for event in ("pull_request", "push"):
        assert "tests/performance/gateway/**" in workflow["on"][event]["paths"]
    job = workflow["jobs"]["live-verify"]
    deploy = workflow["jobs"]["deploy"]
    assert job["name"] == "Smart Endpoint Live Verify"
    assert job["if"] == "github.event_name == 'workflow_dispatch' && github.ref == 'refs/heads/main'"
    assert "live-verify" in json.loads((verify.MODULE.parents[2] / ".github/runner-pools.json").read_text())["arc-runner-deploy-jobs"]["smart-endpoint.yml"]
    assert job["runs-on"] == deploy["runs-on"]
    assert job["environment"] == deploy["environment"]
    assert job["permissions"] == deploy["permissions"]
    assert job["needs"] == ["static", "test"]
    assert any("${{ secrets.SMART_ENDPOINT_VERIFY_TOKEN }}" == step.get("env", {}).get("SMART_ENDPOINT_VERIFY_TOKEN") for step in job["steps"])
    guard = next(step for step in job["steps"] if step.get("name") == "Verify source belongs to reviewed main history")
    assert "git merge-base --is-ancestor HEAD FETCH_HEAD" in guard["run"]
    identity = next(step for step in job["steps"] if step.get("uses") == "./.github/actions/trusted-deployment")
    assert identity["with"]["role_arn"] == next(step for step in deploy["steps"] if step.get("uses") == identity["uses"])["with"]["role_arn"]
    assert identity["with"]["region"] == next(step for step in deploy["steps"] if step.get("uses") == identity["uses"])["with"]["region"]
    verify_step = next(step for step in job["steps"] if step.get("name") == "Verify endpoint cycle")
    assert "aws eks update-kubeconfig" in verify_step["run"]
    assert "scripts/live_verify.py" in verify_step["run"]
    assert "--output \"$RUNNER_TEMP/smart-endpoint-verify.json\"" in verify_step["run"]
    upload = next(step for step in job["steps"] if step.get("uses") == "actions/upload-artifact@v4")
    assert upload["if"] == "always()"
    assert upload["with"]["name"] == "smart-endpoint-verify-${{ github.run_id }}-${{ github.run_attempt }}"
    assert upload["with"]["path"] == "${{ runner.temp }}/smart-endpoint-verify.json"


def test_opt_in_error_still_attempts_test_principal_opt_out(monkeypatch):
    preferences = []
    monkeypatch.setattr(verify, "classify", lambda state: "opus")

    def respond(url, body, token=None, method="POST"):
        preferences.append(body["enabled"])
        if body["enabled"]:
            raise ValueError("opt in failed")
        return {"enabled": False}

    monkeypatch.setattr(verify, "request_json", respond)
    with pytest.raises(ValueError, match="opt in failed"):
        verify.verify_routing("https://gateway.example.test/api", "test-token")
    assert preferences == [True, False]


def load_locust_mode(monkeypatch, tmp_path):
    import sys
    from types import ModuleType, SimpleNamespace

    event = SimpleNamespace(add_listener=lambda handler: handler)
    locust = ModuleType("locust")
    locust.HttpUser = type("HttpUser", (), {})
    locust.LoadTestShape = type("LoadTestShape", (), {})
    locust.between = lambda lower, upper: None
    locust.task = lambda handler: handler
    locust.events = SimpleNamespace(init=event, test_start=event, test_stop=event, request=SimpleNamespace(fire=lambda **kwargs: None))
    gevent = ModuleType("gevent")
    gevent.GreenletExit = type("GreenletExit", (BaseException,), {})
    gevent.sleep = lambda seconds: None
    guard = ModuleType("campaign_guard")
    guard.WorkerClient = type("WorkerClient", (), {})
    controller = ModuleType("campaign_controller")
    controller.private_path = lambda path, name: Path(path)
    for name, module in (("locust", locust), ("gevent", gevent), ("campaign_guard", guard), ("campaign_controller", controller)):
        monkeypatch.setitem(sys.modules, name, module)
    monkeypatch.setenv("PERF_API", "smart_endpoint")
    monkeypatch.setenv("ADP_PERF_OUTPUT_DIR", str(tmp_path))
    monkeypatch.delenv("ADP_PERF_TOKEN_FILE", raising=False)
    path = verify.MODULE.parents[2] / "tests/performance/gateway/locustfile.py"
    spec = importlib.util.spec_from_file_location("smart_endpoint_locust_test", path)
    perf = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(perf)
    return perf


def test_smart_endpoint_locust_dry_run_sends_choice_without_gateway_token(monkeypatch, tmp_path, capsys):
    perf = load_locust_mode(monkeypatch, tmp_path)
    calls = []

    class Response:
        status_code = 200

        def __init__(self):
            self.request_meta = {}

        def __enter__(self):
            return self

        def __exit__(self, *args):
            return False

        def json(self):
            return {"answers": {"route": {"choice": "opus"}}}

        def success(self):
            calls.append("success")

    class Client:
        def post(self, path, **kwargs):
            calls.append((path, kwargs))
            return Response()

    from types import SimpleNamespace
    user = SimpleNamespace(client=Client())
    user.probe_smart_endpoint = lambda: perf.GatewayUser.probe_smart_endpoint(user)
    perf.GatewayUser.generate(user)
    perf.OUT.close()
    path, options = calls[0]
    assert path == "/v1/systemone"
    assert options["json"] == {"state": "Classify this coding query's complexity", "questions": {"route": verify.CHOICE}}
    assert "headers" not in options
    assert calls[1] == "success"
    assert perf.RESULTS[0]["success"] is True
    assert json.loads((tmp_path / "trial-requests.jsonl").read_text())["api"] == "smart_endpoint"
    perf.report_smart_endpoint(None)
    assert "P50=" in capsys.readouterr().out


def test_smart_endpoint_locust_percentiles_and_failing_target(monkeypatch, tmp_path, capsys):
    perf = load_locust_mode(monkeypatch, tmp_path)
    rows = [{"success": True, "duration_ms": value} for value in (50, 100, 150, 200)]
    assert perf.smart_endpoint_summary(rows) == {"P50": 100, "P95": 200, "P99": 200, "target": "FAIL"}
    perf.RESULTS[:] = rows
    perf.report_smart_endpoint(None)
    assert "P50=100.0ms P95=200.0ms P99=200.0ms; P99 <200ms target: FAIL" in capsys.readouterr().out
    assert perf.smart_endpoint_summary([{"success": True, "duration_ms": 199}])["target"] == "PASS"
    assert perf.smart_endpoint_summary([{"success": False, "duration_ms": 1}])["target"] == "FAIL"
    perf.OUT.close()


def test_cli_environment_drops_deployment_selection_and_bindings(tmp_path):
    """#9707: a Dev Box's registered deployment must not redirect the admin operations."""
    environ = {"PATH": "/usr/bin", "HOME": "/home/operator", "ADP_DEPLOYMENT_ID": "dev", "ADP_DEPLOYMENT_URL": "https://dev.example/api",
               "ADP_LEGACY_CONFIG_DIR": "/home/operator/.bedrock-gateway", "ADP_TENANT_ID": "t1", "ADP_CREW_TOOLS_URL": "http://127.0.0.1:5476",
               "BG_CONFIG_DIR": "/home/operator/.bedrock-gateway", "XDG_CONFIG_HOME": "/home/operator/.config", "AWS_PROFILE": "adp-integration-test"}
    env = verify.isolated_cli_env(environ, tmp_path, tmp_path / ".bedrock-gateway")
    assert not [key for key in env if key.startswith(("ADP_", "BG_")) and key != "BG_CONFIG_DIR"]
    assert env["HOME"] == str(tmp_path) and env["BG_CONFIG_DIR"] == str(tmp_path / ".bedrock-gateway")
    assert "XDG_CONFIG_HOME" not in env and env["PATH"] == "/usr/bin" and env["AWS_PROFILE"] == "adp-integration-test"


def test_routing_fails_when_the_enabled_request_still_used_the_requested_family(monkeypatch):
    monkeypatch.setattr(verify, "classify", lambda state: "opus")

    def respond(url, body, token=None, method="POST"):
        if url.endswith("/me/smart-endpoint"):
            return {"enabled": body["enabled"]}
        return {"model": "anthropic.claude-haiku-4-5-20251001-v1:0"}

    monkeypatch.setattr(verify, "request_json", respond)
    with pytest.raises(ValueError, match="did not invoke the classified model"):
        verify.verify_routing("https://gateway.example.test/api", "test-token")
