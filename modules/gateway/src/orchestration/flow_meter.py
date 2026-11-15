"""Use the existing reservation accumulator for all model calls in a flow.

The protected authority store records initialization once. It stores no billing
totals. A missing Redis accumulator after that is unknown usage, never a new
zero allowance. Admission holds and model charges use separate reservation keys.
"""

from __future__ import annotations

import math
import os
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal

from starlette.concurrency import run_in_threadpool

from .execution_policy import MAX_WALL_CLOCK_SECONDS, ExecutionPolicy, flow_budget_binding
from .flow_budget import get_flow_reservations
from .models import NodeKind
from .state import NodeState


def meter_target(*, org_id: str, flow_id: str, policy: ExecutionPolicy):
    from src.budget.reservations import ReservationTarget
    from src.shared.schemas.budget import EntityType, PeriodType

    return ReservationTarget(
        org_id=org_id,
        entity_type=EntityType.FLOW.value,
        entity_id=flow_budget_binding(flow_id) + ":models",
        period_type=PeriodType.RUN.value,
        period_start="lifetime",
        headroom_usd=policy.limits.max_spend_usd,
        # Keep the earliest charge through any permitted window extension, not
        # just the initial policy's duration. Renewal cannot exceed this shared
        # wall-clock ceiling. The expiry also covers policies accepted in advance.
        # This does not reconstruct or refresh an already-lost accumulator.
        ttl_seconds=max(
            MAX_WALL_CLOCK_SECONDS + 86400,
            math.ceil((policy.expires_at - datetime.now(UTC)).total_seconds()) + 86400,
        ),
        require_initialization=True,
    )


async def _claim_initialization(*, org_id: str, flow_id: str, allow_create: bool) -> bool:
    from src.agentauth.engine import get_engine_authority_writer

    if os.environ.get("AGENT_AUTHORITY_ENABLED", "false").lower() != "true":
        raise RuntimeError("policy model budgets require protected authority")
    return await run_in_threadpool(
        get_engine_authority_writer().store.claim_policy_budget_initialization,
        tenant_id=org_id,
        flow_id=flow_id,
        allow_create=allow_create,
    )


async def prepare_flow_meter(
    *, org_id: str, flow_id: str, policy: ExecutionPolicy, nodes: list, unexecuted_eval_ids: frozenset[str] = frozenset()
) -> bool:
    from src.budget.config import budget_config

    if not budget_config.budget_reservation_enabled:
        return False
    store = get_flow_reservations()
    if not store.enabled:
        return False
    try:
        fresh = await _claim_initialization(
            org_id=org_id,
            flow_id=flow_id,
            # A flow may create its meter only while nothing has run. A node a plan
            # revision superseded before its first attempt has not run either; it
            # must not keep a never-dispatched flow from ever getting a meter (#7408).
            # Evaluations can also finish before the first worker. Admission proves
            # their absence of dispatch/usage evidence; state alone cannot.
            allow_create=all(
                (
                    n.attempts == 0
                    and (n.kind == NodeKind.GATE.value or n.state in {NodeState.PENDING.value, NodeState.READY.value, NodeState.SUPERSEDED.value})
                )
                or (n.kind == NodeKind.EVAL.value and n.id in unexecuted_eval_ids)
                for n in nodes
            ),
        )
        target = meter_target(org_id=org_id, flow_id=flow_id, policy=policy)
        if fresh:
            outcome = await store.reserve("__initialized__", Decimal(0), [replace(target, require_initialization=False)])
            if outcome is None or not outcome.admitted:
                return False
        if not await store.extend_flow_retention(target):
            return False
        return await store.snapshot(target) is not None
    except Exception:
        return False


async def read_flow_meter(*, org_id: str, flow_id: str, policy: ExecutionPolicy):
    from src.budget.config import budget_config

    store = get_flow_reservations()
    if not budget_config.budget_reservation_enabled or not store.enabled:
        return None
    return await store.snapshot(meter_target(org_id=org_id, flow_id=flow_id, policy=policy))


