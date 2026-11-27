# ruff: noqa: F811
"""Late scoped receipts repair cancelled off-mode work without erasing gaps."""

from dataclasses import replace
from decimal import Decimal

import pytest

from src.budget.enforcement_settings import BudgetAccountingGap, flow_key, read_enforcement
from src.orchestration import flow_meter
from src.shared.models.budget import BudgetSettlementReceipt
from tests.orchestration.test_flow_meter import authority, meter  # noqa: F401


def receipt(meter, **changes):
    values = dict(
        org_id=meter.policy.org_id,
        request_id="cancelled",
        allocation_key="allocation",
        user_id="worker",
        total_tokens=12,
        cost_usd=Decimal("0.25"),
        reservation_scope_keys=[meter.target.key()],
    )
    return BudgetSettlementReceipt(**(values | changes))


async def seed(meter, session):
    assert await meter.store.observe("cancelled", [meter.target])
    gap = BudgetAccountingGap(request_id="cancelled", scope_key=flow_key(meter.policy.org_id, "flow"))
    session.add(gap)
    await session.commit()
    assert await meter.store.snapshot(meter.target) is None
    return gap


async def reconcile(meter, session):
    return await flow_meter.reconcile_flow_meter(session, org_id=meter.policy.org_id, flow_id="flow", policy=meter.policy)


