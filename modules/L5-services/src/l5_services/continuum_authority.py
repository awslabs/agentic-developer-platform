"""Append-only authorization epochs for one retained Continuum scan identity."""

from copy import deepcopy
from hashlib import sha256
import json

from fastapi import HTTPException

STEPS = frozenset(
    {
        "readiness_input",
        "readiness_delegation_input",
        "readiness_delegation",
        "readiness_operation",
        "delegation_input",
        "delegation",
        "renewal_retirement",
    }
)
FROZEN = (
    "mode",
    "initial",
    "configuration",
    "retire_consent_input",
    "retired_consent",
    *sorted(STEPS),
)


def digest(value):
    return sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def refused():
    return HTTPException(409, detail={"code": "remediation_authorization_changed"})


def base_digest(workflow):
    return digest({name: workflow.get(name) for name in FROZEN})


def epochs(workflow):
    saved = workflow.get("authorization_renewals", [])
    if not isinstance(saved, list) or len(saved) > 8:
        raise refused()
    previous = None
    keys = set()
    for number, epoch in enumerate(saved, 1):
        try:
            request = epoch["request"]
            if (
                epoch["schema_version"] != "1.0"
                or epoch["sequence"] != number
                or epoch["previous_request_hash"] != previous
                or epoch["request_hash"] != digest(request)
                or request["scope_digest"] != digest(request["scope"])
                or request["scope"]["base_digest"] != base_digest(workflow)
                or request["scope"]["previous_request_hash"] != previous
                or request["configuration_hash"] != workflow["configuration"]["hash"]
                or (
                    workflow.get("run_input") is not None
                    and workflow["run_input"] != request["scope"]["run_input"]
                )
                or not isinstance(epoch["workflow"], dict)
                or set(epoch["workflow"]) - STEPS
                or epoch["idempotency_key"] in keys
            ):
                raise refused()
            keys.add(epoch["idempotency_key"])
            previous = epoch["request_hash"]
        except (KeyError, TypeError):
            raise refused() from None
    return saved


def effective_workflow(workflow, *, count=None):
    saved = epochs(workflow)
    if count is not None:
        saved = saved[:count]
    result = deepcopy(
        {k: v for k, v in workflow.items() if k != "authorization_renewals"}
    )
    if saved:
        for name in STEPS:
            result.pop(name, None)
        result.update(deepcopy(saved[-1]["workflow"]))
        result["authorization_epoch"] = deepcopy(
            {k: v for k, v in saved[-1].items() if k != "workflow"}
        )
    return result


def control_key(plan, step, workflow):
    value = {"rescan": plan["idempotency_key"], "step": step}
    if workflow.get("authorization_epoch"):
        value["authorization"] = workflow["authorization_epoch"]["request_hash"]
    return digest(value)


def public_epoch(epoch):
    progress = epoch["workflow"]
    return deepcopy(
        {
            "sequence": epoch["sequence"],
            "idempotency_key": epoch["idempotency_key"],
            "request_hash": epoch["request_hash"],
            "authorized_at": epoch["authorized_at"],
            "expires_at": epoch["request"]["expires_at"],
            "scan_idempotency_key": epoch["request"]["scope"]["scan_idempotency_key"],
            "retirement": progress.get("renewal_retirement"),
            "delegation": progress.get("readiness_delegation")
            or progress.get("delegation"),
            "readiness": progress.get("readiness_operation"),
        }
    )
