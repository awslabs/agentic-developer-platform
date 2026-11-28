#!/usr/bin/env python3
"""Finish an already launched management allocation through its execution API.

JSON lines on stdout and in --progress-file describe observed state, including
heartbeats while an API call is in flight. Rerun with the same deployment to
resume; no AWS credentials, new launch, workload or teardown is performed here.
"""

import argparse
from datetime import datetime, timezone
import json
import os
import re
import subprocess
import time


STAGES = ("wireguard-node", "wireguard-gateway", "join-node", "finalize-node")
ACTION = re.compile(
    r"(?:wireguard-node|wireguard-gateway|join-node|finalize-node)-(\d+)$"
)


class SetupError(Exception):
    pass


def choose(detail):
    """Only advance server-admitted steps after the original predecessor settled."""
    if detail.get("management_namespace") is not True:
        raise SetupError("This helper requires a management namespace execution")
    if detail.get("operation_state") != "running":
        raise SetupError(
            "Original operation is not running; inspect its execution status"
        )
    rows = detail.get("requests", [])
    requests = {r["action"]: r for r in rows}
    if "down" in requests or any(a.startswith("cleanup-node-") for a in requests):
        raise SetupError("Teardown has started; setup will not resume")
    if "launch" not in requests:
        raise SetupError("Submit the approved launch once before running setup")
    for row in rows:
        if row.get("status") in {"FAILED", "CANCELLED", "ABSENT"}:
            raise SetupError(
                f"{row['action']} {row['status']}; request_id={row.get('request_id')}"
            )
    if requests["launch"].get("observed") is not True:
        return "wait", "Waiting for the original launch to be observed"
    allowed = set(detail.get("next_actions", []))
    actions = set(requests) | allowed
    indexes = sorted({int(m[1]) for a in actions if (m := ACTION.fullmatch(a))})
    if not indexes or indexes != list(range(len(indexes))):
        raise SetupError("Original complete hybrid node sequence is unavailable")
    candidates = []
    complete = True
    for index in indexes:
        previous = "launch"
        for position, stage in enumerate(STAGES):
            action = f"{stage}-{index}"
            row = requests.get(action)
            if row is None:
                complete = False
                if (
                    action in allowed
                    and requests.get(previous, {}).get("observed") is True
                ):
                    candidates.append((position, index, action))
                break
            if row.get("observed") is not True:
                complete = False
                break
            previous = action
    if complete:
        # Native SUCCEEDED and Kubernetes Ready alone never satisfy this gate.
        progress = detail.get("setup_progress")
        if progress is not None and progress.get("ready") is not True:
            return "wait", "Waiting for API networking readiness confirmation"
        return "ready", "Every original node finalization is observed"
    if candidates and all(r.get("observed") is True for r in rows):
        # The API admits a confirmed prefix, including preceding nodes. Preserve
        # its returned order instead of inventing a parallel dispatch policy.
        eligible = {item[2] for item in candidates}
        return "submit", next(a for a in detail["next_actions"] if a in eligible)
    return (
        "wait",
        "Waiting for original requests and API finalization; continue polling",
    )


class Progress:
    def __init__(
        self, workspace, deployment, path, stall_seconds, clock=time.monotonic
    ):
        self.clock = clock
        self.start = self.changed = clock()
        self.last_observed = None
        self.signature = None
        self.state = {}
        self.phases = {}
        self.workspace = workspace
        self.deployment = deployment
        self.stall_seconds = stall_seconds
        self.stream = None
        if path:
            self.stream = open(path, "a", encoding="utf-8")
            os.chmod(path, 0o600)

    def observe(self, detail):
        self.state = {
            "operation_id": detail["operation_id"],
            "cluster_name": detail.get("cluster_name"),
            "operation_state": detail.get("operation_state"),
            "requests": [
                {k: row.get(k) for k in ("action", "status", "observed", "request_id")}
                for row in detail.get("requests", [])
            ],
            "setup_progress": detail.get("setup_progress"),
        }
        signature = json.dumps(self.state, sort_keys=True)
        now = self.clock()
        for node in (detail.get("setup_progress") or {}).get("nodes", []):
            previous = self.phases.get(node["index"])
            if previous is None or previous[0] != node["phase"]:
                self.phases[node["index"]] = (node["phase"], now)
        if signature != self.signature:
            self.changed, self.signature = now, signature
        self.last_observed = now

    def emit(self, event, **fields):
        now = self.clock()
        value = {
            "timestamp": datetime.now(timezone.utc).isoformat(),
            "event": event,
            "workspace_id": self.workspace,
            "deployment_id": self.deployment,
            "elapsed_seconds": round(now - self.start, 1),
            "unchanged_seconds": round(now - self.changed, 1),
            "stalled": now - self.changed >= self.stall_seconds,
            "observation_age_seconds": None
            if self.last_observed is None
            else round(now - self.last_observed, 1),
            **self.state,
            **fields,
        }
        if value.get("setup_progress"):
            value["setup_progress"] = {
                **value["setup_progress"],
                "nodes": [
                    {
                        **node,
                        "phase_elapsed_seconds": round(
                            now - self.phases[node["index"]][1], 1
                        ),
                    }
                    for node in value["setup_progress"]["nodes"]
                ],
            }
        line = json.dumps(value, sort_keys=True)
        print(line, flush=True)
        if self.stream:
            self.stream.write(line + "\n")
            self.stream.flush()


