"""Own-Task artifact tools on the existing authenticated artifact route."""

from __future__ import annotations

import hashlib
import json

from pydantic import ValidationError

from src.tasks import errors
from src.tasks.board import BoardSnapshot, BoardUpdate, artifact_window, board_page, report_data, selected_bytes
from src.tasks.read_store import TaskStoreError
from src.tasks.records import payload_digest, report_sort_key, task_report_partition

OPERATIONS = {
    "list": "task_artifacts.list",
    "read_range": "task_artifacts.read",
    "board_read": "task_board.read",
    "board_update": "task_board.update",
}


def required_fields(operation):
    return {"schema_version", "operation", "run"} | {
        "list": {"offset", "limit"},
        "read_range": {"artifact_id", "content_sha256", "pointer", "offset", "limit"},
        "board_read": {"offset", "limit"},
        "board_update": {"report_id", "expected_revision", "updates"},
    }[operation]


def attached_record(store, attempt, task, artifact_id):
    if artifact_id not in task.get("artifact_ids", []) + task.get("result_artifact_ids", []):
        raise errors.not_found()
    record = store.load_artifact(artifact_id=artifact_id)
    if (
        record is None
        or record.task_id != attempt.task_id
        or record.tenant_id != attempt.tenant
        or record.owner_principal_id != attempt.canonical_principal
    ):
        raise errors.not_found()
    return record


def metadata(record):
    return {
        "artifact_id": record.artifact_id,
        "version": record.version,
        "content_sha256": record.content_sha256,
        "content_type": record.content_type,
        "byte_length": record.content_length,
    }


def content_bytes(store, record):
    if record.content_length > 1048576:
        raise errors.payload_too_large("Stored artifact exceeds its fixed byte limit.")
    content = store.read_artifact(record=record)
    if len(content) != record.content_length or hashlib.sha256(content).hexdigest() != record.content_sha256:
        raise TaskStoreError("Stored artifact differs from its immutable binding")
    return content


def rejected_read(base, body):
    """An authorized read with invalid selectors has no mutable tool effect."""
    return {
        **base,
        "status": "rejected",
        "code": "task_artifact_read_rejected",
        "operation_started": False,
        "artifact_id": body["artifact_id"],
        "request_digest": payload_digest(body),
        "message": "No artifact content was returned. Copy the exact artifact ID and SHA-256 from task_artifacts.list; "
        "do not reconstruct or edit the hash. Use an existing JSON pointer and the returned next_offset, "
        "then submit a corrected read in a new tool call.",
    }


def reject_preflight(store, attempt, body):
    """Only call before append_report: malformed input never began a write.

    An existing report, corrupt native board, or failed read cannot establish a
    no-effect outcome. Do not translate these into a correctable tool refusal.
    """
    from src.tasks.store import BoardUpdateRejectedError

    key = report_sort_key(generation=attempt.generation, report_id=body["report_id"])
    if store.repository._get(task_report_partition(attempt.task_id), key) is not None:
        raise errors.state_conflict("Task board report ID already records an update.")
    snapshot = store.repository.read_task(attempt.task_id)
    board = BoardSnapshot.model_validate(snapshot["task_board"])
    if board.model_dump() != snapshot["task_board"]:
        raise TaskStoreError("Native board snapshot is unavailable")
    binding = {
        **body["run"],
        "runtime_attempt_id": attempt.runtime_attempt_id,
        "event_type": "board.item.updated",
        "producer_timestamp": None,
        "data": report_data({key: body[key] for key in ("expected_revision", "updates")}),
    }
    raise BoardUpdateRejectedError(request_digest=payload_digest(binding), board_revision=board.revision)


def preflight(store, attempt, task, body):
    try:
        command = BoardUpdate.model_validate({key: body[key] for key in ("expected_revision", "updates")})
    except ValidationError:
        reject_preflight(store, attempt, body)
    for change in command.updates:
        for ref in change.evidence_refs:
            record = attached_record(store, attempt, task, ref.artifact_id)
            if record.content_sha256 != ref.content_sha256:
                reject_preflight(store, attempt, body)
            if ref.pointer:
                # Read/integrity failures are not model mistakes. Only pointer
                # selection of already verified bytes is a preflight refusal.
                content = content_bytes(store, record)
                try:
                    selected_bytes(content, record.content_type, ref.pointer)
                except (ValueError, TypeError, KeyError, IndexError):
                    reject_preflight(store, attempt, body)
    return command


