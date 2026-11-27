"""Task limits remain hard while native OFF accounting retains unknown history."""

# ruff: noqa: F811 -- imported fixtures are bound locally.
import asyncio
import uuid
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest
from sqlalchemy import select

from src.agentauth.bootstrap import BootstrapStore
from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_turns import TaskTurnStore
from src.budget.enforcement_service import BudgetEnforcementService
from src.budget.enforcement_settings import BudgetEnforcementSetting
from src.budget.project_budget import project_target
from src.budget.reservations import ReservationStore
from src.products import work_scope
from src.products.models import Product, Project
from src.shared.models.budget import BudgetSettlementReceipt
from tests.agentauth.test_task_model import client, execute, model, module, runtime, store  # noqa: F401
from tests.budget.test_budget_overshoot import _context
from tests.tasks.test_store import AUTHORITY_TABLE, NOW

SCOPE = {"tenant_id": "tenant-a", "product_id": "product", "project_id": "project", "relationship_revision": 1}
pytestmark = pytest.mark.parametrize("runtime", [{"persona": "agent-task-claude-developer", "work_scope": SCOPE}], indirect=True)


@pytest.fixture
async def accounting(model, db_session, monkeypatch, request):
    db = db_session
    control = BudgetEnforcementSetting(scope_key="global", enabled=False, revision=1, updated_by="operator")
    db.add_all(
        [
            control,
            Project(tenant_id="tenant-a", id="project", name="Example", owner_user_id="owner", budget_meter_initialized=True),
            Product(
                tenant_id="tenant-a",
                id="product",
                name="Example",
                purpose="Test",
                intended_users=[],
                owner_user_id="owner",
                starting_point="idea",
                created_by="owner",
            ),
        ]
    )
    await db.commit()
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    ledger = ReservationStore(None, 86400, client=redis, clock=lambda: NOW.timestamp())
    project = project_target("tenant-a", "project")
    await ledger.initialize_project_meter(project, Decimal("1.5"))
    history = getattr(request, "param", {}).get("history", True)
    if history:
        assert (await ledger.reserve("old-retained", Decimal("0.2"), [project])).admitted
        assert await ledger.observe("old-unbounded", [project])
    historical = await redis.hgetall(project.key())
    if history:
        assert await ledger.snapshot(project) is None

    budget = TaskBudget(BootstrapStore(table_name=AUTHORITY_TABLE, dynamodb_client=model.repository._client), reservations=ledger, clock=lambda: NOW)
    task_target = replace(budget._target(scope="task:" + model.identity.task_id, cap=1), entity_type="run")
    enforcement = BudgetEnforcementService(db_session=db)
    enforcement._reservations = ledger
    # Quote provenance is substituted with the provider in these tests. Native
    # policy reads, SQL project reconciliation and Redis Lua remain real.
    monkeypatch.setattr(enforcement, "_confirm_policy_quote", AsyncMock(return_value=None))
    monkeypatch.setattr(work_scope, "authorize_project_selection", AsyncMock(return_value=work_scope.ProjectAttribution(**SCOPE)))
    context = _context(user_id="owner", org_id="tenant-a")
    context._budget_request_timestamp = NOW
    binding, _, destination = model.service.readiness.return_value
    model.service.readiness.return_value = binding, SimpleNamespace(context=context), destination
    model.service.db, model.service.budget, model.service.enforcement = db, budget, enforcement

    async def committed_usage(**kwargs):
        # External usage transport supplies the exact verified receipt before
        # native project reconciliation may release only this request's hold.
        db.add(
            BudgetSettlementReceipt(
                org_id="tenant-a",
                request_id=kwargs["request_id"],
                user_id="owner",
                allocation_key="test",
                cost_usd=kwargs["cost_usd"],
                total_tokens=5,
                reservation_scope_keys=[target.key() for target in context._budget_admission_targets],
            )
        )
        await db.commit()

    model.service.usage_writer = AsyncMock(side_effect=committed_usage)
    state = SimpleNamespace(
        model=model,
        db=db,
        control=control,
        redis=redis,
        ledger=ledger,
        budget=budget,
        enforcement=enforcement,
        context=context,
        project=project,
        task=task_target,
        historical=historical,
    )
    yield state
    await ledger.close()