async def reconcile_flow_meter(session, *, org_id: str, flow_id: str, policy: ExecutionPolicy):
    """Repair missed settlement before admitting subsequent work, never infer $0.

    Receipt and debit commit together. Only the proxy's explicit strict-usage
    attestation binds a receipt to a reservation key; legacy/diagnostic rows are
    insufficient. A failed retry leaves the original conservative meter in place.
    """
    import logging

    from sqlalchemy import select

    from src.budget.config import budget_config
    from src.budget.enforcement_settings import BudgetAccountingGap, flow_key, read_enforcement
    from src.shared.models.budget import BudgetSettlementReceipt

    store = get_flow_reservations()
    if not budget_config.budget_reservation_enabled or not store.enabled:
        return None
    target = meter_target(org_id=org_id, flow_id=flow_id, policy=policy)
    try:
        # Upgrade old field/key deadlines before any receipt can prune a charge.
        # This retains existing accounting only; an absent meter stays refused.
        if not await store.extend_flow_retention(target):
            return None
        gaps = {
            gap.request_id: gap
            for gap in await session.scalars(
                select(BudgetAccountingGap).where(
                    BudgetAccountingGap.scope_key == flow_key(org_id, flow_id), BudgetAccountingGap.resolved_at.is_(None)
                )
            )
        }
        # SQL retains discovery if Redis settled successfully but the process
        # died before committing gap resolution. Never require a model replay.
        ids = sorted(set(await store.unresolved_requests(target)) | gaps.keys())
        # Batch IDs rather than limit matching rows: legacy/untrusted receipts
        # must not starve a later recoverable request.
        for offset in range(0, len(ids), 200):
            receipts = await session.scalars(
                select(BudgetSettlementReceipt).where(
                    BudgetSettlementReceipt.org_id == org_id,
                    BudgetSettlementReceipt.request_id.in_(ids[offset : offset + 200]),
                    BudgetSettlementReceipt.reservation_scope_keys.is_not(None),
                )
            )
            for receipt in receipts:
                if target.key() in (receipt.reservation_scope_keys or []):

                    async def restore_missing(scope):
                        # A missing initial observation has no Redis marker to
                        # reconcile. Its durable gap plus a matching priced usage
                        # row allow adding the receipt's charge, never guessing $0.
                        from src.shared.models.usage import UsageLog

                        gap = gaps.get(receipt.request_id)
                        if gap is None:
                            return False
                        observed = list(
                            await session.scalars(
                                select(UsageLog.timestamp)
                                .where(
                                    UsageLog.org_id == org_id,
                                    UsageLog.request_id == receipt.request_id,
                                    UsageLog.user_id == receipt.user_id,
                                    UsageLog.cost_usd == receipt.cost_usd,
                                    UsageLog.flow_id == flow_id,
                                    *([UsageLog.project_id == scope.entity_id] if scope.entity_type == "project" else []),
                                )
                                .limit(2)
                            )
                        )
                        if len(observed) != 1:
                            return False
                        started = observed[0].replace(tzinfo=UTC) if observed[0].tzinfo is None else observed[0]
                        discovered = gap.created_at.replace(tzinfo=UTC) if gap.created_at.tzinfo is None else gap.created_at
                        if started > discovered:
                            return False
                        if scope.entity_type == "project":
                            if started.timestamp() > store._clock():
                                return False
                            restored = await store.restore_missing_project_observation(receipt.request_id, receipt.cost_usd, scope)
                        else:
                            restored = await store.restore_missing_observation(
                                receipt.request_id, receipt.cost_usd, scope, observed_at=started.timestamp()
                            )
                        if restored:
                            logging.getLogger(__name__).info(
                                "Restored missing observation from scoped settlement receipt org=%s flow=%s request_id=%s scope=%s cost_usd=%s",
                                org_id,
                                flow_id,
                                receipt.request_id,
                                scope.key(),
                                receipt.cost_usd,
                            )
                        return restored

                    # Repair the related lifetime counters before clearing the
                    # flow marker that makes this receipt discoverable. Each key
                    # was captured by the gateway with the original admission.
                    import re

                    from src.budget.reservations import ReservationTarget

                    related_settled = True
                    for key in receipt.reservation_scope_keys:
                        match = re.fullmatch(rf"budget:resv:\{{{re.escape(org_id)}\}}:(run|chain):(.+):run:lifetime", key)
                        if match:
                            lifetime = ReservationTarget(
                                org_id, match[1], match[2], "run", "lifetime", Decimal(0), ttl_seconds=budget_config.budget_run_cap_ttl_seconds
                            )
                            repaired = await store.reconcile_receipt(receipt.request_id, receipt.cost_usd, lifetime, lifetime_receipt=True)
                            if not repaired:
                                repaired = await store.reconcile_observed_receipt(receipt.request_id, receipt.cost_usd, lifetime)
                            if not repaired:
                                repaired = await restore_missing(lifetime)
                            related_settled &= repaired
                        elif receipt.request_id in gaps:
                            project_match = re.fullmatch(rf"budget:resv:\{{{re.escape(org_id)}\}}:project:(.+):run:1970-01-01", key)
                            if project_match:
                                from src.budget.project_budget import project_target

                                project = project_target(org_id, project_match[1])
                                # Existing retained holds follow their normal
                                # settlement path. A missing observation needs
                                # the extra gap/usage proof before adding spend.
                                await store.release_project_receipt(receipt.request_id, receipt.cost_usd, project)
                                related_settled &= await restore_missing(project)
                    # Keep the flow marker discoverable if a related lifetime
                    # counter could not be repaired. Missing scopes stay closed.
                    if not related_settled:
                        continue
                    repaired = await store.reconcile_receipt(receipt.request_id, receipt.cost_usd, target)
                    if not repaired:
                        repaired = await store.reconcile_observed_receipt(receipt.request_id, receipt.cost_usd, target)
                    if not repaired:
                        repaired = await restore_missing(target)
                    if repaired and receipt.request_id in gaps:
                        gaps[receipt.request_id].resolved_at = datetime.now(UTC)
                        await session.flush()
        if any(gap.resolved_at is not None for gap in gaps.values()):
            # Admission loaded this flag before reconciliation. Leaving the
            # stale True would refuse and roll back the resolution on every try.
            posture = await read_enforcement(session, org_id=org_id, flow_id=flow_id)
            policy._budget_accounting_incomplete = posture.accounting_incomplete
        # A strict marker that expired with no receipt (the proxy never reached
        # _log_usage: pod rolled mid-stream, worker killed) is settled at its full
        # reserved bound and recorded as an accounting gap, instead of leaving the
        # whole meter unreadable and the flow refused forever (#7451).
        for request_id in await store.expired_pending_requests(target):
            if await store.settle_expired_pending(request_id, target):
                if await session.get(BudgetAccountingGap, request_id) is None:
                    session.add(BudgetAccountingGap(request_id=request_id, scope_key=target.key(), resolved_at=datetime.now(UTC)))
                    await session.flush()
                logging.getLogger(__name__).warning(
                    "Flow meter settled an unreported request at its reserved bound org=%s flow=%s request_id=%s", org_id, flow_id, request_id
                )
    except Exception:
        logging.getLogger(__name__).warning("Flow receipt reconciliation deferred; unreconciled reservations retained", exc_info=True)
    return await read_flow_meter(org_id=org_id, flow_id=flow_id, policy=policy)


