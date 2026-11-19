"""Audited historical closure of an impossible, stopped board-update batch.

Unknown output stays unknown. This maintenance path records a separate proof of
no committed board effect; it neither manufactures a rejection receipt nor
replays/resumes a Task. Only successor eligibility may consume the audit.
"""

from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from datetime import UTC, datetime
from uuid import UUID

import rfc8785
from pydantic import ValidationError

from src.agentauth.task_board_read_recovery import _condition
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.artifact_retention import validate_retention_marker
from src.tasks.board import BoardDefinition, BoardItem, BoardSnapshot, BoardUpdate, report_data
from src.tasks.records import (
    base_item,
    event_sort_key,
    payload_digest,
    report_sort_key,
    task_events_partition,
    task_ops_partition,
    task_partition,
    task_report_partition,
)
from src.tasks.store import _serialize, _serialize_authority

CONTRACT = "task-board-update-pretransaction-invalid-transition-v1"
SOURCE_HASHES = {
    "worker": {
        "app/lib/task_run_client.py": "3d4a4a5bc68d088ae07b4cc9b94a935f055a505707377f241558cec908a8ea6f",
        "app/lib/task_codex_tools.py": "32a2712a4ff61735cb87f0bc2a664b6a9289a8ee12037b487a075085118e34b5",
    },
    "gateway": {
        "app/src/tasks/internal_artifacts.py": "866f05744f714b75bfdaac3c84b287180d5ea28aada39ccdca73a3fe4b9a6dbc",
        "app/src/tasks/internal_board.py": "2ce34e95301c2d659af27cc4f2e33d15f1e59c9a87917babe55faa1bae0c50d0",
        "app/src/tasks/board.py": "0833f152bb3394eb5a1d17c8400e816c38037dd3ae377e64a9244ba0efeb24a2",
        "app/src/tasks/store.py": "04f5c403eb45576c31b094c0941bcadba1f3c5d9dd4f23fceca9bcd89e881819",
        "app/src/tasks/records.py": "ac7e689b77d80ca19eadb4d023ef511d88ffa8ccdcf7a6fc2619d0a8bf25317e",
        "app/src/agentauth/task_tool_receipts.py": "53fa4480b3e6eb7e87490c20f1e062461e8817c81f1b422a9ce027a91e4663c0",
        "app/src/agentauth/task_model.py": "5acb9d9c0df938e021b0efecdbeb9afededcbd31de1f85275ec454bb7868dae6",
    },
}
SCHEMA_CONTRACT = "task-board-update-pretransaction-invalid-schema-v1"
SCHEMA_SOURCE_HASHES = {
    "worker": {
        "app/lib/task_run_client.py": "537c2a52f1209a3239fceeea316db63ce6f1ced290bf5e37ec4c7aa375153c1d",
        "app/lib/task_codex_tools.py": "9026e545f7a1deef2441fbaaae137d95a4239a869abcf86ad21f8be046235c70",
    },
    "gateway": SOURCE_HASHES["gateway"]
    | {
        "app/src/tasks/internal_artifacts.py": "bc8888967ebb35cfa406690acfef7229fa3606c13e0b8098e18b0adb7cfa1998",
        "app/src/tasks/internal_board.py": "e55e78a5485e848ba00972e5b4633c3a2c359b309e507d9f6988b62d50eabd7f",
        "app/src/tasks/store.py": "d5c6288ae1a3f9ccb8f970dbdc2477669eaf9e79299f59dfb58a4de8ce8bd48d",
        "app/src/agentauth/task_model.py": "532376bbfc61c0a023ab0bd80f3dff59837828c06b6d778db8ffa04d49a37f44",
    },
}


