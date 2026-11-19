"""Request-bound corrections for an unknown enrolled validation check."""

import hashlib
import json
import re


def check_names(names):
    if (
        not isinstance(names, list)
        or not 1 <= len(names) <= 32
        or any(
            not isinstance(name, str)
            or not re.fullmatch(r"[a-z][a-z0-9_-]{0,63}", name)
            for name in names
        )
        or len(set(names)) != len(names)
    ):
        raise ValueError("Invalid enrolled validation check names")
    return sorted(names)


def check_rejection(*, attempt, payload, allowed_checks):
    names = check_names(allowed_checks)
    if (
        not isinstance(payload, dict)
        or set(payload) != {"check", "commit"}
        or not isinstance(payload["check"], str)
        or not 1 <= len(payload["check"]) <= 200
        or payload["check"] in names
        or not isinstance(payload["commit"], str)
        or not re.fullmatch(r"[a-f0-9]{40}(?:[a-f0-9]{24})?", payload["commit"])
    ):
        raise ValueError("Not an unknown-check request")
    bound = json.dumps(
        {"attempt": attempt, "payload": payload},
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    ).encode()
    return {
        "schema_version": "1.0",
        "status": "rejected",
        "code": "task_validation_check_rejected",
        "operation_started": False,
        "request_digest": hashlib.sha256(bound).hexdigest(),
        "allowed_checks": names,
        "message": "No validation job ran. Select one of allowed_checks and submit a new validation.run call for the same commit.",
    }


def is_check_rejection(result, *, attempt, payload):
    try:
        expected = check_rejection(
            attempt=attempt, payload=payload, allowed_checks=result["allowed_checks"]
        )
        return result == expected and result["operation_started"] is False
    except (KeyError, ValueError, TypeError, UnicodeError):
        return False
