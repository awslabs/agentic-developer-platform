"""Serialize paid Continuum admission without treating allowances as AWS spend."""

from decimal import Decimal

from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select, update

from l5_services.models.attempt import WorkerAttempt
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.receipt import RunReceipt
from l5_services.models.run import Run
from l5_services.run_input import ExecutionLimits


TERMINAL = {"succeeded", "partial", "failed", "cancelled", "expired", "blocked"}
ACTIVE = {"admitted", "materializing", "queued", "submitting", "running", "collecting", "cancel_requested"}


def _allowance(run):
    try:
        limits = ExecutionLimits.model_validate((run.admission or {}).get("limits"))
    except ValidationError:
        raise HTTPException(409, detail={"code": "continuum_allowance_unverified"}) from None
    amount = Decimal(limits.max_cost)
    if (not amount.is_finite() or amount <= 0
            or limits.policy_ref.tenant_id != run.tenant_id
            or limits.policy_ref.project_id != run.project_id
            or limits.policy_ref.record_type != "policy"):
        raise HTTPException(409, detail={"code": "continuum_allowance_unverified"})
    return limits, amount


def _reservation(run, attempt):
    """Unknown effects survive controller expiry, revocation and local cancellation."""
    if (run.state == "outcome_unknown" or run.provider_state == "unknown"
            or attempt is not None and attempt.status in {"prepared", "outcome_unknown"}):
        return "unknown"
    if run.state in ACTIVE:
        return "active"
    if run.state not in TERMINAL:
        return "unknown"
    if (run.provider_state in {"completed", "failed"} and run.native_job_ref
            and attempt is not None and attempt.status == "accepted"
            and attempt.native_job_ref == run.native_job_ref):
        from l5_services.continuum_eligibility import WORK_FIELD, validate_quiescence

        try:
            work = validate_quiescence(run, run.native_job_ref, (run.monitoring or {}).get(WORK_FIELD))
            if work["state"] == "settled" and run.provider_state == (
                    "completed" if work["scan_status"] == "SUCCEEDED" else "failed"):
                return None
        except ValueError:
            pass
        return "unknown"
    if (run.native_job_ref is None and run.provider_state in {"not_started", "failed"}
            and (attempt is None and run.provider_state == "not_started"
                 or attempt is not None and attempt.status == "definitive_failure")):
        return None
    return "unknown"


async def require_continuum_admission(session, run, receipt=None):
    """Called inside the transaction that commits the run, receipt and owed work."""
    locked = await session.execute(update(Configuration).where(
        Configuration.tenant_id == run.tenant_id,
        Configuration.configuration_id == run.configuration_id,
        Configuration.product_id == run.product_id,
        Configuration.project_id == run.project_id,
        Configuration.service_id == "security",
    ).values(current_revision=Configuration.current_revision))
    if locked.rowcount != 1:
        raise HTTPException(409, detail={"code": "stale_revision"})

    # A concurrent same-key winner is handled by the existing receipt constraint
    # and admit_run replay path. Do not turn that replay into a concurrency denial.
    if receipt is not None:
        key = tuple(getattr(receipt, field) for field in (
            "tenant_id", "product_id", "project_id", "service_id", "actor_id", "operation", "idempotency_key"))
        if await session.get(RunReceipt, key) is not None:
            return
    current = await session.get(Configuration, (run.tenant_id, run.configuration_id), populate_existing=True)
    if current.current_revision != run.configuration_revision:
        raise HTTPException(409, detail={"code": "stale_revision"})

    limits, _ = _allowance(run)
    version = await session.get(ConfigurationVersion, (run.tenant_id, run.configuration_id, run.configuration_revision))
    if (version is None or version.settings.get("limits") != run.admission["limits"]
            or version.hash != run.admission.get("configuration_hash")):
        raise HTTPException(409, detail={"code": "continuum_allowance_unverified"})

    existing = (await session.execute(select(Run, WorkerAttempt).outerjoin(WorkerAttempt, (
        (WorkerAttempt.tenant_id == Run.tenant_id) & (WorkerAttempt.run_id == Run.run_id)
        & (WorkerAttempt.operation == "submit")),
    ).where(
        Run.tenant_id == run.tenant_id, Run.product_id == run.product_id,
        Run.project_id == run.project_id, Run.service_id == "security",
        Run.origin == "adp_submitted", Run.input["capability"].as_string() == "vulnerability_remediation",
    ).execution_options(populate_existing=True))).all()
    active, unknown, reserved = 0, 0, Decimal(0)
    for previous, attempt in existing:
        reservation = _reservation(previous, attempt)
        if reservation is None:
            continue
        _, amount = _allowance(previous)
        active += 1
        unknown += reservation == "unknown"
        reserved += amount
    detail = {
        "active_runs": active, "uncertain_runs": unknown,
        "reserved_allowance": str(reserved), "currency": "USD",
        "cost_basis": "configured_per_run_allowance", "actual_cost": None,
    }
    if unknown:
        raise HTTPException(409, detail={
            **detail, "code": "continuum_outcome_unresolved",
            "message": "An earlier Continuum run has an unresolved native outcome. Read or reconcile that run before starting another scan.",
        })
    if active >= limits.concurrency:
        raise HTTPException(409, detail={
            **detail, "code": "continuum_concurrency_exhausted",
            "message": "The configured Continuum concurrency is in use. Wait for the existing runs before starting another scan.",
        })
