#!/usr/bin/env python3
"""Dispatch-only live verification of the Smart Endpoint."""

import argparse
import json
import os
import subprocess
import tempfile
import time
import urllib.parse
import urllib.request
from pathlib import Path

MODULE = Path(__file__).resolve().parents[1]
CLI = MODULE.parents[1] / "gateway/cli/adp"
VON_URL = "http://von.smart-gateway.svc.cluster.local:8000/v1/systemone"
STAGES = ("enable", "healthcheck", "routing", "accuracy", "disable")
# A current, cheap model that is not what the classifier picks for the routing query.
# (claude-3.5-sonnet reached end of life on Bedrock and failed every opted-out call, #9707.)
REQUESTED_MODEL = "claude-haiku-4-5"
REQUESTED_FAMILY = "haiku"
ROUTING_QUERY = "Plan a multi-release rewrite of authorization while keeping old and new policy decisions consistent."
CHOICE = json.loads((MODULE / "eval/choice_schema.json").read_text())


def command(*args, env=None, timeout=120):
    return subprocess.run(args, check=True, capture_output=True, text=True, timeout=timeout, env=env).stdout


class NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, request, fp, code, msg, headers, newurl):
        raise ValueError("Gateway redirected the test request")


def request_json(url, body, token=None, method="POST"):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    request = urllib.request.Request(url, data=json.dumps(body).encode(), headers=headers, method=method)
    with urllib.request.build_opener(NoRedirect()).open(request, timeout=15) as response:
        if response.status != 200:
            raise ValueError(f"Unexpected HTTP status {response.status}")
        return json.load(response)


def poll_replicas(expected, timeout=900):
    deadline = time.monotonic() + timeout
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise TimeoutError(f"von did not reach {expected}/{expected} within {timeout}s")
        deployment = json.loads(command("kubectl", "get", "deployment", "von", "-n", "smart-gateway", "-o", "json",
                                        timeout=min(120, remaining)))
        if deployment["spec"]["replicas"] == expected and deployment.get("status", {}).get("readyReplicas", 0) == expected:
            return
        time.sleep(min(5, max(0, deadline - time.monotonic())))


def cli_operation(action, env, timeout=120):
    result = json.loads(command("bash", str(CLI), "admin", "smart-endpoint", action, "--json", env=env, timeout=timeout))
    if result.get("status") not in {"configured", "verified"}:
        raise ValueError(f"admin {action} did not succeed")
    return result["detail"]


def disable_and_wait(env, timeout=960):
    deadline = time.monotonic() + timeout

    def remaining():
        seconds = deadline - time.monotonic()
        if seconds <= 0:
            raise TimeoutError(f"Smart Endpoint cleanup did not complete within {timeout}s")
        return seconds

    while True:
        try:
            cli_operation("disable", env, timeout=min(120, remaining()))
            break
        except subprocess.CalledProcessError:
            while cli_operation("status", env, timeout=min(120, remaining()))["active_operation_id"] is not None:
                time.sleep(min(5, remaining()))
            time.sleep(min(5, remaining()))
    poll_replicas(0, timeout=min(60, remaining()))


def classify(state):
    response = request_json(VON_URL, {"state": state, "questions": {"route": CHOICE}})
    choice = response["answers"]["route"]["choice"]
    if choice not in CHOICE["criteria"]:
        raise ValueError("von returned an unknown routing choice")
    return choice


def verify_health():
    started = time.monotonic()
    classify("Classify this coding query's complexity")
    elapsed_ms = (time.monotonic() - started) * 1000
    if elapsed_ms >= 200:
        raise ValueError(f"von healthcheck took {elapsed_ms:.1f}ms (target <200ms)")
    return {"latency_ms": round(elapsed_ms, 2)}


def verify_routing(gateway_url, test_token):
    expected_tier = classify(ROUTING_QUERY)
    path = "/model/" + urllib.parse.quote(REQUESTED_MODEL, safe="") + "/invoke"
    payload = {"anthropic_version": "bedrock-2023-05-31", "max_tokens": 16,
               "messages": [{"role": "user", "content": ROUTING_QUERY}]}
    preference_url = gateway_url + "/me/smart-endpoint"
    try:
        preference = request_json(preference_url, {"persona_key": "claude-code", "enabled": True}, test_token, method="PUT")
        if preference.get("enabled") is not True:
            raise ValueError("test principal did not opt in")
        enabled = request_json(gateway_url + path, payload, test_token)["model"]
        # The gateway echoes the invoked model's own id; the tier name is in it for every alias.
        if expected_tier == REQUESTED_FAMILY:
            raise ValueError("routing query classified as the requested family; routing is not observable")
        if REQUESTED_FAMILY in enabled.lower() or expected_tier not in enabled.lower():
            raise ValueError(f"enabled request did not invoke the classified model (got {enabled})")
    finally:
        preference = request_json(preference_url, {"persona_key": "claude-code", "enabled": False}, test_token, method="PUT")
        if preference.get("enabled") is not False:
            raise ValueError("test principal did not opt out")
    disabled = request_json(gateway_url + path, payload, test_token)["model"]
    if REQUESTED_FAMILY not in disabled.lower():
        raise ValueError(f"opted-out request did not invoke the requested model (got {disabled})")
    return {"classified_tier": expected_tier, "enabled_model": enabled, "opted_out_model": disabled}


