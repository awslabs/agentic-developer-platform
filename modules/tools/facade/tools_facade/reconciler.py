"""Independently scheduled, bounded execution cleanup."""

import base64
import hashlib
import json
import os
import re
import time

import boto3
from botocore.config import Config

from tools_facade.encoding import canonical
from tools_facade.executions import ExecutionStore


class CleanupDeadline(Exception):
    """The tick cannot start another request within its remaining window."""


class CleanupWindow:
    # Leave five seconds before the CronJob's hard termination. Socket timeouts
    # bound individual waits, not DNS/credential lookup or total request time;
    # Kubernetes remains the final bound on a stuck process.
    SECONDS = 45
    TIMEOUTS = {"dynamodb": (0.5, 1.5), "kms": (0.5, 2), "lambda": (1, 30)}
    PROVIDER_SECONDS = 38  # Claim, sign, invoke and persist the outcome.

    def __init__(self, monotonic=None):
        self.clock = monotonic or time.monotonic
        self.deadline = self.clock() + self.SECONDS
        self.clients = {}

    def permits(self, seconds):
        return self.deadline - self.clock() >= seconds

    def client(self, service):
        if service not in self.clients:
            connect, read = self.TIMEOUTS[service]
            client = boto3.client(service, region_name=os.environ["AWS_REGION"], config=Config(
                connect_timeout=connect, read_timeout=read,
                retries={"total_max_attempts": 1, "mode": "standard"}))
            self.clients[service] = _WindowClient(self, client, connect + read)
        return self.clients[service]


class _WindowClient:
    def __init__(self, window, client, seconds):
        self.window, self.client, self.seconds = window, client, seconds

    def __getattr__(self, name):
        method = getattr(self.client, name)

        def call(**kwargs):
            if not self.window.permits(self.seconds):
                raise CleanupDeadline()
            return method(**kwargs)

        return call


def stop_provider(item, *, window=None):
    root = item["tool"]["S"]
    if root not in {"browser___start", "code_interpreter___start"} or item["state"]["S"] != "closing":
        raise ValueError("Unsupported cleanup family")
    region = os.environ["AWS_REGION"]
    account = os.environ["ADP_TOOLS_ACCOUNT_ID"]
    environment = os.environ["ADP_TOOLS_ENVIRONMENT"]
    function = os.environ["ADP_TOOLS_CLEANUP_LAMBDA_ARN"]
    role = os.environ["ADP_TOOLS_RECONCILER_ROLE_ARN"]
    key = os.environ["ADP_TOOLS_RECONCILER_KEY_ARN"]
    if (function != f"arn:aws:lambda:{region}:{account}:function:adp-{environment}-shared-tools-shared" or
            role != f"arn:aws:iam::{account}:role/adp-{environment}-role-tools-reconciler" or
            not re.fullmatch(rf"arn:aws:kms:{re.escape(region)}:{account}:key/[0-9a-f-]{{36}}", key)):
        raise ValueError("Invalid cleanup provider configuration")
    identifier = item["execution_id"]["S"]
    binding = item["binding"]["S"]
    if binding == "human":
        run_id, workload_id = None, None
    elif binding.startswith("run:") and len(binding.split(":")) == 3:
        _, run_id, workload_id = binding.split(":")
        if not run_id or not workload_id:
            raise ValueError("Invalid cleanup binding")
    else:
        raise ValueError("Invalid cleanup binding")
    tool = root.replace("___start", "___execution_close").replace("code_interpreter___", "code-interpreter___")
    arguments = {"execution_id": identifier}
    now = int(time.time())
    claims = {"caller_role_arn": role, "cleanup_reconcile": True,
              "principal": {"tenant_id": item["tenant_id"]["S"], "team_id": item["team_id"]["S"],
                            "user_id": item["owner_id"]["S"]},
              "root_human_id": item["owner_id"]["S"], "run_id": run_id, "workload_id": workload_id,
              "run_expires_at": None, "receipt_id": "cleanup-" + identifier, "connection_scopes": [],
              "method": "tools/call", "tool": tool,
              "arguments_sha256": hashlib.sha256(canonical(arguments)).hexdigest(),
              "issued_at": now, "expires_at": now + 30}
    window = window or CleanupWindow()
    signature = window.client("kms").sign(
        KeyId=key, Message=canonical(claims), MessageType="RAW", SigningAlgorithm="RSASSA_PSS_SHA_256")
    assertion = base64.urlsafe_b64encode(canonical({"claims": claims,
        "signature": base64.urlsafe_b64encode(signature["Signature"]).decode().rstrip("=")})).decode().rstrip("=")
    context = base64.b64encode(canonical({"custom": {"bedrockAgentCoreToolName": tool}})).decode()
    reply = window.client("lambda").invoke(
        FunctionName=function, InvocationType="RequestResponse", ClientContext=context,
        Payload=canonical({**arguments, "adp_assertion": assertion}))
    try:
        content = reply["Payload"].read(16385)
    finally:
        reply["Payload"].close()
    if len(content) > 16384 or reply.get("FunctionError"):
        raise ValueError("Cleanup provider response unavailable")
    result = json.loads(content)
    if not isinstance(result, dict) or not isinstance(result.get("result"), dict):
        raise ValueError("Cleanup provider result unavailable")
    return result["result"]


def run_once(store=None, *, max_records=50, stop_provider=None, window=None):
    if type(max_records) is not int or not 1 <= max_records <= 50:
        raise ValueError("cleanup batch must contain 1 to 50 records")
    window = window or CleanupWindow()
    summary = {"selected": 0, "processed": 0, "deferred": 0, "deadline_reached": False}
    if not window.permits(4):
        summary["deadline_reached"] = True
        return summary
    try:
        store = store or ExecutionStore(client=window.client("dynamodb"))
        due = store.due_cleanup(max_records)
    except CleanupDeadline:
        summary["deadline_reached"] = True
        return summary
    for item in due:
        summary["selected"] += 1
        state = item.get("state", {}).get("S")
        provider = (state == "closing" and stop_provider is not None and
                    item.get("tool", {}).get("S") in {"browser___start", "code_interpreter___start"})
        if not window.permits(window.PROVIDER_SECONDS if provider else 4):
            # No claim/attempt is written for work we have not started. Later
            # cheap rows may still fit even when another provider call cannot.
            summary["deferred"] += 1
            summary["deadline_reached"] = True
            continue
        try:
            if state == "closed":
                store.repair_terminal_due(item)
            else:
                resumed = store.resume_cleanup(item)
                if resumed and state != "active":
                    if resumed.get("tool", {}).get("S") == "websearch___search":
                        store.confirm_due_search(resumed)
                    elif stop_provider is None:
                        store.cleanup_outcome(resumed, "provider_unavailable")
                    else:
                        try:
                            evidence = stop_provider(resumed)
                        except CleanupDeadline:
                            raise
                        except Exception:
                            store.cleanup_outcome(resumed, "provider_error")
                        else:
                            if not store.confirm_due_provider(resumed, evidence):
                                store.cleanup_outcome(resumed, "provider_unknown")
            summary["processed"] += 1
        except CleanupDeadline:
            # resume_cleanup already preserved unknown outcome and retry time
            # for any started work. Never replace uncertainty with completion.
            summary["deadline_reached"] = True
            break
    return summary


def main():
    window = CleanupWindow()
    result = run_once(max_records=int(os.environ.get("ADP_TOOLS_CLEANUP_BATCH_SIZE", "50")),
                      stop_provider=lambda item: stop_provider(item, window=window), window=window)
    print(json.dumps(result, sort_keys=True))


if __name__ == "__main__":
    main()
