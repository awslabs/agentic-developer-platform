"""Explicit estimates survive cross-store failures without becoming measured usage."""

from dataclasses import replace
from decimal import Decimal
from uuid import uuid4

import pytest
from sqlalchemy import select

from src.budget.enforcement_settings import BudgetAccountingGap, flow_key, read_enforcement
from src.orchestration import budget_writeoff as w
from src.orchestration.budget_read import read_flow_budget
from src.orchestration.models import OrchestrationDecision
from src.orchestration.state import ActorKind
from src.shared.models.budget import BudgetSettlementReceipt
from tests.orchestration.test_cost import _usage
from tests.orchestration.test_shared_budget import budget, engine, session, shared  # noqa: F401


@pytest.fixture
async def candidate(budget):  # noqa: F811
    b, s = budget, budget.s
    s.flow.execution_paused = True
    rid = str(uuid4())
    row = _usage(org_id=s.flow.org_id, address=s.flow.slug + "/story", cost="0", run_id="cancelled-run")
    row.request_id, row.status_code = rid, 499
    gap = BudgetAccountingGap(request_id=rid, scope_key=flow_key(s.flow.org_id, s.flow.id))
    s.session.add_all([row, gap])
    await s.session.flush()
    assert await s.store.observe(rid, [s.target])
    b.request = w.BudgetWriteoffRequest(
        expected_plan_version=s.plan.version,
        expected_plan_hash=s.plan.plan_hash,
        request_id=rid,
        estimated_usd="10",
        reason="Owner approves a conservative USD 10 write-off estimate; actual provider cost remains unknown.",
    )
    b.gap, b.usage, b.rid = gap, row, rid
    return b


async def preview(b):
    result = await w.preview_writeoff(b.s.session, flow_id=b.s.flow.id, actor=b.actor, request=b.request)
    b.request = b.request.model_copy(update={"expected_snapshot": result["snapshot"]})
    return result


async def accept(b):
    return await w.accept_writeoff(b.s.session, flow_id=b.s.flow.id, actor=b.actor, request=b.request)


async def test_exact_gap_audited_without_changing_measured_usage_or_other_fields(candidate):
    b = candidate
    other = BudgetAccountingGap(request_id=str(uuid4()), scope_key=flow_key(b.s.flow.org_id, b.s.flow.id))
    b.s.session.add(other)
    await b.s.session.flush()
    original = await b.s.client.hgetall(b.s.target.key())
    expiry = await b.s.client.pexpiretime(b.s.target.key())
    proposal = await preview(b)
    assert not proposal["measured"] and proposal["basis"] == "owner_approved_writeoff_estimate"
    assert await b.s.client.hgetall(b.s.target.key()) == original
    result = await accept(b)
    assert result["created"] and b.gap.resolved_at is not None and other.resolved_at is None
    assert (await read_enforcement(b.s.session, org_id=b.s.flow.org_id, flow_id=b.s.flow.id)).accounting_incomplete
    assert await b.s.session.get(BudgetSettlementReceipt, (b.s.flow.org_id, b.rid)) is None
    assert b.usage.cost_usd == 0 and b.usage.status_code == 499
    expected = {**original, b.rid: "10:" + original[b.rid].split(":")[1]}
    expected.pop("unbounded:" + b.rid)
    assert await b.s.client.hgetall(b.s.target.key()) == expected
    assert await b.s.client.pexpiretime(b.s.target.key()) == expiry
    assert (await accept(b))["created"] is False
    decisions = list(await b.s.session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind.in_([w.AUTHORIZED, w.SETTLED]))))
    assert len(decisions) == 2 and all(d.actor_kind == "human" and d.actor_id == b.actor.actor_id for d in decisions)


async def test_separate_estimate_and_honest_headroom(candidate):
    b = candidate
    await preview(b)
    await accept(b)
    result = await read_flow_budget(b.s.session, b.s.flow)
    assert not result.accounting_incomplete
    assert result.balance.spent_usd == 0 and result.balance.estimated_spend_usd == 10
    assert result.balance.reserved_usd == 0
    assert result.balance.remaining_usd == b.s.policy.limits.max_spend_usd - 30