class CLI:
    def __init__(self, workspace, deployment, progress, deadline):
        self.base = [
            "adp",
            "superplane",
            "deploy",
            "execution",
            "--workspace",
            workspace,
            "--id",
            deployment,
            "--json",
        ]
        self.progress, self.deadline = progress, deadline

    def call(self, action=None):
        command = self.base + (["--action", action, "--yes"] if action else [])
        self.progress.emit("api_call", action=action or "observe")
        process = subprocess.Popen(
            command, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True
        )
        try:
            while True:
                remaining = self.deadline - time.monotonic()
                if remaining <= 0:
                    raise SetupError(
                        "Setup time limit reached; the server request may continue. Resume this deployment."
                    )
                try:
                    stdout, _ = process.communicate(timeout=min(10, remaining))
                    break
                except subprocess.TimeoutExpired:
                    self.progress.emit(
                        "heartbeat",
                        action=action or "observe",
                        waiting_for="API response",
                    )
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.communicate(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.communicate()
        try:
            response = json.loads(stdout)
        except (ValueError, TypeError):
            raise SetupError(
                "CLI returned no structured response; inspect the original execution before resuming"
            ) from None
        if process.returncode == 0 and response.get("status") == "ok":
            if not isinstance(response.get("detail"), dict):
                raise SetupError("CLI response lacks execution details")
            return response["detail"]
        error = response.get("error", {})
        message = str(error.get("message", "Execution API refused the request"))
        # A lost response is not a failed provider action. GET the same operation.
        retryable = any(f"HTTP {code}" in message for code in (502, 503, 504)) or (
            "HTTP 409" in message and "already active" in message.lower()
        )
        if retryable:
            self.progress.emit(
                "response_uncertain",
                action=action or "observe",
                reason=message,
                next_action="Observe the same operation; do not repeat the submission",
            )
            return None
        raise SetupError(message)


def run(
    call, progress, deadline, poll_seconds, *, clock=time.monotonic, sleep=time.sleep
):
    operation = None
    uncertain = None
    while clock() < deadline:
        detail = call()
        if detail is not None:
            if detail.get("deployment_id") != progress.deployment:
                raise SetupError("Execution response belongs to another deployment")
            current = detail.get("operation_id")
            if not current or operation is not None and current != operation:
                raise SetupError("Original operation identity changed")
            operation = current
            progress.observe(detail)
            decision, reason = choose(detail)
            progress.emit("progress", decision=decision, reason=reason)
            if uncertain:
                if uncertain not in {r["action"] for r in detail.get("requests", [])}:
                    raise SetupError(
                        f"Submission outcome remains unknown for {uncertain}; inspect the original operation before retrying"
                    )
                uncertain = None
            if decision == "ready":
                progress.emit("ready", reason=reason)
                return
            if decision == "submit":
                # Always re-read after submission, even if the response was lost.
                uncertain = reason
                call(reason)
        sleep(min(poll_seconds, max(0, deadline - clock())))
    raise SetupError(
        "Setup time limit reached; resume the same deployment. No replacement launch was created."
    )


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--workspace", required=True)
    parser.add_argument("--deployment", required=True)
    parser.add_argument("--progress-file", required=True)
    parser.add_argument("--timeout-seconds", type=int, default=1800)
    parser.add_argument("--poll-seconds", type=int, default=5)
    parser.add_argument("--stall-seconds", type=int, default=120)
    args = parser.parse_args(argv)
    if min(args.timeout_seconds, args.poll_seconds, args.stall_seconds) <= 0:
        parser.error("time intervals must be positive")
    progress = Progress(
        args.workspace, args.deployment, args.progress_file, args.stall_seconds
    )
    deadline = time.monotonic() + args.timeout_seconds
    try:
        run(
            CLI(args.workspace, args.deployment, progress, deadline).call,
            progress,
            deadline,
            args.poll_seconds,
        )
    except (SetupError, OSError, KeyboardInterrupt) as exc:
        progress.emit(
            "incomplete",
            reason=str(exc) or "Interrupted",
            next_action="Inspect or resume this deployment; setup failure does not clean up capacity",
        )
        return 2
    finally:
        if progress.stream:
            progress.stream.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