def verify_accuracy():
    rows = [json.loads(line) for line in (MODULE / "eval/model_routing_eval.jsonl").read_text().splitlines() if line.strip()]
    if not rows:
        raise ValueError("routing evaluation set is empty")
    correct = sum(classify(row["state"]) == row["gold"] for row in rows)
    return {"correct": correct, "total": len(rows), "accuracy": correct / len(rows)}


def run(gateway_url, test_token, cli_env, output):
    report = {"stage_id": "smart-endpoint-live", "criteria": [], "accuracy": None, "cleanup_status": "failed"}
    try:
        for stage in STAGES[:-1]:
            try:
                if stage == "enable":
                    cli_operation("enable", cli_env)
                    poll_replicas(1)
                    detail = "von ready 1/1"
                elif stage == "healthcheck":
                    detail = verify_health()
                elif stage == "routing":
                    detail = verify_routing(gateway_url, test_token)
                else:
                    detail = verify_accuracy()
                    report["accuracy"] = detail["accuracy"]
                report["criteria"].append({"criterion_id": stage, "phase_status": "pass", "detail": detail})
            except BaseException as exc:
                report["criteria"].append({"criterion_id": stage, "phase_status": "fail", "detail": str(exc) or type(exc).__name__})
                break
    finally:
        for stage in STAGES[:-1]:
            if not any(item["criterion_id"] == stage for item in report["criteria"]):
                report["criteria"].append({"criterion_id": stage, "phase_status": "fail", "detail": "not run after previous failure"})
        try:
            disable_and_wait(cli_env)
            report["cleanup_status"] = "confirmed"
            report["criteria"].append({"criterion_id": "disable", "phase_status": "pass", "detail": "von ready 0/0"})
        except BaseException as exc:
            report["criteria"].append({"criterion_id": "disable", "phase_status": "fail", "detail": str(exc) or type(exc).__name__})
        output.write_text(json.dumps(report, indent=2) + "\n")
    return report


def isolated_cli_env(environ, home, config_dir):
    """The admin CLI must reach only the gateway named on the command line (#9707).

    The CLI prefers a Crew/Dev Box binding or a registered deployment selection
    (`ADP_DEPLOYMENT_ID`, `ADP_LEGACY_CONFIG_DIR`, ...) over its config file. A run
    from a Dev Box once sent its operations to another account that way.
    """
    env = {key: value for key, value in environ.items()
           if not key.startswith(("ADP_", "BG_")) and key not in {"XDG_CONFIG_HOME", "XDG_STATE_HOME"}}
    env.update(HOME=str(home), BG_CONFIG_DIR=str(config_dir))
    return env


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--gateway-url", required=True, help="Test gateway base URL ending in /api")
    parser.add_argument("--output", type=Path, default=Path("smart-endpoint-verify.json"))
    args = parser.parse_args()
    url = urllib.parse.urlsplit(args.gateway_url)
    if url.scheme != "https" or not url.hostname or url.username or url.password or url.query or url.fragment or url.path != "/api":
        parser.error("--gateway-url must be an HTTPS gateway base URL ending in /api")
    admin_token = os.environ["SMART_ENDPOINT_VERIFY_TOKEN"]
    test_token = os.environ["SMART_ENDPOINT_TEST_TOKEN"]
    with tempfile.TemporaryDirectory(prefix="smart-endpoint-verify-") as home:
        config_dir = Path(home) / ".bedrock-gateway"
        config_dir.mkdir(mode=0o700)
        for name, content in (("config.json", {"gateway_url": args.gateway_url}),
                              ("tokens.json", {"access_token": admin_token, "id_token": "", "refresh_token": "", "expires_at": int(time.time()) + 3600})):
            file = config_dir / name
            file.write_text(json.dumps(content))
            file.chmod(0o600)
        cli_env = isolated_cli_env(os.environ, home, config_dir)
        report = run(args.gateway_url, test_token, cli_env, args.output)
    return 0 if all(item["phase_status"] == "pass" for item in report["criteria"]) else 1


if __name__ == "__main__":
    raise SystemExit(main())
