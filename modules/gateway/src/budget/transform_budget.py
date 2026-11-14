"""Tenant-wide Transform allowances, separate from metered model spend.

The original Run/SetupIntent is the reservation. No second ledger is minted and
no billing settlement is inferred from native completion, cancellation or expiry.
"""

from datetime import UTC, datetime
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from l5_services.models.evidence import ProviderObservation
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import func, select, text

from src.budget.utils import get_period_start_end
from src.shared.models.budget import BudgetConfig
from src.shared.schemas.budget import PeriodType

ENTITY_TYPE = "native_service"
ENTITY_ID = "transform"
CONNECTION_ID = "adp-native-service-budget"
PERIODS = {"daily", "weekly", "monthly"}


def unavailable():
    return HTTPException(
        409,
        detail={
            "code": "transform_budget_unavailable",
            "message": (
                "The Transform budget or retained allowances could not be verified. "
                "A tenant administrator must review the budget and current policy reference."
            ),
        },
    )


def aware(value):
    if isinstance(value, str):
        value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if value.tzinfo is None:
            raise ValueError("admission time must include a timezone")
    return value.replace(tzinfo=value.tzinfo or UTC).astimezone(UTC)


def revision(budget):
    return aware(budget.updated_at).isoformat()


def policy_reference(budget, project_id):
    return {
        "tenant_id": budget.org_id,
        "project_id": project_id,
        "source_connection_id": CONNECTION_ID,
        "record_type": "policy",
        "record_id": budget.id,
        "record_revision": revision(budget),
    }


async def lock_transform_budget(db, tenant_id):
    """Stable across period changes, first creation and policy replacement."""
    if db.bind.dialect.name == "postgresql":
        await db.execute(text("SET LOCAL lock_timeout = '5s'"))
        await db.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:key, 0))"),
            {"key": f"native-service-budget:{tenant_id}:transform"},
        )
    elif db.bind.dialect.name == "sqlite":
        # SQLite's writer lock also serializes an absent row in local tests.
        await db.execute(
            text(
                "UPDATE budget_configs SET budget_amount_usd = budget_amount_usd "
                "WHERE org_id = :tenant AND entity_type = 'native_service' AND entity_id = 'transform'"
            ),
            {"tenant": tenant_id},
        )
    else:
        raise unavailable()


async def configuration(db, tenant_id, period):
    if period not in PERIODS:
        raise unavailable()
    return await db.scalar(
        select(BudgetConfig)
        .where(
            BudgetConfig.org_id == tenant_id,
            BudgetConfig.entity_type == ENTITY_TYPE,
            BudgetConfig.entity_id == ENTITY_ID,
            BudgetConfig.period_type == period,
        )
        .execution_options(populate_existing=True)
    )


def _allowance(admission, now, *, candidate=False):
    try:
        admitted = aware(admission["admitted_at"])
        amount = Decimal(admission["limits"]["max_cost"])
        if not amount.is_finite() or amount <= 0 or admitted > now:
            raise ValueError("invalid reservation")
        if candidate and amount != Decimal(admission["selection"]["max_cost"]):
            raise ValueError("candidate reservation differs from selection")
        return admitted, amount
    except (KeyError, AttributeError, ValueError, TypeError, InvalidOperation):
        raise unavailable() from None


def _run_terminal_at(run, observations, admitted, now):
    native = run.native_job_ref
    if (
        not isinstance(native, dict)
        or not native.get("native_id")
        or native.get("tenant_id") != run.tenant_id
        or native.get("project_id") != run.project_id
        or run.provider_state not in {"completed", "failed", "stopped"}
    ):
        return None
    # Use the first immutable matching native terminal observation, not the
    # latest collection poll (which might occur in a later calendar period).
    times = [
        aware(observed_at)
        for payload, observed_at in observations
        if isinstance(payload, dict)
        and payload.get("native_job_ref") == native
        and payload.get("outcome") == run.provider_state
        and admitted <= aware(observed_at) <= now
    ]
    return min(times) if times else None


