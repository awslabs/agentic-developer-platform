"""Product/project native DevOps allowances, separate from model spend.

Durable runs reserve their admitted upper allowance. Native completion is not a
billing settlement; unobserved outcomes retain exposure across calendar periods.
"""

import hashlib
import json
from decimal import Decimal, InvalidOperation

from fastapi import HTTPException
from l5_services.devops.results import TERMINAL_STATUS
from l5_services.models.evidence import ProviderObservation
from l5_services.models.run import Run
from sqlalchemy import and_, or_, select

from src.budget.native_service_budget import ENTITY_TYPE, PERIODS, aware, lock_native_budget, policy_reference
from src.budget.utils import get_period_start_end
from src.shared.models.budget import BudgetConfig
from src.shared.schemas.budget import PeriodType

SERVICE_ID = "devops"


def unavailable():
    return HTTPException(
        409,
        detail={
            "code": "devops_budget_unavailable",
            "message": "Review this Product project's native DevOps allowance and current policy reference.",
        },
    )


def entity_id(scope):
    try:
        selected = [scope[field] for field in ("tenant_id", "product_id", "project_id")]
        if any(not isinstance(value, str) or not value or len(value) > 255 for value in selected):
            raise ValueError("invalid budget scope")
    except (KeyError, TypeError, ValueError):
        raise unavailable() from None
    # Length-delimited JSON prevents ambiguous IDs and fits BudgetConfig's key.
    return SERVICE_ID + ":" + hashlib.sha256(json.dumps(selected, separators=(",", ":")).encode()).hexdigest()


async def lock_devops_budget(db, scope):
    await lock_native_budget(db, scope["tenant_id"], entity_id(scope), unavailable)


def budget_scope(scope):
    return (BudgetConfig.org_id == scope["tenant_id"], BudgetConfig.entity_type == ENTITY_TYPE, BudgetConfig.entity_id == entity_id(scope))


async def configuration(db, scope, period):
    if period not in PERIODS:
        raise unavailable()
    return await db.scalar(
        select(BudgetConfig).where(*budget_scope(scope), BudgetConfig.period_type == period).execution_options(populate_existing=True)
    )


def allowance(admission, now):
    try:
        admitted = aware(admission["admitted_at"])
        amount = Decimal(admission["limits"]["max_cost"])
        if not amount.is_finite() or amount <= 0 or admitted > now:
            raise ValueError("invalid reservation")
        return admitted, amount
    except (KeyError, AttributeError, ValueError, TypeError, InvalidOperation):
        raise unavailable() from None


def terminal_at(run, observations, admitted, now):
    native = run.native_job_ref
    statuses = {status for status, outcome in TERMINAL_STATUS.items() if outcome == run.provider_state}
    if (
        not isinstance(native, dict)
        or not native.get("record_id")
        or not native.get("record_revision")
        or native.get("tenant_id") != run.tenant_id
        or native.get("project_id") != run.project_id
        or not statuses
    ):
        return None
    # Only the adapter's immutable matching native observation ends carryover.
    # A later collection poll must not move the original terminal date forward.
    times = [
        aware(observed_at)
        for payload, observed_at in observations
        if isinstance(payload, dict)
        and payload.get("native_job_ref") == native
        and payload.get("outcome") == run.provider_state
        and payload.get("status") in statuses
        and admitted <= aware(observed_at) <= now
    ]
    return min(times) if times else None


async def exposure(db, scope, period, now):
    entity_id(scope)
    if period not in PERIODS:
        raise unavailable()
    now = aware(now)
    start, end = get_period_start_end(PeriodType(period), now.date())
    filters = (
        Run.tenant_id == scope["tenant_id"],
        Run.product_id == scope["product_id"],
        Run.project_id == scope["project_id"],
        Run.service_id == SERVICE_ID,
        or_(
            Run.admission["causal_origin"].as_string().in_(("incident", "operational_review")),
            and_(
                Run.admission["causal_origin"].as_string() == "manual",
                Run.input["capability"].as_string() == "release_readiness",
                Run.input["devops_input"]["kind"].as_string() == "release_readiness",
                Run.input["devops_input"]["code_review"].as_string().is_not(None),
            ),
        ),
        Run.origin == "adp_submitted",
    )
    runs = (await db.scalars(select(Run).where(*filters).execution_options(populate_existing=True))).all()
    observations = {}
    for run_id, payload, observed_at in (
        await db.execute(
            select(ProviderObservation.run_id, ProviderObservation.payload, ProviderObservation.observed_at)
            .join(Run, (Run.tenant_id == ProviderObservation.tenant_id) & (Run.run_id == ProviderObservation.run_id))
            .where(*filters)
        )
    ).all():
        observations.setdefault(run_id, []).append((payload, observed_at))
    committed, retained, historical = Decimal(0), Decimal(0), Decimal(0)
    count, retained_count = 0, 0
    for run in runs:
        admitted, amount = allowance(run.admission, now)
        terminal = terminal_at(run, observations.get(run.run_id, []), admitted, now)
        # Include original admissions even after policy replacement or deletion.
        if admitted.date() >= start:
            committed += amount
            count += 1
        elif terminal is None or terminal.date() >= start:
            retained += amount
            retained_count += 1
        else:
            historical += amount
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


async def require_devops_budget(db, limits, scope, now, replay):
    entity_id(scope)
    reference = limits.get("policy_ref")
    if not isinstance(reference, dict) or reference.get("tenant_id") != scope["tenant_id"] or reference.get("project_id") != scope["project_id"]:
        raise unavailable()
    await lock_devops_budget(db, scope)
    previous = await replay()
    if previous is not None:
        return previous
    budget = await db.scalar(
        select(BudgetConfig)
        .where(
            *budget_scope(scope),
            BudgetConfig.id == reference.get("record_id"),
            BudgetConfig.enforcement_mode == "hard",
        )
        .execution_options(populate_existing=True)
    )
    if budget is None or budget.period_type not in PERIODS or reference != policy_reference(budget, scope["project_id"]):
        raise unavailable()
    now = aware(now)
    _, amount = allowance({"admitted_at": now.isoformat(), "limits": limits}, now)
    budgets = (await db.scalars(select(BudgetConfig).where(*budget_scope(scope)).execution_options(populate_existing=True))).all()
    # Selecting one period cannot bypass another cap for this same feature.
    for current in budgets:
        if current.period_type not in PERIODS or current.enforcement_mode != "hard":
            raise unavailable()
        status = await exposure(db, scope, current.period_type, now)
        if status["exposure_usd"] + amount > current.budget_amount_usd:
            raise HTTPException(
                409,
                detail={
                    "code": "budget_exhausted",
                    "scope": "product_project_native_service",
                    "service_id": SERVICE_ID,
                    "product_id": scope["product_id"],
                    "project_id": scope["project_id"],
                    "period_type": current.period_type,
                    "message": "This Product project's native DevOps allowance cannot cover the run.",
                },
            )
    return None