async def next_turn(state):
    model = state.model
    model.turn_id = str(uuid.uuid4())
    task = model.repository.read_task(model.identity.task_id)
    TaskTurnStore(model.repository, clock=lambda: NOW).commit(
        identity=model.identity, request_id=model.turn_id, expected_transcript_version=int(task["turn_count"]) + 1, allow_autonomous=True
    )


async def assert_history_retained(state, *, additional_actual=Decimal(0)):
    current = await state.redis.hgetall(state.project.key())
    historical = {name: value for name, value in state.historical.items() if name != "__settled__"}
    assert {name: current[name] for name in historical} == historical
    before_amount, before_expiry = state.historical["__settled__"].split(":")
    amount, expiry = current["__settled__"].split(":")
    assert Decimal(amount) == Decimal(before_amount) + additional_actual
    assert expiry == before_expiry
    assert await state.ledger.snapshot(state.project) is None


async def test_off_completes_and_settles_current_request_without_rewriting_unknown_project_history(accounting):
    s = accounting
    result = await execute(s.model)
    assert result["operation_status"] == "confirmed" and result["reservation_status"] == "settled"
    assert not s.context._budget_enforcement_enabled
    assert s.task.key() not in [target.key() for target in s.context._budget_admission_targets]
    assert (await s.ledger.snapshot(s.task)).total_usd == Decimal(".001")
    assert Decimal(await s.redis.get(s.project.key() + ":settled:" + s.model.turn_id)) == Decimal(".001")
    assert not await s.redis.hexists(s.project.key(), s.model.turn_id)
    await assert_history_retained(s, additional_actual=Decimal(".001"))
    before = await s.redis.hgetall(s.task.key())
    assert await execute(s.model) == result
    assert await s.redis.hgetall(s.task.key()) == before
    assert len(list(await s.db.scalars(select(BudgetSettlementReceipt)))) == 1
    s.model.provider.assert_awaited_once()


async def test_next_turn_reads_live_on_and_unknown_project_history_still_blocks(accounting):
    s = accounting
    assert (await execute(s.model))["operation_status"] == "confirmed"
    before = await s.redis.hgetall(s.task.key())
    s.control.enabled = True
    await s.db.commit()
    await next_turn(s)
    result = await execute(s.model)
    assert result["operation_status"] == "rejected" and result["error_code"] == "budget_exceeded"
    assert s.context._budget_enforcement_enabled
    assert await s.redis.hgetall(s.task.key()) == before
    await assert_history_retained(s, additional_actual=Decimal(".001"))
    s.model.provider.assert_awaited_once()


@pytest.mark.parametrize("failure", ["cap", "unknown", "lost", "reserve_unavailable"])
async def test_off_task_allowance_remains_strict_before_any_observation_or_provider(accounting, monkeypatch, failure):
    s = accounting
    await s.budget._initialize(s.task)
    if failure == "cap":
        assert (await s.ledger.reserve("earlier-task-turn", Decimal(".995"), [s.task])).admitted
        await s.ledger.reconcile("earlier-task-turn", Decimal(".995"), [s.task])
    elif failure == "unknown":
        assert (await s.ledger.reserve("earlier-task-turn", Decimal(".2"), [s.task])).admitted
        await s.ledger.mark_unknown("earlier-task-turn", s.task)
    elif failure == "lost":
        await s.redis.delete(s.task.key())  # Simulated Redis loss; initialization fence must reject it.
    else:
        monkeypatch.setattr(s.ledger, "reserve", AsyncMock(return_value=None))
    before = await s.redis.hgetall(s.task.key())
    observe = AsyncMock(wraps=s.ledger.observe)
    monkeypatch.setattr(s.ledger, "observe", observe)
    result = await execute(s.model)
    assert result["operation_status"] == "rejected" and result["handoff"] == "not_started"
    assert result["error_code"] == "budget_exceeded"
    assert await s.redis.hgetall(s.task.key()) == before
    assert await s.redis.hgetall(s.project.key()) == s.historical
    observe.assert_not_awaited()
    s.model.provider.assert_not_awaited()