@pytest.mark.parametrize(
    "case",
    [
        "service",
        "org_admin",
        "other_tenant",
        "plan",
        "running",
        "wrong_gap",
        "settled",
        "priced",
        "success",
        "missing",
        "changed_amount",
        "bounded",
        "expired",
    ],
)
async def test_ineligible_evidence_cannot_authorize_or_touch_meter(candidate, case):
    b = candidate
    if case == "service":
        b.actor = replace(b.actor, actor_kind=ActorKind.SERVICE)
    elif case == "org_admin":
        b.actor = replace(b.actor, actor_role="org_admin")
    elif case == "other_tenant":
        b.actor = replace(b.actor, org_id="foreign")
    elif case == "plan":
        b.request = b.request.model_copy(update={"expected_plan_version": 999})
    elif case == "running":
        b.s.flow.execution_paused = False
    elif case == "wrong_gap":
        b.gap.scope_key = "flow:foreign:other"
    elif case == "settled":
        from src.shared.models.base import utcnow

        b.gap.resolved_at = utcnow()
    elif case == "priced":
        b.usage.cost_usd = Decimal(3)
    elif case == "success":
        b.usage.status_code = 200
    elif case == "missing":
        await b.s.client.delete(b.s.target.key())
    elif case == "changed_amount":
        await b.s.client.hset(b.s.target.key(), b.rid, "1:9999999999")
    elif case == "bounded":
        await b.s.client.hset(b.s.target.key(), "bounded:" + b.rid, "0:9999999999")
    elif case == "expired":
        await b.s.client.hset(b.s.target.key(), b.rid, "0:1")
    await b.s.session.flush()
    before = await b.s.client.hgetall(b.s.target.key())
    with pytest.raises(ValueError):
        await preview(b)
    assert await b.s.client.hgetall(b.s.target.key()) == before
    assert not list(await b.s.session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind == w.AUTHORIZED)))


async def test_stale_preview_never_authorizes(candidate):
    b = candidate
    await preview(b)
    b.request = b.request.model_copy(update={"estimated_usd": Decimal(11)})
    with pytest.raises(w.BudgetWriteoffError, match="preview_changed"):
        await accept(b)
    assert b.gap.resolved_at is None


async def test_redis_success_sql_interruption_replays_durable_authorization(candidate, monkeypatch):
    b = candidate
    await preview(b)
    original = w.retain_writeoff

    async def interrupted(*args):
        assert await original(*args)
        raise RuntimeError("interrupted before SQL resolution")

    monkeypatch.setattr(w, "retain_writeoff", interrupted)
    with pytest.raises(RuntimeError):
        await accept(b)
    await b.s.session.rollback()
    await b.s.session.refresh(b.s.flow)
    monkeypatch.setattr(w, "retain_writeoff", original)
    assert (await accept(b))["created"]
    assert (await b.s.store.snapshot(b.s.target)).total_usd == 30
    assert (await accept(b))["created"] is False


async def test_changed_meter_after_authorization_retains_gap(candidate, monkeypatch):
    b = candidate
    await preview(b)
    original = w.retain_writeoff

    async def changed(store, target, data, decision):
        await b.s.client.hset(target.key(), b.rid, "7:9999999999")
        return await original(store, target, data, decision)

    monkeypatch.setattr(w, "retain_writeoff", changed)
    with pytest.raises(w.BudgetWriteoffError, match="meter_changed"):
        await accept(b)
    assert b.gap.resolved_at is None
    auth, done = w.identities(b.actor.org_id, b.s.flow.id, b.rid)
    assert await b.s.session.get(OrchestrationDecision, auth)
    assert await b.s.session.get(OrchestrationDecision, done) is None


async def test_completed_writeoff_rejects_changed_amount(candidate):
    b = candidate
    await preview(b)
    await accept(b)
    b.request = b.request.model_copy(update={"estimated_usd": Decimal(12)})
    with pytest.raises(w.BudgetWriteoffError, match="authorization_conflict"):
        await accept(b)
    assert (await b.s.store.snapshot(b.s.target)).total_usd == 30


@pytest.mark.parametrize("verb", ["preview", "accept"])
async def test_routes_refuse_non_admin_before_reading_evidence(verb):
    from types import SimpleNamespace

    from src.admin.exceptions import AccessDeniedError
    from src.orchestration import shared_budget_routes

    with pytest.raises(AccessDeniedError):
        await getattr(shared_budget_routes, verb + "_budget_writeoff")(
            flow_id="flow", body=None, current_user=SimpleNamespace(is_admin=False), db=None
        )


@pytest.mark.parametrize("value", ["0", "-1", "NaN", "Infinity", "0.0000001", "100001"])
def test_estimate_must_be_a_positive_finite_dollar_amount(value):
    from pydantic import ValidationError

    with pytest.raises(ValidationError):
        w.BudgetWriteoffRequest(
            expected_plan_version=1, expected_plan_hash="a" * 64, request_id=uuid4(), estimated_usd=value, reason="Owner-approved explicit estimate"
        )


