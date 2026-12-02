"""The immutable admitted plan shared by execution, lease claims and recovery."""

import hashlib
import json
from enum import Enum

from .effects import CallEffect, call_effect
from .execution_descriptors import (
    ExecutionStep as ExecutionStep,
)
from .execution_descriptors import (
    encode_execution_steps as encode_execution_steps,
)
from .execution_descriptors import parse_execution_steps
from .identity import ContractViolation
from .store import _record, stored_outcome


def admitted_steps(record):
    """Read only the stored plan, never worker arguments or mutable service config.

    The admission approval binds the digest of the entire request, including this
    ordered JSON parameter. Production composition must submit these descriptors
    before approval/admission; absence cannot default to worker-selected calls.
    """
    try:
        return parse_execution_steps(
            record.admitted_request().parameters["execution_steps"]
        )
    except (KeyError, ValueError, TypeError) as exc:
        raise ContractViolation("An approved execution-step plan is required") from exc


def step_key(record, step):
    # Stable across attempt/holder changes: an uncertain transport must never acquire
    # a fresh provider idempotency key merely by restarting the executor.
    material = json.dumps(
        [
            record.org_id,
            record.workspace_id,
            record.operation_id,
            record.plan_digest,
            step.step_id,
        ],
        separators=(",", ":"),
    )
    return "operation-step:" + hashlib.sha256(material.encode()).hexdigest()


class PlanProgress(Enum):
    COMPLETE = "complete"
    PREFIX = "prefix"
    UNKNOWN = "unknown"
    RESOLVED_FAILURE = "resolved_failure"
    RESOLVED_CANCELLATION = "resolved_cancellation"
    # All submitted effects have known outcomes, including failure/absence.
    # Missing steps are not completed; inventory must independently establish
    # ownership and absence before release. Never a continuation or success.


async def confirmed_plan_progress(connection, operation_id):
    """Check exact descriptors for a successful prefix or resolved failed subset.

    Callers making a write must hold the operation row and lease locks throughout
    this check and the write. Provider uncertainty never authorizes another call.
    """
    row = await connection.fetchrow(
        "SELECT * FROM harness_operations WHERE operation_id=$1", operation_id
    )
    if row is None:
        return PlanProgress.UNKNOWN
    try:
        record = _record(row)
        steps = admitted_steps(record)
    except (ContractViolation, ValueError, TypeError, KeyError):
        return PlanProgress.UNKNOWN
    calls = await connection.fetch(
        "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1", operation_id
    )
    from .provider_retry import active_call_rows, effective_step_key, receipt_for

    calls = await active_call_rows(connection, operation_id, calls)
    keys = [await effective_step_key(connection, record, step) for step in steps]
    planned_keys = set(keys)
    # Trusted post-plan provider observations are diagnostic reads, not extra
    # mutating plan steps. Planned reads still need their exact descriptor and
    # successful observation. Unknown/mutating extra calls remain a refusal.
    calls = [
        call
        for call in calls
        if call["idempotency_key"] in planned_keys
        or call_effect(call["operation_kind"], provider=call["provider"])
        is not CallEffect.OBSERVES
    ]
    if not calls and await receipt_for(connection, operation_id) is not None:
        # The single original refusal has an immutable credential-owner proof
        # and a fresh decision. Its authorized replacement has not started yet.
        return PlanProgress.PREFIX
    if not calls or len(calls) > len(steps):
        return PlanProgress.UNKNOWN
    expected = dict(zip(keys, steps))
    failed = False
    for call in calls:
        step = expected.get(call["idempotency_key"])
        if (
            step is None
            or call["stage"] not in ("observed", "reconciled")
            # The stored column carries the provider's free text after the enum, so
            # this must compare the decoded enum. A raw equality test here read every
            # call that returned any detail as unconfirmed, which is fail-closed for
            # this function but makes a finished plan permanently unfinishable.
            or stored_outcome(call["outcome"]) not in {"succeeded", "failed", "absent"}
            or (call["org_id"], call["workspace_id"])
            != (record.org_id, record.workspace_id)
            or (call["provider"], call["operation_kind"], call["target"])
            != (step.provider, step.operation_kind, step.target)
        ):
            return PlanProgress.UNKNOWN
        failed = failed or (
            stored_outcome(call["outcome"]) in {"failed", "absent"}
            and call_effect(step.operation_kind, provider=step.provider)
            is not CallEffect.OBSERVES
        )
    if failed:
        # Every actual effect is resolved against the original descriptors. Missing
        # steps remain missing: this is never successful completion or permission
        # to continue. Inventory must still prove complete owned absence before
        # releasing anything, and its seal fences all later creating calls.
        return PlanProgress.RESOLVED_FAILURE
    if any(stored_outcome(call["outcome"]) != "succeeded" for call in calls):
        return PlanProgress.UNKNOWN
    if {call["idempotency_key"] for call in calls} != set(keys[: len(calls)]):
        # Original teardown can complete after cancellation skips setup steps.
        # Every submitted descriptor/outcome was checked above; omitted steps
        # remain unexecuted and this is never permission to resume or succeed.
        if row["cancel_requested_at"] is not None:
            return PlanProgress.RESOLVED_CANCELLATION
        return PlanProgress.UNKNOWN
    return PlanProgress.COMPLETE if len(calls) == len(steps) else PlanProgress.PREFIX


async def allocation_finalization_ready(connection, lease) -> bool:
    """Finished effects, or a confirmed cancelled prefix under its recovery claim.

    Cancellation prevents new execution. Missing plan steps remain missing; this
    predicate only permits fresh inventory, never successful plan completion.
    Callers must separately hold/verify the live lease before using the result.
    """
    progress = await confirmed_plan_progress(connection, lease.operation_id)
    if progress in (PlanProgress.COMPLETE, PlanProgress.RESOLVED_FAILURE):
        return True
    if progress not in (PlanProgress.PREFIX, PlanProgress.RESOLVED_CANCELLATION):
        return False
    return bool(
        await connection.fetchval(
            "SELECT 1 FROM harness_operations o "
            "JOIN harness_recovery_claim_bindings b USING(operation_id) "
            "WHERE o.operation_id=$1 AND o.cancel_requested_at IS NOT NULL "
            "AND b.fence_token=$2 AND b.org_id=$3 AND b.workspace_id=$4 "
            "AND b.holder=$5 AND b.attempt_id=$6",
            lease.operation_id,
            lease.fence_token,
            lease.org_id,
            lease.workspace_id,
            lease.holder,
            lease.attempt_id,
        )
    )