async def test_off_task_concurrent_reservations_share_the_original_hard_cap(accounting):
    s = accounting
    await s.budget._initialize(s.task)
    results = await asyncio.gather(
        *(s.budget.reserve_model_target(operation_id=turn, target=s.task, amount=".6") for turn in ("first", "second")),
        return_exceptions=True,
    )
    assert sum(isinstance(result, TaskBudgetError) for result in results) == 1
    assert (await s.ledger.snapshot(s.task)).total_usd == Decimal(".6")


@pytest.mark.parametrize("failure", ["quote", "owner", "observation", "hierarchy_cleanup"])
async def test_off_proven_no_send_releases_only_current_task_reservation(accounting, monkeypatch, failure):
    s = accounting
    if failure == "observation":
        from src.budget import project_budget

        monkeypatch.setattr(project_budget, "prepare_project_budget", AsyncMock(side_effect=RuntimeError("project unavailable")))
    else:
        module.confirm_quote_spendable.side_effect = [None, "expired"]
    if failure == "owner":
        from src.tasks.records import task_partition
        from src.tasks.store import _serialize

        module.confirm_quote_spendable.side_effect = None
        observe = s.enforcement._observe_without_enforcement

        async def cancel_after_observation(*args):
            result = await observe(*args)
            s.model.repository._client.update_item(
                TableName=s.model.repository.table_name,
                Key=_serialize({"event_id": task_partition(s.model.identity.task_id), "arrived_at": "META"}),
                UpdateExpression="SET #state = :cancel ADD #version :one",
                ExpressionAttributeNames={"#state": "state", "#version": "version"},
                ExpressionAttributeValues=_serialize({":cancel": "cancel_requested", ":one": 1}),
            )
            return result

        monkeypatch.setattr(s.enforcement, "_observe_without_enforcement", cancel_after_observation)
    if failure == "hierarchy_cleanup":
        monkeypatch.setattr(s.enforcement, "reconcile_reservation", AsyncMock(side_effect=RuntimeError("cleanup unavailable")))
        with pytest.raises(RuntimeError, match="cleanup unavailable"):
            await execute(s.model)
    else:
        result = await execute(s.model)
        assert result["operation_status"] == "rejected" and result["handoff"] == "not_started"
    assert (await s.ledger.snapshot(s.task)).total_usd == 0
    assert not await s.redis.hexists(s.task.key(), "pending:" + s.model.turn_id)
    await assert_history_retained(s)
    s.model.provider.assert_not_awaited()


@pytest.mark.parametrize("failure", ["provider_unknown", "price_unknown", "usage_unavailable"])
@pytest.mark.parametrize("verified_ceiling", [True, False])
async def test_off_ambiguous_or_unsettled_provider_receipt_keeps_all_holds_and_never_replays(accounting, failure, verified_ceiling):
    from src.orchestration.provider_quotes import Capability, QuoteReason, QuoteRefusal

    s = accounting
    module.quote_request.return_value.maximum_cost_usd = Decimal(".25")
    if not verified_ceiling:
        # The accounting check cannot confirm the quote; off-mode observation
        # must keep an unknown even if the Task's own later check succeeds.
        s.enforcement._confirm_policy_quote.return_value = QuoteRefusal(reason=QuoteReason.ADAPTER_TIMEOUT, capability=Capability.TEXT)
    if failure == "provider_unknown":
        s.model.provider.side_effect = TimeoutError("unknown")
    elif failure == "price_unknown":
        s.model.provider.return_value["price"].confidence = "unknown"
    else:
        s.model.service.usage_writer.side_effect = RuntimeError("usage unavailable")
    first = await execute(s.model)
    assert first["operation_status"] == ("unknown" if failure == "provider_unknown" else "confirmed")
    assert first["reservation_status"] in {"unknown", "reserved"}
    assert (await s.ledger.snapshot(s.task)).total_usd == Decimal(".01")
    assert await s.redis.hexists(s.task.key(), "pending:" + s.model.turn_id)
    marker = "bounded:" if verified_ceiling else "unbounded:"
    assert await s.redis.hexists(s.project.key(), marker + s.model.turn_id)
    assert bool(await s.redis.hexists(s.project.key(), "unbounded:" + s.model.turn_id)) is not verified_ceiling
    amount = Decimal((await s.redis.hget(s.project.key(), s.model.turn_id)).split(":")[0])
    assert amount == (Decimal(".25") if verified_ceiling else Decimal(0))
    assert await s.redis.hexists(s.project.key(), "retained:" + s.model.turn_id)
    assert await s.db.get(BudgetSettlementReceipt, ("tenant-a", s.model.turn_id)) is None
    assert await execute(s.model) == first
    s.model.provider.assert_awaited_once()
    await assert_history_retained(s)