async def test_existing_receipt_requires_measured_reconciliation(candidate):
    from src.budget.settlement import settle_usage

    b = candidate
    await settle_usage(b.s.session, org_id=b.actor.org_id, request_id=b.rid, user_id=b.usage.user_id, cost=Decimal(2), total_tokens=2, entities=[])
    with pytest.raises(w.BudgetWriteoffError, match="measured_receipt"):
        await preview(b)
    assert b.gap.resolved_at is None


@pytest.fixture
async def related(candidate):
    from src.budget.reservations import ReservationTarget

    b = candidate
    b.usage.chain_id = b.s.flow.id
    targets = [
        ReservationTarget(b.actor.org_id, kind, identity, "run", "lifetime", Decimal(100))
        for kind, identity in (("run", b.usage.agent_run_id), ("chain", b.usage.chain_id))
    ]
    assert await b.s.store.observe(b.rid, targets)
    for target in targets:
        await b.s.client.hset(target.key(), "unrelated", "3:9999999999")
    await b.s.session.flush()
    b.related = targets
    return b


async def test_one_estimate_settles_all_attributed_counters_atomically(related):
    b = related
    originals = {target.key(): await b.s.client.hgetall(target.key()) for target in [b.s.target, *b.related]}
    await preview(b)
    receipt = await accept(b)
    assert set(receipt["meters_before"]) == set(originals)
    for key, before in originals.items():
        expected = {**before, b.rid: "10:" + before[b.rid].split(":")[1]}
        expected.pop("unbounded:" + b.rid)
        assert await b.s.client.hgetall(key) == expected
    assert (await read_flow_budget(b.s.session, b.s.flow)).balance.estimated_spend_usd == 10
    assert await w.flow_writeoff_estimates(b.s.session, b.s.flow, run_id=b.usage.agent_run_id) == {b.rid: Decimal(10)}
    assert await w.flow_writeoff_estimates(b.s.session, b.s.flow, run_id="unrelated-run") == {}


async def test_changed_run_after_authorization_cannot_partially_settle_flow_or_chain(related, monkeypatch):
    b = related
    await preview(b)
    originals = {target.key(): await b.s.client.hgetall(target.key()) for target in [b.s.target, *b.related]}
    real = w.retain_writeoff

    async def changed(store, target, document, decision):
        await b.s.client.hset(b.related[0].key(), b.rid, "4:9999999999")
        return await real(store, target, document, decision)

    monkeypatch.setattr(w, "retain_writeoff", changed)
    with pytest.raises(w.BudgetWriteoffError, match="meter_changed"):
        await accept(b)
    for target in [b.s.target, b.related[1]]:
        assert await b.s.client.hgetall(target.key()) == originals[target.key()]
    assert b.gap.resolved_at is None


async def test_related_scope_crash_replay_retains_exactly_one_charge(related, monkeypatch):
    b = related
    await preview(b)
    real = w.retain_writeoff

    async def interrupted(*args):
        assert await real(*args)
        raise RuntimeError("interrupted after all counters retained estimate")

    monkeypatch.setattr(w, "retain_writeoff", interrupted)
    with pytest.raises(RuntimeError):
        await accept(b)
    await b.s.session.rollback()
    await b.s.session.refresh(b.s.flow)
    monkeypatch.setattr(w, "retain_writeoff", real)
    assert (await accept(b))["created"]
    for target in [b.s.target, *b.related]:
        value = await b.s.client.hget(target.key(), b.rid)
        assert Decimal(value.split(":")[0]) == 10
        assert not await b.s.client.hexists(target.key(), "unbounded:" + b.rid)


async def test_expired_related_fields_do_not_block_live_flow_estimate_or_renew_retention(related):
    b = related
    for target in b.related:
        await b.s.client.hset(target.key(), b.rid, "0:1")
    expiries = {target.key(): await b.s.client.pexpiretime(target.key()) for target in b.related}
    proposal = await preview(b)
    assert all(proposal["meters_before"][target.key()][b.rid] == "0:1" for target in b.related)
    await accept(b)
    for target in b.related:
        assert await b.s.client.hgetall(target.key()) == {b.rid: "10:1", "unrelated": "3:9999999999"}
        assert await b.s.client.pexpiretime(target.key()) == expiries[target.key()]
    assert not (await read_flow_budget(b.s.session, b.s.flow)).accounting_incomplete
    assert await w.flow_writeoff_estimates(b.s.session, b.s.flow, run_id=b.usage.agent_run_id) == {b.rid: Decimal(10)}
    assert b.usage.cost_usd == 0


