"""Publish one native observation task while paid admission remains disabled.

The original authenticated requester supplies the operation via ApprovalService.
The producer signs the ordinary recovery dispatch request. Gateway independently
rechecks original humans, the expired lease, budget and deterministic generation;
this function never creates a reservation, decides a ticket or reopens a lease.
"""

from datetime import UTC, datetime, timedelta
import re

from harness_jobs.execution_descriptors import parse_execution_steps
from harness_jobs.identity import decode_payload, payload_digest

from app.adapters.operation_dispatch import _RECOVERABLE
from app.operation_activation import dispatch_enabled
from app.services.operation_approvals import ApprovalDenied

FIELDS = ("operation_id", "job_id", "attempt_id", "org_id", "workspace_id")
LIFECYCLE_PHASES = frozenset(
    {"apply-infrastructure", "bootstrap-workspace", "prepare-partial-apply"}
)

# Explicit owner observation only. The background _RECOVERABLE exclusion for
# issue-agent is deliberately unchanged; an expired issue cannot enqueue itself.
_EXPIRED_PREJOIN = """
SELECT o.*,a.approval_id,a.reservation_id,a.reservation_state,
       a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros,'recovery' AS mode
FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id)
JOIN harness_operation_leases l USING(operation_id)
WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3
 AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest
 AND a.reservation_state IN ('confirmed','retained')
 AND l.org_id=o.org_id AND l.workspace_id=o.workspace_id
 AND l.closed_at IS NULL AND l.holder IS NOT NULL
 AND (l.attempts IS NULL OR l.max_attempts IS NULL OR l.attempts<l.max_attempts)
 AND (l.expires_at<=clock_timestamp() OR l.runtime_deadline<=clock_timestamp())
 AND o.request_payload::jsonb->'parameters'->>'registered_execution_mode'='issue-agent'
"""


async def validate_prejoin(dispatcher, original):
    from superplane_executor.aws_prejoin_recovery import read

    return await read(
        **{k: original[k] for k in ("operation_id", "org_id", "workspace_id")},
        operation_connect=dispatcher.connect,
        domain_connect=dispatcher.domain_connect,
    )


async def publish_failed_prejoin(
    dispatcher, original, *, expected_version, expected_fence
):
    await validate_prejoin(dispatcher, original)
    result = await _publish(
        dispatcher,
        original,
        expected_version=expected_version,
        expected_fence=expected_fence,
        phases=None,
        failed_prejoin=True,
    )
    return {**result, "observer_kind": "failed-aws-prejoin"}