async def test_control_read_failure_does_not_reserve_or_dispatch(accounting, monkeypatch):
    from src.budget import enforcement_service

    s = accounting
    monkeypatch.setattr(enforcement_service, "read_enforcement", AsyncMock(side_effect=RuntimeError("settings unavailable")))
    result = await execute(s.model)
    assert result["operation_status"] == "rejected" and result["error_code"] == "budget_exceeded"
    assert not await s.redis.exists(s.task.key())
    assert await s.redis.hgetall(s.project.key()) == s.historical
    s.model.provider.assert_not_awaited()


@pytest.mark.parametrize("accounting", [{"history": False}], indirect=True)
async def test_on_keeps_one_atomic_task_and_project_reservation(accounting, monkeypatch):
    s = accounting
    s.control.enabled = True
    await s.db.commit()
    reserve = AsyncMock(wraps=s.ledger.reserve)
    reconcile = AsyncMock(wraps=s.ledger.reconcile)
    monkeypatch.setattr(s.ledger, "reserve", reserve)
    monkeypatch.setattr(s.ledger, "reconcile", reconcile)
    independent_reserve = AsyncMock(wraps=s.budget.reserve_model_target)
    independent_settle = AsyncMock(wraps=s.budget.settle_model)
    monkeypatch.setattr(s.budget, "reserve_model_target", independent_reserve)
    monkeypatch.setattr(s.budget, "settle_model", independent_settle)
    result = await execute(s.model)
    assert result["operation_status"] == "confirmed" and result["reservation_status"] == "settled"
    admission = [call for call in reserve.await_args_list if call.args[0] == s.model.turn_id]
    assert len(admission) == 1
    assert {target.key() for target in admission[0].args[2]} >= {s.task.key(), s.project.key()}
    reconciliation = [call for call in reconcile.await_args_list if call.args[0] == s.model.turn_id]
    assert len(reconciliation) == 1
    assert {target.key() for target in reconciliation[0].args[2]} >= {s.task.key(), s.project.key()}
    independent_reserve.assert_not_awaited()
    independent_settle.assert_not_awaited()
    assert (await s.ledger.snapshot(s.task)).total_usd == Decimal(".001")
    assert (await s.ledger.snapshot(s.project)).total_usd == Decimal("1.501")
    s.model.provider.assert_awaited_once()


async def test_off_task_settlement_failure_keeps_confirmed_receipt_and_hard_hold(accounting, monkeypatch):
    s = accounting
    monkeypatch.setattr(s.budget, "settle_model", AsyncMock(side_effect=TaskBudgetError("settlement unavailable")))
    result = await execute(s.model)
    assert result["operation_status"] == "confirmed" and result["reservation_status"] == "reserved"
    assert (await s.ledger.snapshot(s.task)).total_usd == Decimal(".01")
    assert await execute(s.model) == result
    s.model.provider.assert_awaited_once()
    await assert_history_retained(s, additional_actual=Decimal(".001"))