@pytest.mark.parametrize("disappear_after_settlement", [False, True])
async def test_expired_related_counter_disappears_after_authorization_without_recreation(related, monkeypatch, disappear_after_settlement):
    b = related
    for target in b.related:
        await b.s.client.hset(target.key(), b.rid, "0:1")
    await preview(b)
    real = w.retain_writeoff

    async def interrupted(store, target, document, decision):
        if disappear_after_settlement:
            assert await real(store, target, document, decision)
        await b.s.client.delete(*(target.key() for target in b.related))
        raise RuntimeError("interrupted with expired related counters")

    monkeypatch.setattr(w, "retain_writeoff", interrupted)
    with pytest.raises(RuntimeError):
        await accept(b)
    await b.s.session.rollback()
    await b.s.session.refresh(b.s.flow)
    monkeypatch.setattr(w, "retain_writeoff", real)
    assert (await accept(b))["created"]
    assert (await b.s.store.snapshot(b.s.target)).total_usd == 30
    assert not any([await b.s.client.exists(target.key()) for target in b.related])


@pytest.mark.parametrize("mutation", ["missing_live", "expired_priced", "expired_bounded", "expired_malformed"])
async def test_related_expiration_does_not_bypass_conflicting_evidence(related, monkeypatch, mutation):
    b = related
    if mutation != "missing_live":
        await b.s.client.hset(b.related[0].key(), b.rid, "0:1")
    await preview(b)
    real = w.retain_writeoff

    async def changed(store, target, document, decision):
        key = b.related[0].key()
        if mutation == "missing_live":
            await b.s.client.delete(key)
        elif mutation == "expired_priced":
            await b.s.client.hset(key, b.rid, "7:1")
        elif mutation == "expired_bounded":
            await b.s.client.hset(key, "bounded:" + b.rid, "0:1")
        else:
            await b.s.client.hset(key, b.rid, "0:NaN")
        return await real(store, target, document, decision)

    monkeypatch.setattr(w, "retain_writeoff", changed)
    before = await b.s.client.hgetall(b.s.target.key())
    with pytest.raises(w.BudgetWriteoffError, match="meter_changed"):
        await accept(b)
    assert await b.s.client.hgetall(b.s.target.key()) == before
    assert b.gap.resolved_at is None


@pytest.mark.parametrize("status", [500, 502, 503, 504])
async def test_owner_can_estimate_exact_upstream_error_without_inventing_zero(candidate, status):
    b = candidate
    b.usage.status_code = status
    b.usage.provider_request_id = "upstream-error-request"
    other = BudgetAccountingGap(request_id=str(uuid4()), scope_key=flow_key(b.s.flow.org_id, b.s.flow.id))
    b.s.session.add(other)
    await b.s.session.flush()
    proposed = await preview(b)
    assert proposed["observation_status_code"] == status
    assert proposed["observation_kind"] == "upstream_error_without_usage"
    assert proposed["provider_request_id"] == "upstream-error-request"
    assert proposed["measured"] is False
    result = await accept(b)
    assert result["created"] and b.gap.resolved_at is not None
    assert other.resolved_at is None
    assert b.usage.status_code == status and b.usage.cost_usd == 0
    assert await b.s.session.get(BudgetSettlementReceipt, (b.s.flow.org_id, b.rid)) is None
    balance = await read_flow_budget(b.s.session, b.s.flow)
    assert balance.accounting_incomplete
    assert balance.balance.spent_usd == 0 and balance.balance.estimated_spend_usd == 10


@pytest.mark.parametrize("case", ["no_provider", "empty_provider", "priced", "success", "denial"])
async def test_upstream_writeoff_refuses_unqualified_observations(candidate, case):
    b = candidate
    b.usage.status_code = 503
    b.usage.provider_request_id = "upstream-error-request"
    if case == "no_provider":
        b.usage.provider_request_id = None
    elif case == "empty_provider":
        b.usage.provider_request_id = " "
    elif case == "priced":
        b.usage.pricing_decision = "settled"
    elif case == "success":
        b.usage.status_code = 200
    else:
        b.usage.status_code = 403
    await b.s.session.flush()
    before = await b.s.client.hgetall(b.s.target.key())
    with pytest.raises(w.BudgetWriteoffError, match="unpriced_failed_flow_observation_required"):
        await preview(b)
    assert b.gap.resolved_at is None
    assert await b.s.client.hgetall(b.s.target.key()) == before


