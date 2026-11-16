"""Select current validation outcomes using canonical, serial Task turn order.

Tool keys are hashes and receipt timestamps have second precision. Neither is
an ordering authority. The server commits each unique turn number with the Task
counter, and a tool claim binds exactly one confirmed model call to that turn.
"""

from __future__ import annotations

import hashlib
import json

from src.agentauth.task_tool_policy import codex_tool_name
from src.agentauth.task_turns import TaskTurnStore
from src.tasks.records import model_operation_sort_key, payload_digest, task_ops_partition, task_turns_partition, turn_sort_key
from src.tasks.store import TaskStoreError


def _same_attempt(row, identity):
    return (
        isinstance(row, dict)
        and type(row.get("generation")) is int
        and all(row.get(key) == getattr(identity, key) for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id"))
        and row.get("scope") == {"tenant": identity.tenant, "canonical_principal": identity.canonical_principal}
    )


def latest_validation_results(repository, *, identity, entries):
    """Select from already verified (journal row, result, artifact) entries.

    All receipts must first pass the ordinary identity, outcome and artifact gates,
    including earlier failures. This read-only selection changes no journal data.
    """
    if not entries:
        return []
    try:
        turns = TaskTurnStore(repository).list_turns(identity.task_id)
        by_id, numbers = {}, set()
        for turn in turns:
            number, turn_id = turn.get("turn_number"), turn.get("turn_id")
            if (
                not _same_attempt(turn, identity)
                or type(number) is not int
                or number < 1
                or turn.get("event_id") != task_turns_partition(identity.task_id)
                or turn.get("arrived_at") != turn_sort_key(number)
                or turn.get("record_type") != "TASK_TURNS"
                or turn.get("transcript_version") != number + 1
                or turn_id in by_id
                or number in numbers
            ):
                raise ValueError()
            model_operation_sort_key(turn_id)  # Validate the immutable UUID join.
            by_id[turn_id] = number
            numbers.add(number)
        if numbers != set(range(1, len(turns) + 1)):
            raise ValueError()

        selected, seen_numbers, seen_calls = {}, set(), set()
        partition = task_ops_partition(identity.task_id)
        for row, result, artifact in entries:
            number = by_id[row["turn_id"]]
            call_id = row["call_id"]
            if (
                not _same_attempt(row, identity)
                or row.get("event_id") != partition
                or row.get("arrived_at") != "TOOL#" + hashlib.sha256(call_id.encode()).hexdigest()
                or row.get("record_type") != "TASK_OPS"
                or number in seen_numbers
                or call_id in seen_calls
            ):
                raise ValueError()
            seen_numbers.add(number)
            seen_calls.add(call_id)
            key = model_operation_sort_key(row["turn_id"])
            model = repository._get(partition, key)
            if (
                not _same_attempt(model, identity)
                or model.get("event_id") != partition
                or model.get("arrived_at") != key
                or model.get("record_type") != "TASK_OPS"
                or model.get("turn_id") != row["turn_id"]
                or model.get("operation_status") != "confirmed"
                or model.get("automatic_replay_permitted") is not False
            ):
                raise ValueError()
            calls = [item for item in model["responses_response"]["output"] if item.get("type") == "function_call"]
            if len(calls) != 1:
                raise ValueError()
            call = calls[0]
            if (
                call.get("call_id") != call_id
                or call.get("namespace") != "mcp__adp"
                or call.get("name") != codex_tool_name("validation.run")
                or payload_digest(json.loads(call["arguments"])) != payload_digest(json.loads(row["arguments_json"]))
            ):
                raise ValueError()
            group = (result["check"], result["specificationDigest"], result["commit"], result.get("tree"))
            if group not in selected or number > selected[group][0]:
                selected[group] = (number, (row, result, artifact))
        return [entry for _, entry in sorted(selected.values(), key=lambda item: item[0])]
    except (KeyError, ValueError, TypeError, AttributeError):
        raise TaskStoreError("Validation execution order is missing, ambiguous, or invalid") from None
