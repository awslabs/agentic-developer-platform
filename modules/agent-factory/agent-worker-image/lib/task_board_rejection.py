"""Verify the Gateway's narrowly defined pre-transaction board rejection."""

import copy
import hashlib

import rfc8785

from lib.task_errors import TaskRunClientError


def artifact_read_rejected(result, *, attempt, payload):
    """Only accept a refusal bound to this exact authenticated read request."""
    if not isinstance(result, dict):
        raise TaskRunClientError("Task artifact result unavailable")
    if not any(key in result for key in ("status", "code", "operation_started", "request_digest")):
        return False
    body = {"schema_version": "1.0", "operation": "read_range", "run": attempt["run"], **payload}
    expected = {"schema_version": "1.0", "operation": "read_range", "run": attempt["run"],
                "status": "rejected", "code": "task_artifact_read_rejected", "operation_started": False,
                "artifact_id": payload["artifact_id"], "request_digest": hashlib.sha256(rfc8785.dumps(body)).hexdigest()}
    if (set(result) != set(expected) | {"message"}
            or any(result.get(key) != value for key, value in expected.items())
            or result["operation_started"] is not False
            or type(result["run"].get("generation")) is not int
            or not isinstance(result["message"], str) or not 1 <= len(result["message"]) <= 1000):
        raise TaskRunClientError("Task artifact rejection binding differs")
    return True


def board_update_rejected(result, *, attempt, operation_id, payload):
    """Return true only for an exact, request-bound no-effect receipt.

    HTTP errors never enter this path. A failed artifact publication or tool
    journal settlement still leaves the operation unconfirmed.
    """
    if not isinstance(result, dict):
        raise TaskRunClientError("Task board result unavailable")
    if not any(key in result for key in ("status", "code", "operation_started", "report_id", "request_digest")):
        return False
    # BoardUpdate.model_dump supplies these optional defaults before deriving
    # the ordinary report digest. Keep the binding identical for either spelling.
    data = copy.deepcopy(payload)
    if isinstance(data, dict) and isinstance(data.get("updates"), list):
        for change in data["updates"]:
            if isinstance(change, dict):
                refs = change.setdefault("evidence_refs", [])
                if isinstance(refs, list):
                    for ref in refs:
                        if isinstance(ref, dict):
                            ref.setdefault("pointer", "")
    binding = {**attempt["run"], "runtime_attempt_id": attempt["runtime_attempt_id"],
               "event_type": "board.item.updated", "producer_timestamp": None, "data": data}
    expected = {"schema_version": "1.0", "operation": "board_update", "run": attempt["run"],
                "status": "rejected", "code": "task_board_update_rejected", "operation_started": False,
                "report_id": operation_id, "request_digest": hashlib.sha256(rfc8785.dumps(binding)).hexdigest()}
    if (set(result) != set(expected) | {"board_revision", "message"}
            or any(result.get(key) != value for key, value in expected.items())
            or result["operation_started"] is not False
            or type(result["run"].get("generation")) is not int
            or type(result["board_revision"]) is not int or result["board_revision"] < 1
            or not isinstance(result["message"], str) or not 1 <= len(result["message"]) <= 1000):
        raise TaskRunClientError("Task board rejection binding differs")
    return True