ARTIFACT_CONTRACT = "task-artifact-read-malformed-digest-v1"
ARTIFACT_SOURCE_HASHES = {
    "worker": {
        "app/lib/task_run_client.py": "537c2a52f1209a3239fceeea316db63ce6f1ced290bf5e37ec4c7aa375153c1d",
        "app/lib/task_codex_tools.py": "9026e545f7a1deef2441fbaaae137d95a4239a869abcf86ad21f8be046235c70",
    },
    "gateway": {
        "app/src/tasks/internal_artifacts.py": "bc8888967ebb35cfa406690acfef7229fa3606c13e0b8098e18b0adb7cfa1998",
        "app/src/tasks/internal_board.py": "749294b3af3a5a60d4a3517dddfe510fc1a5419204d26e0cb23c40912c180bf8",
        "app/src/tasks/board.py": "03df7e563e590b275f48f00c5c3c207a2c95f324d119224671f27aae6f8699c8",
        "app/src/tasks/records.py": "ac7e689b77d80ca19eadb4d023ef511d88ffa8ccdcf7a6fc2619d0a8bf25317e",
        "app/src/tasks/store.py": "d5c6288ae1a3f9ccb8f970dbdc2477669eaf9e79299f59dfb58a4de8ce8bd48d",
        "app/src/agentauth/task_tool_receipts.py": "53fa4480b3e6eb7e87490c20f1e062461e8817c81f1b422a9ce027a91e4663c0",
        "app/src/agentauth/task_model.py": "532376bbfc61c0a023ab0bd80f3dff59837828c06b6d778db8ffa04d49a37f44",
    },
}


VALIDATION_CONTRACT = "task-validation-unadmitted-check-before-executor-v1"
VALIDATION_SOURCE_HASHES = {
    "gateway": {
        "app/src/agentauth/task_tool_receipts.py": "53fa4480b3e6eb7e87490c20f1e062461e8817c81f1b422a9ce027a91e4663c0",
        "app/src/tasks/internal_artifacts.py": "bc8888967ebb35cfa406690acfef7229fa3606c13e0b8098e18b0adb7cfa1998",
        "app/src/tasks/internal_board.py": "5279cba11d543244f8797464dc9e831f07b7ef878750eea280b62a5a471aa4e7",
        "app/src/tasks/store.py": "d5c6288ae1a3f9ccb8f970dbdc2477669eaf9e79299f59dfb58a4de8ce8bd48d",
    },
    "worker": {
        "app/lib/codex_validation_tool.py": "c6741623703a9b06b16e5b10e8fc9730cbb09a72b09ac046946b6cf7989e3ee8",
        "app/lib/task_board_milestones.py": "a236e81f8242d3f0b5d1eb99369e628ec9a879e0df65e064994ff4e74e351894",
        "app/lib/task_codex_tools.py": "f82173a2dfe20977d4680acf2b3ed1a42492f0c4eb614c235bfefd1fdb47b3b0",
        "app/lib/task_run_client.py": "2c05515840d57981e31d7d84a964aa5d4c802de53ecd1c93b770884072723358",
    },
}


def contract_sources(contract):
    if contract == VALIDATION_CONTRACT:
        return VALIDATION_SOURCE_HASHES
    if contract == ARTIFACT_CONTRACT:
        return ARTIFACT_SOURCE_HASHES
    if contract == CONTRACT:
        return SOURCE_HASHES
    if contract == SCHEMA_CONTRACT:
        return SCHEMA_SOURCE_HASHES
    raise ValueError("Unrecognized historical board rejection contract")


_IDENTITY = ("task_id", "invocation_id", "generation", "runtime_attempt_id", "scope")
_DIGEST = re.compile(r"[a-f0-9]{64}")


def audit_key(call_id, tool="task_board.update"):
    prefix = {"task_artifacts.read": "ARTIFACT_READ_RECOVERY#", "validation.run": "VALIDATION_INPUT_RECOVERY#"}.get(tool, "BOARD_UPDATE_RECOVERY#")
    return prefix + hashlib.sha256(call_id.encode()).hexdigest()


def _time(value):
    if not isinstance(value, str) or not re.fullmatch(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z", value):
        raise ValueError("Historical operation time is invalid")
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=UTC)