def lifecycle_admission(original):
    """Recognize an admitted recipe, never caller-supplied recovery parameters.

    Registration and full phase/lineage validation still belong to the existing
    dispatcher and native recovery engine. This limits the operation selector;
    it does not make a phase recoverable when its original evidence is missing.
    """
    try:
        request = decode_payload(original["request_payload"])
        parameters = request.parameters
        phase = parameters.get("lifecycle_phase")
        steps = parse_execution_steps(parameters.get("execution_steps"))
        valid = (
            original["action"] == request.action == "provision"
            and phase in LIFECYCLE_PHASES
            and re.fullmatch(
                r"[a-f0-9]{64}", parameters.get("runtime_config_sha256", "")
            )
            and "controller_deployment_id" not in parameters
            and payload_digest(request) == original["plan_digest"]
            and len(steps) == 1
            and (steps[0].step_id, steps[0].provider, steps[0].operation_kind)
            == (phase, "superplane-lifecycle", phase)
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ApprovalDenied(
            "observer requires an original supported lifecycle admission"
        )


def cancelled_controller_admission(original):
    """Only the unchanged cancelled registered workload may use this observer."""
    try:
        request = decode_payload(original["request_payload"])
        parameters = request.parameters
        valid = (
            original["action"] == request.action == "provision"
            and original["cancel_requested_at"] is not None
            and not original["cleanup_required"]
            and parameters.get("controller_deployment_id")
            and parameters.get("registered_profile_id")
            and parameters.get("product_run_id")
            and re.fullmatch(
                r"[a-f0-9]{64}", parameters.get("registered_binding_sha256", "")
            )
            and "lifecycle_phase" not in parameters
            and "runtime_config_sha256" not in parameters
            and payload_digest(request) == original["plan_digest"]
        )
    except (KeyError, TypeError, ValueError):
        valid = False
    if not valid:
        raise ApprovalDenied(
            "observer requires an original cancelled registered controller admission"
        )


async def publish_cancelled_controller(
    dispatcher, original, *, expected_version, expected_fence
):
    cancelled_controller_admission(original)
    result = await _publish(
        dispatcher,
        original,
        expected_version=expected_version,
        expected_fence=expected_fence,
        phases=None,
        cancelled_controller=True,
    )
    return {**result, "observer_kind": "cancelled-registered-controller"}


async def publish_lifecycle(
    dispatcher,
    original,
    *,
    expected_version,
    expected_fence,
    observation_continuation=None,
):
    lifecycle_admission(original)
    return await _publish(
        dispatcher,
        original,
        expected_version=expected_version,
        expected_fence=expected_fence,
        phases=LIFECYCLE_PHASES,
        observation_continuation=observation_continuation,
    )


async def publish(dispatcher, original, *, expected_version, expected_fence):
    # Keep the historical workspace-current bootstrap endpoint phase-specific.
    return await _publish(
        dispatcher,
        original,
        expected_version=expected_version,
        expected_fence=expected_fence,
        phases=frozenset({"bootstrap-workspace"}),
    )


async def _publish(
    dispatcher,
    original,
    *,
    expected_version,
    expected_fence,
    phases,
    observation_continuation=None,
    cancelled_controller=False,
    failed_prejoin=False,
):
    if dispatcher is None or dispatcher.enabled or dispatch_enabled():
        raise ApprovalDenied("bounded observer requires paused paid dispatch")
    async with dispatcher.connect() as connection:
        row = await connection.fetchrow(
            _EXPIRED_PREJOIN
            if failed_prejoin
            else _RECOVERABLE
            + " AND o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3",
            original["operation_id"],
            original["org_id"],
            original["workspace_id"],
        )
        lease = await connection.fetchrow(
            "SELECT * FROM harness_operation_leases WHERE operation_id=$1",
            original["operation_id"],
        )
    if (
        row is None
        or lease is None
        or row["mode"] != "recovery"
        or row["state"] != "running"
        or row["version"] != expected_version
        or lease["fence_token"] != expected_fence
        or lease["closed_at"] is not None
        or lease["holder"] is None
        or min(lease["expires_at"], lease["runtime_deadline"]) > datetime.now(UTC)
        or row["cleanup_required"]
        or (
            (row["cancel_requested_at"] is None)
            if cancelled_controller
            else (row["cancel_requested_at"] is not None)
        )
        or any(
            row[k] != original[k] for k in (*FIELDS, "plan_digest", "request_payload")
        )
    ):
        raise ApprovalDenied("original expired observation source changed")
    request = decode_payload(row["request_payload"])
    if (
        request.action != "provision"
        or (
            not cancelled_controller
            and not failed_prejoin
            and request.parameters.get("lifecycle_phase") not in phases
        )
        or payload_digest(request) != row["plan_digest"]
    ):
        raise ApprovalDenied("observer requires the original admitted phase")
    if cancelled_controller:
        cancelled_controller_admission(row)
        async with dispatcher.connect() as connection:
            effects = await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1) "
                "OR EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$2 "
                "AND workspace_id=$3 AND allocation_id=$4)",
                row["operation_id"],
                row["org_id"],
                row["workspace_id"],
                request.parameters["allocation_id"],
            )
        if effects:
            raise ApprovalDenied(
                "cancelled observer requires no provider calls or allocation resources"
            )
    if phases == LIFECYCLE_PHASES:
        lifecycle_admission(row)
    if failed_prejoin:
        await validate_prejoin(dispatcher, row)
    registration = await dispatcher._domain_registration(row)
    policy = await dispatcher._policy(row["org_id"])
    if (
        registration is None
        or registration["adp_org_id"] != policy.adp_org_id
        or (
            phases == LIFECYCLE_PHASES
            and (
                registration["status"] != "Provisioning"
                or registration["cluster_id"] is not None
            )
        )
        or not await dispatcher._budget_current(row)
        or not await dispatcher._registration(row)
    ):
        raise ApprovalDenied("original lifecycle registration or budget changed")
    body = {"domain": "superplane", "mode": "recovery", **{k: row[k] for k in FIELDS}}
    # No admission-enable override: only this fixed recovery mode reaches the
    # existing protected producer. A lost response retains its deterministic map.
    data = await dispatcher.transport.post(
        "/dispatch",
        {
            **body,
            "expected_version": expected_version,
            "expected_fence": expected_fence,
            **(
                {"observation_continuation": observation_continuation}
                if observation_continuation is not None
                else {}
            ),
        },
    )
    try:
        if (
            any(data.get(k) != v for k, v in body.items())
            or data.get("version") != 1
            or data.get("status") != "pending"
            or data.get("domain_org_id") != row["org_id"]
            or data.get("adp_org_id") != policy.adp_org_id
            or not isinstance(data.get("invocation_id"), str)
            or not data["invocation_id"]
            or data.get("principal") != data["invocation_id"] + "#1"
            or datetime.fromisoformat(data["not_after"]) <= datetime.now(UTC)
        ):
            raise ValueError()
        if observation_continuation is not None:
            continuation = data.get("continuation", {})
            if (
                not isinstance(continuation, dict)
                or continuation.get("predecessor_invocation_id")
                != observation_continuation["predecessor_invocation_id"]
                or data["invocation_id"] == continuation["predecessor_invocation_id"]
                or not re.fullmatch(r"[a-f0-9]{64}", continuation.get("receipt_id", ""))
                or not re.fullmatch(
                    r"[a-f0-9]{64}", continuation.get("predecessor_envelope_digest", "")
                )
                or continuation.get("authority_reference_id")
                != "paid-domain-observation:" + continuation["receipt_id"]
                or type(continuation.get("max_runtime_seconds")) is not int
                or not 0 < continuation["max_runtime_seconds"] <= 3600
                or datetime.fromisoformat(data["not_after"])
                != datetime.fromisoformat(continuation["issued_at"])
                + timedelta(seconds=continuation["max_runtime_seconds"])
            ):
                raise ValueError()
    except (KeyError, ValueError, TypeError):
        raise RuntimeError("observe the original recovery dispatch outcome") from None
    return {
        **data,
        "observation_only": True,
        "source_fence": expected_fence,
        "source_version": expected_version,
        "selector": {k: row[k] for k in FIELDS},
    }
