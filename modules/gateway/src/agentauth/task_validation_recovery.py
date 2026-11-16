"""Recognize a cancelled isolated validation whose tool response was lost.

This is only a read-side classification for a new, linked Task. The original
tool stays pending and has no result usable as model history. Cancellation is
accepted only from the validation service's owner-fenced settlement, emitted
after its executor has returned and recovered its isolated workload.
"""

import hashlib
import json
import re
from uuid import UUID

import rfc8785

from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import payload_digest, task_ops_partition, task_partition


def _uuid(value):
    parsed = UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Invalid native validation identity")


def cancelled_validation_tool(*, task, grant, operations, tools, jobs):
    """Require one original validation call and one actually executed, cancelled job.

    The caller separately requires confirmed Task/queue/capacity stop, closed
    validation inventory, no publication/completion, and settled accounting.
    No row is changed and no native operation is replayed by this classifier.
    """
    validation_tools = [row for row in operations if row.get("tool") == "validation.run"]
    if len(tools) != 1 or len(validation_tools) != 1 or tools[0] != validation_tools[0] or len(jobs) != 1:
        raise ValueError("Cancelled validation recovery requires a singular call and job")
    tool, job = tools[0], jobs[0]
    identity = {key: task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")} | task["scope"]
    if (
        tool.get("operation_status") != "pending"
        or tool.get("automatic_replay_permitted") is not False
        or any(key in tool for key in ("content", "is_error", "completed_at", "result"))
        or tool.get("schema_version") != "1.0"
        or tool.get("record_type") != "TASK_OPS"
        or tool.get("event_id") != task_ops_partition(task["task_id"])
        or tool.get("arrived_at") != "TOOL#" + hashlib.sha256(tool["call_id"].encode()).hexdigest()
    ):
        raise ValueError("Original pending validation tool differs")
    _uuid(tool["owner_token"])
    binding = {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    if tool.get("request_digest") != payload_digest(binding):
        raise ValueError("Original tool request binding differs")
    arguments = json.loads(tool["arguments_json"])
    if (
        not isinstance(arguments, dict)
        or set(arguments) != {"check", "commit"}
        or rfc8785.dumps(arguments).decode() != tool["arguments_json"]
        or not isinstance(arguments["check"], str)
        or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_.-]{0,63}", arguments["check"])
        or not isinstance(arguments["commit"], str)
        or not re.fullmatch(r"[a-f0-9]{40}", arguments["commit"])
    ):
        raise ValueError("Original validation arguments differ")
    models = [row for row in operations if row["arrived_at"].startswith("MODEL#") and row.get("turn_id") == tool["turn_id"]]
    if len(models) != 1 or models[0].get("operation_status") != "confirmed" or models[0].get("handoff") != "confirmed":
        raise ValueError("Validation model call is not confirmed")
    calls = [call for call in models[0].get("responses_response", {}).get("output", []) if call.get("type") == "function_call"]
    if (
        len(calls) != 1
        or any(
            calls[0].get(key) != value
            for key, value in {
                "call_id": tool["call_id"],
                "namespace": "mcp__adp",
                "name": codex_tool_name("validation.run"),
            }.items()
        )
        or rfc8785.dumps(json.loads(calls[0]["arguments"])) != rfc8785.dumps(arguments)
    ):
        raise ValueError("Validation does not match its serial model call")
    frozen = grant.get("repository_binding") or {}
    checks = frozen.get("binding", {}).get("validation_checks", [])
    selected = [check for check in checks if check.get("name") == arguments["check"]]
    admitted = [entry for entry in grant.get("harness", {}).get("tools", []) if entry.get("permission") == "validation.run"]
    if (
        "validation.run" not in task.get("tool_grants", [])
        or "validation.run" not in grant.get("tool_grants", [])
        or len(admitted) != 1
        or admitted[0].get("definition", {}).get("name") != codex_tool_name("validation.run")
        or len(selected) != 1
        or not re.fullmatch(r"[^\s@]+@sha256:[a-f0-9]{64}", selected[0].get("image", ""))
        or isinstance(selected[0].get("timeout_seconds"), bool)
        or int(selected[0].get("timeout_seconds", 0)) != selected[0].get("timeout_seconds", 0)
        or not 1 <= selected[0].get("timeout_seconds", 0) <= 120
    ):
        raise ValueError("Validation was not admitted for the isolated service")
    sources = [row for row in operations if row["arrived_at"].startswith("SOURCE#")]
    source_binding = {"identity": identity, "repository_binding": frozen}
    if (
        len(sources) != 1
        or sources[0].get("event_id") != task_ops_partition(task["task_id"])
        or sources[0].get("arrived_at") != "SOURCE#" + payload_digest(source_binding)
        or sources[0].get("record_type") != "TASK_SOURCE"
        or sources[0].get("schema_version") != "1.0"
        or sources[0].get("binding") != source_binding
        or not re.fullmatch(r"[a-f0-9]{40}", sources[0].get("commit", ""))
        or frozen.get("binding", {}).get("source_revision") not in (None, sources[0]["commit"])
    ):
        raise ValueError("Original source receipt is not confirmed")
    required = {
        "event_id",
        "arrived_at",
        "identity",
        "operation_id",
        "request",
        "request_digest",
        "phase",
        "created_at",
        "started_at",
        "owner_token",
        "settled_at",
        "result",
        "result_digest",
        "delivered_at",
        "delivery_count",
    }
    if (
        set(job) != required
        or job["identity"] != identity
        or job["event_id"] != task_partition(task["task_id"])
        or job["arrived_at"] != "VALIDATION#" + job["operation_id"]
        or job["phase"] != "cancelled"
        or job["result"] is not None
        or job["result_digest"] != payload_digest(None)
        or job["request_digest"] != payload_digest({"identity": identity, "request": job["request"]})
    ):
        raise ValueError("Validation lacks its exact cancelled settlement")
    _uuid(job["operation_id"])
    _uuid(job["owner_token"])
    times = [job[key] for key in ("created_at", "delivered_at", "started_at", "settled_at")]
    if any(isinstance(value, bool) or int(value) != value or value <= 0 for value in times) or times != sorted(times):
        raise ValueError("Validation settlement time order differs")
    if isinstance(job["delivery_count"], bool) or int(job["delivery_count"]) != job["delivery_count"] or not 1 <= job["delivery_count"] <= 3:
        raise ValueError("Validation delivery count differs")
    request = job["request"]
    if (
        set(request) != {"check", "artifact_id", "content_sha256", "byte_length"}
        or request["check"] != arguments["check"]
        or not isinstance(request["artifact_id"], str)
        or not request["artifact_id"].startswith("art_")
        or not re.fullmatch(r"[a-f0-9]{64}", request["content_sha256"])
        or isinstance(request["byte_length"], bool)
        or int(request["byte_length"]) != request["byte_length"]
        or not 1 <= request["byte_length"] <= 262144
    ):
        raise ValueError("Cancelled validation request binding differs")
    _uuid(request["artifact_id"][4:])