def execute(store, attempt, body):
    """Called after live tool authorization; storage commits fence it again."""
    from src.tasks.store import BoardUpdateRejectedError, IdempotencyConflictError
    from src.tasks.store import TaskStoreError as DurableError

    task = store.repository.read_task(attempt.task_id)
    if not task or task.get("scope") != {"tenant": attempt.tenant, "canonical_principal": attempt.canonical_principal}:
        raise errors.not_found()
    operation = body["operation"]
    base = {"schema_version": "1.0", "operation": operation, "run": body["run"]}
    try:
        if operation == "list":
            identifiers = task.get("artifact_ids", []) + task.get("result_artifact_ids", [])
            offset, limit = body["offset"], body["limit"]
            if type(offset) is not int or not 0 <= offset <= len(identifiers) or type(limit) is not int or not 1 <= limit <= 32:
                raise ValueError("invalid artifact inventory bounds")
            page = identifiers[offset : offset + limit]
            next_offset = offset + len(page)
            return {
                **base,
                "artifacts": [metadata(attached_record(store, attempt, task, identifier)) for identifier in page],
                "offset": offset,
                "next_offset": next_offset if next_offset < len(identifiers) else None,
            }
        if operation == "read_range":
            record = attached_record(store, attempt, task, body["artifact_id"])
            if body["content_sha256"] != record.content_sha256:
                return rejected_read(base, body)
            # Ownership and storage integrity errors remain failures. Only
            # selectors applied to verified immutable bytes are correctable.
            content = content_bytes(store, record)
            try:
                window = artifact_window(
                    content, content_type=record.content_type, pointer=body["pointer"], offset=body["offset"], limit=body["limit"]
                )
            except json.JSONDecodeError:
                raise TaskStoreError("Stored JSON artifact is invalid") from None
            except (ValueError, TypeError, KeyError, IndexError):
                return rejected_read(base, body)
            return {**base, **metadata(record), **window}
        if not task.get("task_board"):
            raise ValueError("Task has no admitted board")
        if operation == "board_read":
            return {**base, "task_board": board_page(task["task_board"], offset=body["offset"], limit=body["limit"])}
        command = preflight(store, attempt, task, body)
        receipt = store.repository.append_report(
            task_id=attempt.task_id,
            invocation_id=attempt.invocation_id,
            generation=attempt.generation,
            runtime_attempt_id=attempt.runtime_attempt_id,
            report_id=body["report_id"],
            kind="board.item.updated",
            data=command.model_dump(),
        )
        events = store.repository.read_events(task_id=attempt.task_id, after_sequence=receipt["sequence"] - 1, limit=1)
        if len(events) != 1 or events[0]["sequence"] != receipt["sequence"] or events[0]["type"] != "board.item.updated":
            raise TaskStoreError("Committed Task board update is unavailable")
        return {
            **base,
            "board_revision": events[0]["data"]["board_revision"],
            "item_ids": [item["id"] for item in events[0]["data"]["board_items"]],
            "event_cursor": receipt["event_id"],
        }
    except BoardUpdateRejectedError as exc:
        # Only explicit preflight and append_report's pre-transaction validation
        # produce this receipt. Generic failures say nothing about a prior effect.
        return {
            **base,
            "status": "rejected",
            "code": "task_board_update_rejected",
            "operation_started": False,
            "report_id": body["report_id"],
            "request_digest": exc.request_digest,
            "board_revision": exc.board_revision,
            "message": "No board update was committed. Check the update schema and copy exact evidence hashes from task_artifacts.list "
            "(SHA-256 requires 64 lowercase hexadecimal characters). Read task_board.read for the current revision and item states, "
            "then submit a corrected update in a new tool call. Blocked items must move to in_progress before validating. "
            "Follow the board transition and dependency rules; done requires attached result evidence. "
            "Do not claim completion or invent evidence.",
        }
    except (ValueError, TypeError, KeyError):
        raise errors.invalid_request("Task artifact or board request does not match its immutable contract.") from None
    except IdempotencyConflictError:
        raise errors.state_conflict("Task board report ID already records a different update.") from None
    except DurableError:
        raise errors.state_conflict("Task board update could not be confirmed; read its current revision.") from None