def _owner(value):
    parsed = UUID(value)
    if parsed.version != 4 or str(parsed) != value:
        raise ValueError("Historical operation owner is invalid")


def _history(repository, task_id):
    from src.agentauth.task_recovery_eligibility import _inventory

    return (
        _inventory(repository, table=repository.table_name, partition=task_events_partition(task_id)),
        _inventory(repository, table=repository.table_name, partition=task_report_partition(task_id)),
    )


def _read(repository, task_id, validation_table):
    from src.agentauth.task_board_read_recovery import _read as read_native

    return (*read_native(repository, task_id, validation_table), *_history(repository, task_id))


def _verify_history(task, events, reports, command):
    """Every committed batch has a revision, event and report in one transaction."""
    if not events or len(events) != task.get("event_sequence"):
        raise ValueError("Native event inventory is incomplete")
    for sequence, event in enumerate(events, 1):
        if (
            event.get("event_id") != task_events_partition(task["task_id"])
            or event.get("arrived_at") != event_sort_key(sequence)
            or event.get("sequence") != sequence
            or event.get("task_event_id") != f"{task['task_id']}:{sequence}"
            or any(event.get(key) != task.get(key) for key in _IDENTITY if key != "runtime_attempt_id")
            or event.get("runtime_attempt_id") not in (None, task["runtime_attempt_id"])
        ):
            raise ValueError("Native event identity or sequence differs")
    terminal = events[-1]
    if (
        terminal.get("type") != "task.failed"
        or terminal.get("task_event_id") != task["terminal_event_id"]
        or terminal.get("runtime_attempt_id") != task["runtime_attempt_id"]
        or terminal.get("data", {}).get("status") != "failed"
        or terminal.get("data", {}).get("version", 0) > task["version"]
    ):
        raise ValueError("Native terminal event differs from the stopped Task")
    board_events = [event for event in events if event.get("type") == "board.item.updated"]
    if [event.get("data", {}).get("board_revision") for event in board_events] != list(range(2, task["task_board"]["revision"] + 1)):
        raise ValueError("Committed board revisions are incomplete or exceed the stopped board")
    current = {item["id"]: item for item in task["task_board"]["items"]}
    last_items = {}
    for event in board_events:
        if event.get("runtime_attempt_id") != task["runtime_attempt_id"]:
            raise ValueError("Committed board event belongs to another attempt")
        items = event["data"].get("board_items")
        if not isinstance(items, list) or not items or len({item["id"] for item in items}) != len(items):
            raise ValueError("Committed board event items are incomplete")
        for item in items:
            if item["id"] not in current:
                raise ValueError("Committed board event names an unadmitted item")
            last_items[item["id"]] = item
    if any(current[key] != item for key, item in last_items.items()):
        raise ValueError("Stopped board differs from its last committed events")
    rejected_digest = payload_digest(
        {**{key: task[key] for key in _IDENTITY if key != "scope"}, "event_type": "board.item.updated", "producer_timestamp": None, "data": command}
    )
    reported = {}
    for report in reports:
        sequence = report.get("sequence")
        if (
            report.get("event_id") != task_report_partition(task["task_id"])
            or report.get("arrived_at") != report_sort_key(generation=task["generation"], report_id=report.get("report_id"))
            or any(report.get(key) != task.get(key) for key in _IDENTITY)
            or type(sequence) is not int
            or not 1 <= sequence <= len(events)
            or sequence in reported
            or report.get("event_type") != events[sequence - 1]["type"]
            or report.get("task_event_id") != events[sequence - 1]["task_event_id"]
            or not _DIGEST.fullmatch(report.get("report_digest", ""))
            or report["report_digest"] == rejected_digest
        ):
            raise ValueError("Native report inventory conflicts with the no-effect proof")
        reported[sequence] = report
    if any(event["sequence"] not in reported for event in board_events):
        raise ValueError("Committed board event lacks its atomic native report")
    return {
        "event_count": len(events),
        "events_sha256": payload_digest(events),
        "report_count": len(reports),
        "reports_sha256": payload_digest(reports),
        "rejected_report_digest": rejected_digest,
        "terminal_event_sha256": payload_digest(terminal),
    }


