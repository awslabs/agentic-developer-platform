"""Dependency-free selection contract shared by deployment and candidate workers."""

import json
import re
from dataclasses import asdict, dataclass, fields
from datetime import datetime, timedelta
from hashlib import sha256

ACTION = "qualify_transform"
REQUEST_KEY = "l5_transform_candidate_dispatch"
PROTOCOL = "transform-candidate-dispatch/v1"
MAX_CANDIDATE_DEADLINE_SECONDS = 240


@dataclass(frozen=True)
class CandidateDispatch:
    tenant_id: str
    product_id: str
    project_id: str
    operation_id: str
    request_sha256: str

    @classmethod
    def from_value(cls, value):
        if not isinstance(value, dict) or set(value) != {
            field.name for field in fields(cls)
        }:
            raise ValueError("Candidate dispatch requires the exact selection fields")
        for name, limit in (
            ("tenant_id", 255),
            ("product_id", 255),
            ("project_id", 255),
            ("operation_id", 36),
        ):
            if not isinstance(value[name], str) or not 1 <= len(value[name]) <= limit:
                raise ValueError("Candidate dispatch scope is invalid")
        if not isinstance(value["request_sha256"], str) or not re.fullmatch(
            r"[a-f0-9]{64}", value["request_sha256"]
        ):
            raise ValueError("Candidate dispatch requires the retained request hash")
        return cls(**value)


def request_from_observation(observed):
    """Use the retained owner API GET response, never caller-supplied work IDs."""
    if not isinstance(observed, dict) or not isinstance(
        observed.get("selection"), dict
    ):
        raise ValueError("A retained owner API observation is required")
    selected = observed["selection"]
    if (
        observed.get("qualified") is not False
        or observed.get("normal_run_admitted") is not False
        or selected.get("qualified") is not False
        or selected.get("purpose") != ACTION
        or selected.get("action") != ACTION
        or observed.get("action") != ACTION
        or selected.get("operation_id") != observed.get("operation_id")
        or not isinstance(selected.get("scope"), dict)
    ):
        raise ValueError("A retained operator candidate observation is required")
    value = {
        field: selected["scope"][field]
        for field in ("tenant_id", "product_id", "project_id")
    }
    value.update(
        operation_id=observed["operation_id"],
        request_sha256=sha256(
            json.dumps(selected, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest(),
    )
    return {REQUEST_KEY: asdict(CandidateDispatch.from_value(value))}


def original_deadline(request, now):
    """Queue/preflight time consumes the original allowance; it never renews it."""
    seconds = request["selection"]["deadline_seconds"]
    admitted = datetime.fromisoformat(request["admitted_at"])
    deadline = datetime.fromisoformat(request["deadline_at"])
    if (
        type(seconds) is not int
        or not 120 <= seconds <= MAX_CANDIDATE_DEADLINE_SECONDS
        or any(value.tzinfo is None for value in (admitted, deadline, now))
        or not admitted <= now < deadline
        or deadline != admitted + timedelta(seconds=seconds)
    ):
        raise ValueError("Original candidate deadline is unavailable")
    return deadline


def validate_response(value, request):
    selected = CandidateDispatch.from_value(request[REQUEST_KEY])
    if (
        not isinstance(value, dict)
        or set(value)
        != {
            "protocol",
            "operation_id",
            "request_sha256",
            "state",
            "work_state",
            "terminal_observed",
            "qualified",
            "normal_run_admitted",
        }
        or value["protocol"] != PROTOCOL
        or value["operation_id"] != selected.operation_id
        or value["request_sha256"] != selected.request_sha256
        or value["state"]
        not in {"accepted", "running", "outcome_unknown", "blocked", "succeeded"}
        or value["work_state"] not in {"pending", "blocked", "completed"}
        or type(value["terminal_observed"]) is not bool
        or value["qualified"] is not False
        or value["normal_run_admitted"] is not False
        or (value["state"] == "succeeded")
        != (value["terminal_observed"] and value["work_state"] == "completed")
    ):
        raise ValueError(
            "Candidate dispatch response differs from the retained operation"
        )
    return value