async def test_provider_identity_change_invalidates_upstream_error_preview(candidate):
    b = candidate
    b.usage.status_code = 503
    b.usage.provider_request_id = "first-upstream-request"
    await b.s.session.flush()
    await preview(b)
    b.usage.provider_request_id = "different-upstream-request"
    await b.s.session.flush()
    with pytest.raises(w.BudgetWriteoffError, match="preview_changed"):
        await accept(b)
    assert b.gap.resolved_at is None


async def project_observation(b):
    from src.budget.project_budget import project_target

    b.usage.project_id = "original-project"
    # A current relationship cannot relabel a historical request's costs.
    b.s.flow.project_id = "different-project"
    target = project_target(b.actor.org_id, b.usage.project_id)
    await b.s.store.initialize_project_meter(target, Decimal(7))
    assert await b.s.store.observe(b.rid, [target])
    await b.s.session.flush()
    return target


async def test_owner_estimate_reconciles_captured_project_without_measured_debit(candidate):
    b = candidate
    target = await project_observation(b)
    before = await b.s.client.hgetall(target.key())
    report = await preview(b)
    assert report["scope"] == "flow_delivery_and_project" and report["project_scope_key"] == target.key()
    assert await b.s.client.hgetall(target.key()) == before
    assert (await accept(b))["created"]
    after = await b.s.client.hgetall(target.key())
    expected = {**before, b.rid: "10:" + before[b.rid].split(":")[1]}
    expected.pop("unbounded:" + b.rid)
    assert after == expected and await b.s.client.ttl(target.key()) == -1
    assert (await b.s.store.snapshot(target)).total_usd == 17
    assert await b.s.session.get(BudgetSettlementReceipt, (b.actor.org_id, b.rid)) is None
    assert b.usage.cost_usd == 0
    assert not (await accept(b))["created"]
    assert await b.s.client.hgetall(target.key()) == after


async def test_changed_project_after_authorization_cannot_partially_update_flow(candidate, monkeypatch):
    b = candidate
    target = await project_observation(b)
    await preview(b)
    flow_before = await b.s.client.hgetall(b.s.target.key())
    original = w.retain_writeoff

    async def race(store, flow_target, data, decision):
        await b.s.client.hset(target.key(), b.rid, "4:9999999999999")
        return await original(store, flow_target, data, decision)

    monkeypatch.setattr(w, "retain_writeoff", race)
    with pytest.raises(w.BudgetWriteoffError, match="meter_changed"):
        await accept(b)
    assert await b.s.client.hgetall(b.s.target.key()) == flow_before
    assert b.gap.resolved_at is None


@pytest.mark.parametrize("change", ["missing", "foreign", "retained", "expiring", "settled"])
async def test_unavailable_captured_project_cannot_authorize_flow_only_estimate(candidate, change):
    from src.budget.project_budget import project_target

    b = candidate
    target = await project_observation(b)
    if change == "missing":
        await b.s.client.delete(target.key())
    elif change == "foreign":
        await b.s.client.rename(target.key(), project_target("other-tenant", b.usage.project_id).key())
    elif change == "retained":
        await b.s.client.hdel(target.key(), "retained:" + b.rid)
    elif change == "expiring":
        await b.s.client.expire(target.key(), 120)
    else:
        await b.s.client.set(target.key() + ":settled:" + b.rid, "0")
    before = await b.s.client.hgetall(b.s.target.key())
    with pytest.raises(w.BudgetWriteoffError, match="live_unbounded_observation_required"):
        await preview(b)
    assert await b.s.client.hgetall(b.s.target.key()) == before
    assert b.gap.resolved_at is None
    assert not await b.s.session.scalar(select(OrchestrationDecision).where(OrchestrationDecision.kind == w.AUTHORIZED))


async def test_project_and_flow_estimates_replay_after_sql_interruption(candidate, monkeypatch):
    b = candidate
    target = await project_observation(b)
    await preview(b)
    original = w.retain_writeoff

    async def interrupt(*args):
        assert await original(*args)
        raise RuntimeError("lost response after Redis")

    monkeypatch.setattr(w, "retain_writeoff", interrupt)
    with pytest.raises(RuntimeError):
        await accept(b)
    await b.s.session.rollback()
    await b.s.session.refresh(b.s.flow)
    monkeypatch.setattr(w, "retain_writeoff", original)
    assert (await accept(b))["created"]
    assert (await b.s.store.snapshot(target)).total_usd == 17
    assert not (await accept(b))["created"]