def _basis(task, grant, operations, validation, events, reports):
    from src.agentauth.task_recovery_eligibility import stopped_source_preparations

    if (
        task.get("state") != "failed"
        or task.get("recovery_required") is not False
        or task.get("queue_ack_status") != "confirmed"
        or (task.get("child_exit") or {}).get("confirmed") is not True
        or not task.get("terminal_event_id")
        or not _DIGEST.fullmatch(task.get("finalize_digest", ""))
        or type(task.get("version")) is not int
        or grant.get("execution_capacity_released") is not True
        or any(grant.get(key) != task.get(key) for key in _IDENTITY[:-1])
        or any(grant.get(key) != task["scope"].get(key) for key in ("tenant", "canonical_principal"))
        or grant.get("pk") != "TENANT#" + task["scope"]["tenant"]
        or grant.get("sk") != f"TASK_RUN#{task['invocation_id']}#GEN#{task['generation']:010d}"
        or task.get("committed_result_refs")
    ):
        raise ValueError("Exact failed Task stop, owner and released grant are required")
    if "artifact_retention" in task and validate_retention_marker(task)["status"] != "complete":
        raise ValueError("Terminal artifact retention must be complete")
    preparations = stopped_source_preparations(task, grant, operations)
    if any(row["operation_status"] != "confirmed" for row in preparations):
        raise ValueError("Repository source preparation must already be confirmed")
    original = [
        row
        for row in operations
        if not row["arrived_at"].startswith(("BOARD_UPDATE_RECOVERY#", "ARTIFACT_READ_RECOVERY#", "VALIDATION_INPUT_RECOVERY#"))
    ]
    if any(row not in preparations and not row["arrived_at"].startswith(("MODEL#", "TOOL#", "SOURCE#")) for row in original):
        raise ValueError("Unsupported or published Task operation inventory")
    models = [row for row in original if row["arrived_at"].startswith("MODEL#")]
    tools = [row for row in original if row["arrived_at"].startswith("TOOL#")]
    unresolved = [row for row in models + tools if row.get("operation_status") != "confirmed"]
    if len(unresolved) != 1:
        raise ValueError("Exactly one unconfirmed serial board update is required")
    tool = unresolved[0]
    artifact_read = tool.get("tool") == "task_artifacts.read"
    validation_input = tool.get("tool") == "validation.run"
    tool_name = "validation.run" if validation_input else "task_artifacts.read" if artifact_read else "task_board.update"
    if (
        tool.get("tool") != tool_name
        or tool.get("operation_status") != "unknown"
        or tool.get("content") is not None
        or tool.get("is_error") is not False
        or tool.get("automatic_replay_permitted") is not False
        or not isinstance(tool.get("call_id"), str)
        or not 1 <= len(tool["call_id"]) <= 200
    ):
        raise ValueError("Only the untouched unknown board-update receipt may be closed")
    for row in models + tools:
        if any(row.get(key) != task.get(key) for key in _IDENTITY) or row.get("event_id") != task_ops_partition(task["task_id"]):
            raise ValueError("Operation identity differs from the stopped attempt")
        _owner(row["owner_token"])
        if _time(row["claimed_at"]) > _time(row["completed_at"]) or _time(row["completed_at"]) > _time(tool["completed_at"]):
            raise ValueError("Operations are not conclusively stopped before the unknown update")
    for model in models:
        if (
            model.get("handoff") != "confirmed"
            or not model.get("provider_request_id")
            or not isinstance(model.get("usage"), dict)
            or model.get("reservation_status") not in {"settled", "not_reserved"}
            or model.get("usage_logged") is not True
            or model.get("pricing_decision", {}).get("confidence") != "verified"
        ):
            raise ValueError("Every model call must already have confirmed usage and accounting")
    matched = [model for model in models if model.get("turn_id") == tool.get("turn_id")]
    if len(matched) != 1:
        raise ValueError("Original model response is not singular")
    model = matched[0]
    if model.get("arrived_at") != "MODEL#" + tool["turn_id"]:
        raise ValueError("Original model row key differs")
    calls = [call for call in model.get("responses_response", {}).get("output", []) if call.get("type") == "function_call"]
    if len(calls) != 1 or any(
        calls[0].get(key) != value for key, value in {"call_id": tool["call_id"], "namespace": "mcp__adp", "name": codex_tool_name(tool_name)}.items()
    ):
        raise ValueError("Unknown update does not match one serial confirmed model call")
    arguments = json.loads(tool["arguments_json"])
    schema_errors = []
    if validation_input:
        from adp_platform_common.task_validation import check_rejection

        from src.agentauth.task_repository_policy import TaskRepositoryBinding

        frozen = grant.get("repository_binding")
        if not isinstance(frozen, dict) or set(frozen) != {"alias", "binding"}:
            raise ValueError("Validation repository grant is unavailable")
        enrolled = TaskRepositoryBinding.model_validate(frozen["binding"])
        # This pre-executor guard is defined by the historical image below.
        # A present check, invalid commit, or missing policy is not proof.
        check_rejection(
            attempt={"run": {key: task[key] for key in _IDENTITY[:3]}, "runtime_attempt_id": task["runtime_attempt_id"]},
            payload=arguments,
            allowed_checks=[check.name for check in enrolled.validation_checks],
        )
        command = arguments
    elif artifact_read:
        command = arguments
        if (
            not isinstance(arguments, dict)
            or set(arguments) != {"artifact_id", "content_sha256", "pointer", "offset", "limit"}
            or not isinstance(arguments["content_sha256"], str)
            or not 1 <= len(arguments["content_sha256"]) <= 200
            or _DIGEST.fullmatch(arguments["content_sha256"])
            or arguments["artifact_id"] not in task.get("artifact_ids", [])
            or arguments["pointer"] != ""
            or type(arguments["offset"]) is not int
            or not 0 <= arguments["offset"] <= 1048576
            or type(arguments["limit"]) is not int
            or not 1 <= arguments["limit"] <= 12288
        ):
            raise ValueError("Only an attached artifact read with a malformed digest can be reconciled")
        refs = [ref for item in task.get("task_board", {}).get("items", []) for ref in item.get("input_refs", [])]
        matches = {ref.get("content_sha256", "") for ref in refs if ref.get("artifact_id") == arguments["artifact_id"]}
        if len(matches) != 1 or not _DIGEST.fullmatch(next(iter(matches))):
            raise ValueError("Original immutable input artifact digest is unavailable")
    else:
        if not isinstance(arguments, dict) or set(arguments) != {"expected_revision", "updates"}:
            raise ValueError("Historical board request envelope differs")
        schema_errors = []
        try:
            command = BoardUpdate.model_validate(arguments).model_dump()
        except ValidationError as exc:
            # This exact historical implementation validates this model before any
            # evidence reads or append_report. Only its known SHA-256 pattern is
            # recognized here; future schema changes cannot retroactively establish
            # a no-effect proof for a formerly valid request.
            command = report_data(arguments)
            schema_errors = [{"loc": list(error["loc"]), "type": error["type"]} for error in exc.errors()]
            corrected_shape = deepcopy(arguments)
            for error in schema_errors:
                loc = error["loc"]
                if (
                    error["type"] != "string_pattern_mismatch"
                    or len(loc) != 5
                    or loc[0] != "updates"
                    or type(loc[1]) is not int
                    or loc[2] != "evidence_refs"
                    or type(loc[3]) is not int
                    or loc[4] != "content_sha256"
                ):
                    raise ValueError("Unsupported historical schema rejection") from None
                ref = corrected_shape["updates"][loc[1]]["evidence_refs"][loc[3]]
                if not isinstance(ref["content_sha256"], str) or _DIGEST.fullmatch(ref["content_sha256"]):
                    raise ValueError("Historical evidence digest is not malformed") from None
                ref["content_sha256"] = "0" * 64
            # Prove that the rest of the request conforms. These placeholder values
            # never enter the bound command, artifact store, audit tool or Task.
            BoardUpdate.model_validate(corrected_shape)
    if rfc8785.dumps(arguments).decode() != tool["arguments_json"] or rfc8785.dumps(json.loads(calls[0]["arguments"])) != rfc8785.dumps(arguments):
        raise ValueError("Original model and tool arguments differ")
    binding = {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    if tool.get("request_digest") != payload_digest(binding) or tool["arrived_at"] != "TOOL#" + hashlib.sha256(tool["call_id"].encode()).hexdigest():
        raise ValueError("Original tool request hash differs")
    manifest = model.get("model_input_transport") or {}
    if (
        set(manifest) != {"version", "byte_length", "content_sha256"}
        or type(manifest["version"]) is not int
        or manifest["version"] != 1
        or type(manifest["byte_length"]) is not int
        or not 0 < manifest["byte_length"] <= 1048576
        or not _DIGEST.fullmatch(model.get("request_digest", ""))
        or manifest["content_sha256"] != model["request_digest"]
    ):
        raise ValueError("Original model input manifest and request hash differ")
    board = BoardSnapshot.model_validate(task.get("task_board")).model_dump()
    if board != task["task_board"]:
        raise ValueError("Stored board is incomplete; schema defaults cannot establish historical state")
    BoardDefinition.model_validate(
        {
            "schema_version": board["schema_version"],
            "kind": "task_board",
            "title": board["title"],
            "acceptance_criteria": board["acceptance_criteria"],
            "items": [{key: item[key] for key in BoardItem.model_fields} for item in board["items"]],
        }
    )
    if not (artifact_read or validation_input) and (
        type(command["expected_revision"]) is not int or board["revision"] != command["expected_revision"]
    ):
        raise ValueError("Board revision differs from the uncommitted request")
    items = {item["id"]: item for item in board["items"]}
    impossible = (
        []
        if schema_errors or artifact_read or validation_input
        else [
            change["item_id"]
            for change in command["updates"]
            if items.get(change["item_id"], {}).get("status") == "blocked" and change["status"] == "validating"
        ]
    )
    if (
        not (artifact_read or validation_input)
        and not schema_errors
        and (not impossible or any(change["item_id"] not in items for change in command["updates"]))
    ):
        raise ValueError("No historical blocked-to-validating pretransaction rejection is proven")
    if not (
        _time(model["completed_at"])
        <= _time(tool["claimed_at"])
        <= _time(tool["completed_at"])
        <= _time(task["child_exit"]["stopped_at"])
        <= _time(events[-1]["timestamp"])
    ):
        raise ValueError("Historical model, tool and terminal time fences differ")
    native = [row for row in validation if row.get("arrived_at") == "META"]
    jobs = [row for row in validation if row.get("arrived_at", "").startswith("VALIDATION#")]
    identity = {key: task[key] for key in _IDENTITY[:-1]} | task["scope"]
    if (
        len(native) != 1
        or len(validation) != 1 + len(jobs)
        or len(jobs) > 32
        or any(native[0].get(key) != task.get(key) for key in ("scope", "generation", "runtime_attempt_id"))
        or native[0].get("event_id") != task_partition(task["task_id"])
        or native[0].get("validation_closed_attempt") != task["runtime_attempt_id"]
        or native[0].get("validation_active_operation")
        or native[0].get("validation_operation_count", 0) != len(jobs)
    ):
        raise ValueError("Exact closed validation inventory is required")
    if validation_input and jobs:
        raise ValueError("An unadmitted-check closure requires no validation jobs")
    for job in jobs:
        if (
            job.get("identity") != identity
            or job.get("event_id") != task_partition(task["task_id"])
            or job.get("arrived_at") != "VALIDATION#" + job.get("operation_id", "")
            or job.get("phase") != "completed"
            or job.get("request_digest") != payload_digest({"identity": identity, "request": job.get("request")})
            or job.get("result_digest") != payload_digest(job.get("result"))
        ):
            raise ValueError("Validation job lacks an exact completed native receipt")
    admitted = [entry for entry in (grant.get("harness") or {}).get("tools", []) if entry.get("permission") == tool_name]
    if (
        tool_name not in task.get("tool_grants", [])
        or tool_name not in grant.get("tool_grants", [])
        or len(admitted) != 1
        or admitted[0].get("definition", {}).get("name") != codex_tool_name(tool_name)
        or any(not grant.get("workload_" + key) for key in ("uid", "name", "namespace"))
    ):
        raise ValueError("Exact admitted tool and historical workload are required")
    history = _verify_history(task, events, reports, command)
    return {
        "contract": VALIDATION_CONTRACT
        if validation_input
        else ARTIFACT_CONTRACT
        if artifact_read
        else SCHEMA_CONTRACT
        if schema_errors
        else CONTRACT,
        "task": {key: task[key] for key in (*_IDENTITY, "version", "state", "child_exit", "terminal_event_id", "event_sequence")},
        "task_sha256": payload_digest(task),
        "grant_sha256": payload_digest(grant),
        "tool": tool,
        "model": {"key": model["arrived_at"], "sha256": payload_digest(model), "request_digest": model["request_digest"], "input_manifest": manifest},
        "operation_count": len(original),
        "operations_sha256": payload_digest(original),
        "validation_count": len(validation),
        "validation_sha256": payload_digest(validation),
        "board": {"revision": board["revision"], "sha256": payload_digest(board), "impossible_items": impossible},
        **({"schema_errors": schema_errors} if schema_errors else {}),
        "history": history,
        "workload": {key: grant["workload_" + key] for key in ("uid", "name", "namespace")},
    }


def validate_proof(proof, basis):
    contract = basis.get("contract", CONTRACT)
    sources = contract_sources(contract)
    if (
        proof.get("contract") != contract
        or proof.get("sources") != sources
        or proof.get("basis_sha256") != payload_digest(basis)
        or proof.get("mutable_effect") != "none"
        or proof.get("output") != "unavailable"
        or proof.get("replay_permitted") is not False
        or proof.get("request_evidence", {}).get("http_receipt_attributed_to_task") is not False
        or set(proof.get("image_provenance", {})) != set(sources)
    ):
        raise ValueError("Independent historical image and implementation evidence is required")
    for kind, sources in sources.items():
        image = proof["image_provenance"][kind]
        if image.get("sources") != sources or not re.fullmatch(r"sha256:[a-f0-9]{64}", image.get("manifest_sha256", "")):
            raise ValueError("Historical image source proof differs")


def has_update_closure(*, repository, task, grant, operations, validation, tool):
    """Read-only successor exception, never a usable runtime tool receipt."""
    try:
        audits = [
            row
            for row in operations
            if row["arrived_at"].startswith(("BOARD_UPDATE_RECOVERY#", "ARTIFACT_READ_RECOVERY#", "VALIDATION_INPUT_RECOVERY#"))
        ]
        if len(audits) != 1:
            return False
        audit = audits[0]
        basis = _basis(task, grant, operations, validation, *_history(repository, task["task_id"]))
        plan = audit["plan"]
        if (
            audit.get("event_id") != task_ops_partition(task["task_id"])
            or audit.get("arrived_at") != audit_key(tool["call_id"], tool["tool"])
            or audit.get("record_type") != "TASK_OPS"
            or audit.get("schema_version") != "1.0"
            or audit.get("phase") != "complete"
            or audit.get("scope") != task["scope"]
            or audit.get("snapshot") != payload_digest(plan)
            or plan.get("basis") != basis
            or basis["tool"] != tool
        ):
            return False
        validate_proof(plan["proof"], basis)
        return True
    except (KeyError, ValueError, TypeError, AttributeError, IndexError):
        return False


async def reconcile_board_update(repository, *, task_id, validation_table, evidence, reason, apply=False, expected_snapshot=None):
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 1000 or (apply and not expected_snapshot):
        raise ValueError("A reason and exact reviewed apply snapshot are required")
    context = _read(repository, task_id, validation_table)
    task, grant, operations, validation, events, reports = context
    basis = _basis(*context)
    tool = basis["tool"]
    prior = [
        row for row in operations if row["arrived_at"].startswith(("BOARD_UPDATE_RECOVERY#", "ARTIFACT_READ_RECOVERY#", "VALIDATION_INPUT_RECOVERY#"))
    ]
    if prior:
        if not has_update_closure(repository=repository, task=task, grant=grant, operations=operations, validation=validation, tool=tool):
            raise ValueError("Stored board-update closure differs from immutable native evidence")
        return {"status": "complete", "snapshot": prior[0]["snapshot"], "task_resumed": False, "tool_output_available": False}
    proof = await evidence.read(basis)
    validate_proof(proof, basis)
    plan = {"basis": basis, "proof": proof, "reason": reason}
    snapshot = payload_digest(plan)
    # Preview also requires a stable full read after potentially slow historical
    # image verification. A paginated prefix or stale scan is never sufficient.
    if _read(repository, task_id, validation_table) != context:
        raise ValueError("Complete native inventory changed during historical verification")
    if not apply:
        return {"status": "review", "snapshot": snapshot, "plan": plan, "task_resumed": False, "tool_output_available": False}
    if snapshot != expected_snapshot:
        raise ValueError("Recovery snapshot changed; review a fresh preview")
    audit = base_item(
        partition=task_ops_partition(task_id), sort_key=audit_key(tool["call_id"], tool["tool"]), record_type="TASK_OPS", scope=task["scope"]
    ) | {
        "phase": "complete",
        "snapshot": snapshot,
        "plan": plan,
        "created_at": datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ"),
    }
    if len(rfc8785.dumps(audit)) > 131072:
        raise ValueError("Compact audit exceeds its fixed byte bound")
    model = next(row for row in operations if row["arrived_at"] == basis["model"]["key"])
    # The terminal Task state/version fence rules out a late board transaction.
    # Late model accounting also changes Task.version: a pre-audit race fails
    # this condition, and a post-audit change invalidates the retained basis.
    # Do not put the complete (possibly >100 row) inventory in the transaction.
    selected = [
        (repository.table_name, task, ("event_id", "arrived_at"), _serialize),
        (repository.authority_table_name, grant, ("pk", "sk"), _serialize_authority),
        *[(validation_table, row, ("event_id", "arrived_at"), _serialize) for row in validation],
        *[(repository.table_name, row, ("event_id", "arrived_at"), _serialize) for row in (tool, model, events[-1])],
    ]
    checks = [
        {
            "ConditionCheck": {
                "TableName": table,
                "Key": serializer({key: row[key] for key in keys}),
                **_condition(row, key_fields=keys, serializer=serializer),
            }
        }
        for table, row, keys, serializer in selected
    ]
    repository._client.transact_write_items(
        TransactItems=[
            {"Put": {"TableName": repository.table_name, "Item": _serialize(audit), "ConditionExpression": "attribute_not_exists(event_id)"}},
            *checks,
        ]
    )
    after = _read(repository, task_id, validation_table)
    if not has_update_closure(repository=repository, task=after[0], grant=after[1], operations=after[2], validation=after[3], tool=tool):
        raise ValueError("Committed board-update closure could not be verified")
    return {"status": "complete", "snapshot": snapshot, "task_resumed": False, "tool_output_available": False}