def estimate_policy_model_cost(body: bytes, path: str) -> Decimal:
    """The bounded upper-bound amount for a policy-governed model request.

    Issue #5225 moved the bound itself into ``provider_quotes``, where it is one
    typed, request-bound adapter among the providers still to come. This remains
    as the amount-only view for callers that need just the number, and delegates
    so there is exactly one implementation of the safety margin.

    Prefer ``provider_quotes.quote_request`` in new code: it returns the typed
    quote, which carries the request-byte hash, billing model and pricing
    revision needed to prove the amount belongs to THIS request. A refusal here
    is still a ``ValueError``, so existing callers are unchanged.
    """
    from .provider_quotes import AnthropicTextQuoteAdapter, QuoteRefusedError, QuoteRequest

    # Bound synchronously against the one adapter whose bound needs no provider
    # round trip. Async-only adapters (#5226/#5227) are reachable solely through
    # ``quote_request``; this sync view cannot silently serve them an estimate.
    adapter = AnthropicTextQuoteAdapter()
    if not adapter.handles(path):
        raise ValueError("provider token-count capability required")
    try:
        return adapter.bound(QuoteRequest(body=body, path=path)).total_usd
    except QuoteRefusedError as exc:
        raise ValueError(exc.refusal.detail or exc.refusal.reason) from None