async def test_late_receipt_repairs_off_mode_gap_and_preserves_other_spend(meter, db_session_factory):
    await meter.store.reserve("prior", Decimal(7), [meter.target])
    await meter.store.reconcile("prior", Decimal(7), [meter.target])
    async with db_session_factory() as session:
        gap = await seed(meter, session)
        meter.policy._budget_accounting_incomplete = True
        session.add(receipt(meter))
        await session.commit()
        assert (await reconcile(meter, session)).total_usd == Decimal("7.25")
        assert gap.resolved_at is not None
        assert not meter.policy._budget_accounting_incomplete
        assert not (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        await session.commit()
        assert await session.get(BudgetAccountingGap, "cancelled") is gap
        assert (await reconcile(meter, session)).total_usd == Decimal("7.25")


@pytest.mark.parametrize("proof", ["missing", "unattested", "other_scope", "other_tenant", "negative"])
async def test_unknown_or_untrusted_usage_never_resolves_gap(meter, db_session_factory, proof):
    async with db_session_factory() as session:
        gap = await seed(meter, session)
        changes = {
            "unattested": {"reservation_scope_keys": None},
            "other_scope": {"reservation_scope_keys": [meter.target.key() + "-other"]},
            "other_tenant": {"org_id": "other"},
            "negative": {"cost_usd": Decimal("-0.01")},
        }
        if proof != "missing":
            session.add(receipt(meter, **changes[proof]))
            await session.commit()
        before = await meter.client.hgetall(meter.target.key())
        assert await reconcile(meter, session) is None
        assert gap.resolved_at is None
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        assert await meter.client.hgetall(meter.target.key()) == before


async def test_sql_rollback_after_redis_settlement_is_recoverable(meter, db_session_factory):
    async with db_session_factory() as session:
        await seed(meter, session)
        session.add(receipt(meter))
        await session.commit()
        assert (await reconcile(meter, session)).total_usd == Decimal("0.25")
        await session.rollback()  # crash window: SQL still blocks, Redis no longer has marker
    async with db_session_factory() as session:
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        assert (await reconcile(meter, session)).total_usd == Decimal("0.25")
        assert not (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete


async def test_receipt_after_live_finalizer_still_resolves_sql_gap(meter, db_session_factory):
    async with db_session_factory() as session:
        await seed(meter, session)
        session.add(receipt(meter))
        await session.commit()
        await meter.store.reconcile("cancelled", Decimal("0.25"), [meter.target])
        assert await meter.store.unresolved_requests(meter.target) == []
        assert (await reconcile(meter, session)).total_usd == Decimal("0.25")
        assert not (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete


@pytest.mark.parametrize("missing", [False, True])
async def test_related_lifetime_must_settle_before_flow_is_released(meter, db_session_factory, missing):
    run = replace(meter.target, entity_type="run", entity_id="worker", require_initialization=False)
    async with db_session_factory() as session:
        gap = await seed(meter, session)
        if not missing:
            assert await meter.store.observe("cancelled", [run])
        session.add(receipt(meter, reservation_scope_keys=[meter.target.key(), run.key()]))
        await session.commit()
        result = await reconcile(meter, session)
        assert (result is None) is missing
        assert (gap.resolved_at is None) is missing
        if not missing:
            assert Decimal((await meter.client.hget(run.key(), "cancelled")).split(":")[0]) == Decimal("0.25")


@pytest.mark.parametrize("damage", ["missing", "anchor", "retained", "conflicting_amount"])
async def test_receipt_never_manufactures_or_overwrites_accounting(meter, db_session_factory, damage):
    async with db_session_factory() as session:
        gap = await seed(meter, session)
        session.add(receipt(meter))
        await session.commit()
        key = meter.target.key()
        if damage == "missing":
            await meter.client.delete(key)
        elif damage == "anchor":
            await meter.client.hdel(key, "__initialized__")
        elif damage == "retained":
            await meter.client.hset(key, "retained:cancelled", "0:1000")
        else:
            await meter.store.reconcile("cancelled", Decimal("0.5"), [meter.target])
        before = await meter.client.hgetall(key)
        await reconcile(meter, session)
        assert gap.resolved_at is None
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        assert await meter.client.hgetall(key) == before


async def test_observed_receipt_primitive_never_extends_an_expired_entry(meter):
    await meter.store.observe("expired", [meter.target])
    await meter.client.hset(meter.target.key(), "expired", "0:999")
    before = await meter.client.hgetall(meter.target.key())
    assert not await meter.store.reconcile_observed_receipt("expired", Decimal("0.25"), meter.target)
    assert await meter.client.hgetall(meter.target.key()) == before


async def test_resolving_one_receipt_does_not_clear_another_gap(meter, db_session_factory):
    async with db_session_factory() as session:
        await seed(meter, session)
        await meter.store.observe("still-unknown", [meter.target])
        session.add(BudgetAccountingGap(request_id="still-unknown", scope_key=flow_key(meter.policy.org_id, "flow")))
        session.add(receipt(meter))
        await session.commit()
        assert await reconcile(meter, session) is None
        assert (await session.get(BudgetAccountingGap, "cancelled")).resolved_at is not None
        assert (await session.get(BudgetAccountingGap, "still-unknown")).resolved_at is None
        assert meter.policy._budget_accounting_incomplete


@pytest.mark.parametrize("value", ["broken", "0:inf", "nan:1000", "1:1000"])
async def test_malformed_observation_marker_stays_untouched(meter, value):
    run = replace(meter.target, entity_type="run", entity_id="worker", require_initialization=False)
    await meter.store.observe("cancelled", [run])
    await meter.client.hset(run.key(), "unbounded:cancelled", value)
    before = await meter.client.hgetall(run.key())
    assert not await meter.store.reconcile_observed_receipt("cancelled", Decimal("0.25"), run)
    assert await meter.client.hgetall(run.key()) == before


async def missing_observation_evidence(meter, session, *, usage=True, receipt_changes=None):
    from datetime import UTC, datetime

    from src.shared.models.usage import UsageLog

    started = datetime.fromtimestamp(meter.clock[0] - 10, UTC)
    gap = BudgetAccountingGap(request_id="cancelled", scope_key=flow_key(meter.policy.org_id, "flow"), created_at=started)
    session.add(gap)
    session.add(receipt(meter, **(receipt_changes or {})))
    if usage:
        session.add(
            UsageLog(
                org_id=meter.policy.org_id,
                request_id="cancelled",
                user_id="worker",
                flow_id="flow",
                project_id="project",
                timestamp=started,
                department_id="",
                team_id="",
                model="openai.test",
                input_tokens=10,
                output_tokens=2,
                cost_usd=Decimal("0.25"),
                latency_ms=50,
                status_code=200,
            )
        )
    await session.commit()
    return gap


async def test_failed_initial_observation_restores_receipt_in_live_scopes_once(meter, db_session_factory):
    run = replace(meter.target, entity_type="run", entity_id="worker", require_initialization=False)
    chain = replace(run, entity_type="chain", entity_id="chain")
    for scope in [meter.target, run, chain]:
        assert await meter.store.observe("prior", [scope])
        await meter.store.reconcile("prior", Decimal(7), [scope])
    # Keep this fixture above the flow-retention renewal floor so the TTL
    # comparison measures receipt restoration, not independent maintenance.
    # Field deadlines and the run/chain expirations remain unchanged.
    await meter.client.expire(meter.target.key(), meter.target.ttl_seconds + 60)
    before = {scope.key(): await meter.client.hgetall(scope.key()) for scope in [meter.target, run, chain]}
    ttls = {scope.key(): await meter.client.pttl(scope.key()) for scope in [meter.target, run, chain]}
    async with db_session_factory() as session:
        await missing_observation_evidence(meter, session, receipt_changes={"reservation_scope_keys": [meter.target.key(), run.key(), chain.key()]})
        session.add(BudgetAccountingGap(request_id="another-gap", scope_key=flow_key(meter.policy.org_id, "flow")))
        await session.commit()
        assert (await reconcile(meter, session)).total_usd == Decimal("7.25")
        assert (await session.get(BudgetAccountingGap, "cancelled")).resolved_at is not None
        assert (await session.get(BudgetAccountingGap, "another-gap")).resolved_at is None
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        await session.rollback()  # Redis succeeded, gap update did not commit.
    async with db_session_factory() as session:
        assert (await reconcile(meter, session)).total_usd == Decimal("7.25")
        await session.commit()
    for scope in [meter.target, run, chain]:
        fields = await meter.client.hgetall(scope.key())
        value = fields.pop("cancelled")
        assert Decimal(value.split(":")[0]) == Decimal("0.25")
        assert fields == before[scope.key()]
        assert await meter.client.pttl(scope.key()) <= ttls[scope.key()]


@pytest.mark.parametrize(
    "damage", ["no_usage", "foreign_receipt", "wrong_scope", "no_counter", "no_anchor", "historical", "existing", "marker", "expired_usage"]
)
async def test_missing_observation_restoration_requires_complete_proof(meter, db_session_factory, damage):
    async with db_session_factory() as session:
        changes = {"org_id": "other"} if damage == "foreign_receipt" else {"reservation_scope_keys": ["other"]} if damage == "wrong_scope" else {}
        gap = await missing_observation_evidence(meter, session, usage=damage != "no_usage", receipt_changes=changes)
        key = meter.target.key()
        if damage == "no_counter":
            await meter.client.delete(key)
        elif damage == "no_anchor":
            await meter.client.hdel(key, "__initialized__")
        elif damage == "historical":
            await meter.client.hset(key, "__historical_spend__", "7:999999999")
        elif damage == "existing":
            await meter.client.hset(key, "cancelled", "1:999999999")
        elif damage == "marker":
            await meter.client.hset(key, "unbounded:cancelled", "0:999999999")
        elif damage == "expired_usage":
            meter.clock[0] += meter.target.ttl_seconds + 1
            # The existing flow-retention upgrade may extend the anchor; take
            # that unrelated maintenance out of the recovery comparison.
            await meter.store.extend_flow_retention(meter.target)
        before = await meter.client.hgetall(key)
        await reconcile(meter, session)
        assert gap.resolved_at is None
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        assert await meter.client.hgetall(key) == before


@pytest.mark.parametrize("observation_landed", [False, True])
async def test_project_charge_is_retained_once_before_flow_gap_resolves(meter, db_session_factory, observation_landed):
    from src.budget.project_budget import project_target

    project = project_target(meter.policy.org_id, "project")
    await meter.store.initialize_project_meter(project, Decimal(7))
    if observation_landed:
        assert await meter.store.observe("cancelled", [project])
    # A separate obligation must remain outstanding throughout recovery.
    assert await meter.store.observe("other-live", [project])
    other = {k: v for k, v in (await meter.client.hgetall(project.key())).items() if "other-live" in k}
    async with db_session_factory() as session:
        await missing_observation_evidence(meter, session, receipt_changes={"reservation_scope_keys": [meter.target.key(), project.key()]})
        assert (await reconcile(meter, session)).total_usd == Decimal("0.25")
        assert (await session.get(BudgetAccountingGap, "cancelled")).resolved_at is not None
        await session.rollback()
    async with db_session_factory() as session:
        assert (await reconcile(meter, session)).total_usd == Decimal("0.25")
        await session.commit()
    fields = await meter.client.hgetall(project.key())
    assert fields["__settled__"] == "7.25:1000000000000000"
    assert {k: v for k, v in fields.items() if "other-live" in k} == other
    assert await meter.client.get(project.key() + ":settled:cancelled") == "0.250000"
    assert await meter.client.ttl(project.key()) == -1
    assert await meter.store.snapshot(project) is None  # Other live usage still unknown.


@pytest.mark.parametrize("observation_landed", [False, True])
@pytest.mark.parametrize("damage", ["missing", "anchor", "settled", "foreign_project", "conflicting_proof", "smaller_proof"])
async def test_project_restoration_does_not_clear_gap_without_its_proof(meter, db_session_factory, damage, observation_landed):
    from src.budget.project_budget import project_target

    project = project_target(meter.policy.org_id, "other" if damage == "foreign_project" else "project")
    await meter.store.initialize_project_meter(project, Decimal(7))
    if observation_landed:
        assert await meter.store.observe("cancelled", [project])
    if damage == "missing":
        await meter.client.delete(project.key())
    elif damage == "anchor":
        await meter.client.hdel(project.key(), "__initialized__")
    elif damage == "settled":
        await meter.client.hset(project.key(), "__settled__", "malformed")
    elif damage in {"conflicting_proof", "smaller_proof"}:
        await meter.client.set(project.key() + ":settled:cancelled", "0.5" if damage == "conflicting_proof" else "0.1")
    before = await meter.client.hgetall(project.key())
    async with db_session_factory() as session:
        gap = await missing_observation_evidence(meter, session, receipt_changes={"reservation_scope_keys": [meter.target.key(), project.key()]})
        await reconcile(meter, session)
        assert gap.resolved_at is None
        assert (await read_enforcement(session, org_id=meter.policy.org_id, flow_id="flow")).accounting_incomplete
        assert await meter.client.hget(meter.target.key(), "cancelled") is None
        assert await meter.client.hgetall(project.key()) == before