async def exposure(db, tenant_id, period, now):
    """Disjoint current-period commitments and prior active/unknown carryover.

    Legacy admissions count regardless of their original policy ID or scope. A
    terminal observation before this period ends carryover, not the original hold
    or its unknown historical cost. A timeout or local terminal state proves neither.
    """
    start, end = get_period_start_end(PeriodType(period), now.astimezone(UTC).date())
    committed, retained, historical = Decimal(0), Decimal(0), Decimal(0)
    count, retained_count = 0, 0

    def add(admitted, amount, terminal):
        nonlocal committed, retained, historical, count, retained_count
        if admitted.date() >= start:
            committed += amount
            count += 1
        elif terminal is None or terminal.date() >= start:
            retained += amount
            retained_count += 1
        else:
            historical += amount

    runs = (
        await db.scalars(
            select(Run)
            .where(
                Run.tenant_id == tenant_id,
                Run.service_id == ENTITY_ID,
                Run.origin == "adp_submitted",
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    observations = {}
    for run_id, payload, observed_at in (
        await db.execute(
            select(
                ProviderObservation.run_id,
                ProviderObservation.payload,
                ProviderObservation.observed_at,
            )
            .join(Run, (Run.tenant_id == ProviderObservation.tenant_id) & (Run.run_id == ProviderObservation.run_id))
            .where(Run.tenant_id == tenant_id, Run.service_id == ENTITY_ID, Run.origin == "adp_submitted")
        )
    ).all():
        observations.setdefault(run_id, []).append((payload, observed_at))
    for run in runs:
        admitted, amount = _allowance(run.admission, now)
        add(admitted, amount, _run_terminal_at(run, observations.get(run.run_id, []), admitted, now))

    # The worker's terminal proof and completion timestamp commit together.
    # Group work generations before joining so redelivery cannot multiply holds.
    completed = (
        select(
            SetupWork.tenant_id,
            SetupWork.operation_id,
            func.max(SetupWork.completed_at).label("completed_at"),
        )
        .where(SetupWork.tenant_id == tenant_id)
        .group_by(SetupWork.tenant_id, SetupWork.operation_id)
        .subquery()
    )
    candidates = (
        await db.execute(
            select(SetupIntent, BindingOperation, completed.c.completed_at)
            .outerjoin(
                BindingOperation, (BindingOperation.tenant_id == SetupIntent.tenant_id) & (BindingOperation.operation_id == SetupIntent.operation_id)
            )
            .outerjoin(completed, (completed.c.tenant_id == SetupIntent.tenant_id) & (completed.c.operation_id == SetupIntent.operation_id))
            .where(
                SetupIntent.tenant_id == tenant_id,
                SetupIntent.service_id == ENTITY_ID,
                SetupIntent.request["action"].as_string() == "qualify_transform",
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    for intent, operation, completed_at in candidates:
        admitted, amount = _allowance(intent.request, now, candidate=True)
        readback = operation.readback_ref or {} if operation else {}
        terminal = None
        if (
            operation
            and operation.state == "succeeded"
            and readback.get("terminal_observed") is True
            and readback.get("native_id")
            and readback.get("artifact")
            and completed_at is not None
        ):
            observed = aware(completed_at)
            if admitted <= observed <= now:
                terminal = observed
        add(admitted, amount, terminal)
    return {
        "period_start": start,
        "period_end": end,
        "committed_allowance_usd": committed,
        "retained_allowance_usd": retained,
        "historical_terminal_allowance_usd": historical,
        "exposure_usd": committed + retained,
        "current_period_admissions": count,
        "retained_admissions": retained_count,
        "observed_native_cost_usd": None,
        "cost_status": "unknown",
    }


async def require_transform_budget(db, limits, scope, now, replay):
    reference = limits.get("policy_ref")
    if not isinstance(reference, dict) or reference.get("tenant_id") != scope["tenant_id"]:
        raise unavailable()
    await lock_transform_budget(db, scope["tenant_id"])
    previous = await replay()
    if previous is not None:
        return previous
    budget = await db.scalar(
        select(BudgetConfig)
        .where(
            BudgetConfig.id == reference.get("record_id"),
            BudgetConfig.org_id == scope["tenant_id"],
            BudgetConfig.entity_type == ENTITY_TYPE,
            BudgetConfig.entity_id == ENTITY_ID,
            BudgetConfig.enforcement_mode == "hard",
        )
        .execution_options(populate_existing=True)
    )
    if budget is None or budget.period_type not in PERIODS or reference != policy_reference(budget, scope["project_id"]):
        raise unavailable()
    _, amount = _allowance({"admitted_at": now.isoformat(), "limits": limits}, now)
    budgets = (
        await db.scalars(
            select(BudgetConfig)
            .where(
                BudgetConfig.org_id == scope["tenant_id"],
                BudgetConfig.entity_type == ENTITY_TYPE,
                BudgetConfig.entity_id == ENTITY_ID,
            )
            .execution_options(populate_existing=True)
        )
    ).all()
    # An authored daily cap cannot be bypassed by selecting a monthly reference.
    for current in budgets:
        if current.period_type not in PERIODS or current.enforcement_mode != "hard":
            raise unavailable()
        status = await exposure(db, scope["tenant_id"], current.period_type, now)
        if status["exposure_usd"] + amount > current.budget_amount_usd:
            raise HTTPException(
                409,
                detail={
                    "code": "budget_exhausted",
                    "scope": "native_service",
                    "service_id": "transform",
                    "period_type": current.period_type,
                    "message": (
                        "The Transform allowance cannot cover this run. "
                        "A tenant administrator can review committed allowances and active or unknown carryover."
                    ),
                },
            )
    return None
