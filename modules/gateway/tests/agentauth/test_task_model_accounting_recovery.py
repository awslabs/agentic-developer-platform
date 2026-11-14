"""Positive stopped-response settlement survives partial effects without replay."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import fakeredis.aioredis
import pytest

from pricing_policy.policy import normalize_usage
from src.agentauth.task_board_read_recovery import _model_basis, reconcile_board_read
from src.agentauth.task_budget import TaskBudget
from src.agentauth.task_model_accounting_recovery import reconcile_model_accounting
from src.budget.reservations import ReservationStore, ReservationTarget
from src.tasks.records import task_ops_partition
from src.tasks.store import _serialize, _serialize_authority
from tests.agentauth.test_task_board_read_recovery import TASK, eligible, recovery  # noqa: F401

NOW = datetime(2026, 1, 1, 11, tzinfo=UTC)
KEY = "MODEL_ACCOUNTING_RECOVERY#turn"


@pytest.fixture
async def accounting(recovery):  # noqa: F811 - shared real-Dynamo fixture
    state = recovery
    state.model.update(
        reservation_status="reserved",
        usage_logged=False,
        pricing_decision={"confidence": "estimated", "ledger_cost_usd": "0.040696", "decision_hash": "original"},
    )
    state.model["usage"]["input_tokens_details"] = {"cached_tokens": 0, "cache_write_tokens": 0}
    state.model["pricing_decision"]["usage"] = normalize_usage(state.model["usage"], api_format="openai").to_dict()
    state.grant["input"] = {"work_scope": {"tenant_id": "fixture", "project_id": "project", "product_id": "product"}}
    state.client.put_item(TableName="requests", Item=_serialize(state.model))
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    reservations = ReservationStore(None, 86400, client=redis, clock=lambda: NOW.timestamp())
    authority = SimpleNamespace(claim_policy_budget_initialization=Mock(return_value=True))
    budget = TaskBudget(authority, reservations=reservations, clock=lambda: NOW)
    run = replace(budget._target(scope="task:" + TASK, cap="20"), entity_type="run")
    await budget.reserve_model_target(operation_id="turn", target=run, amount=Decimal("5.842584"))
    project = ReservationTarget(
        "fixture",
        "project",
        "project",
        "run",
        "1970-01-01",
        Decimal("0"),
        ttl_seconds=10**12,
        require_initialization=True,
        retain_until_settlement=True,
    )
    await reservations.initialize_project_meter(project, Decimal("12.3"))
    assert await reservations.observe("turn", [project])
    assert await reservations.observe("other-request", [project])
    original_project = await redis.hgetall(project.key())
    original_run = await redis.hgetall(run.key())

    async def preview(task, grant, operation, decision, targets):
        return {"original_turn": operation["turn_id"], "amount": decision["ledger_cost_usd"], "original_timestamp": "2026-01-01T09:59:58Z"}

    writer = SimpleNamespace(preview=AsyncMock(side_effect=preview), write=AsyncMock(), verify=AsyncMock())
    resolver = Mock(side_effect=lambda payload, **kwargs: {**payload, "confidence": "verified", "decision_hash": "corrected"})
    args = dict(
        repository=state.repo,
        task_id=TASK,
        turn_id="turn",
        validation_table="validation",
        budget=budget,
        writer=writer,
        reason="Persist exact confirmed usage and positive provider cost",
        resolve_decision=resolver,
    )
    state.budget = budget
    return SimpleNamespace(
        base=state,
        redis=redis,
        budget=budget,
        run=run,
        project=project,
        original_project=original_project,
        original_run=original_run,
        writer=writer,
        args=args,
        resolver=resolver,
    )


def operation(state):
    return state.base.repo._get(task_ops_partition(TASK), "MODEL#turn")


def audit(state):
    return state.base.repo._get(task_ops_partition(TASK), KEY)


async def apply(state, preview=None):
    preview = preview or await reconcile_model_accounting(**state.args)
    return await reconcile_model_accounting(**state.args, apply=True, expected_snapshot=preview["snapshot"])


@pytest.mark.asyncio
async def test_preview_read_only_then_preserves_usage_and_unknown_tool_while_debiting_once(accounting):
    state = accounting
    original_model = deepcopy(operation(state))
    before = {table: state.base.client.scan(TableName=table)["Items"] for table in ("requests", "authority", "validation")}
    preview = await reconcile_model_accounting(**state.args)
    assert preview["status"] == "review" and preview["actual_usd"] == "0.040696"
    assert {table: state.base.client.scan(TableName=table)["Items"] for table in before} == before
    assert await state.redis.hgetall(state.run.key()) == state.original_run
    assert await state.redis.hgetall(state.project.key()) == state.original_project
    state.writer.write.assert_not_awaited()
    done = await apply(state, preview)
    assert done["status"] == "complete" and done["task_resumed"] is False
    assert _model_basis(operation(state)) == _model_basis(original_model)
    assert operation(state)["usage"]["estimated_usd"] == 0.040696
    assert operation(state)["usage_logged"] is True and operation(state)["reservation_status"] == "settled"
    assert operation(state)["pricing_decision"]["confidence"] == "verified"
    assert audit(state)["plan"]["operation"] == original_model
    assert state.base.repo._get(state.base.tool["event_id"], state.base.tool["arrived_at"]) == state.base.tool
    assert state.base.repo.read_task(TASK)["version"] == 11
    assert state.base.repo.read_task(TASK)["state"] == "failed"
    project = await state.redis.hgetall(state.project.key())
    assert Decimal(project["__settled__"].split(":")[0]) == Decimal("12.340696")
    for key, value in state.original_project.items():
        if key != "__settled__" and not key.endswith("turn"):
            assert project[key] == value
    assert await state.redis.hget(state.run.key(), "turn") == "0.040696:" + state.original_run["turn"].split(":")[1]
    assert await apply(state, preview) == done
    assert await state.redis.hgetall(state.project.key()) == project
    # An accounting repair does not supply the unknown read's missing output.
    assert (await eligible(state.base))["allowed"] is False
    board = await reconcile_board_read(**state.base.args)
    await reconcile_board_read(**state.base.args, apply=True, expected_snapshot=board["snapshot"])
    assert (await eligible(state.base))["allowed"] is True


@pytest.mark.asyncio
async def test_board_closure_remains_valid_after_separate_positive_accounting(accounting):
    state = accounting
    board = await reconcile_board_read(**state.base.args)
    await reconcile_board_read(**state.base.args, apply=True, expected_snapshot=board["snapshot"])
    assert (await eligible(state.base))["allowed"] is False
    await apply(state)
    assert (await eligible(state.base))["allowed"] is True


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ["write", "verify"])
async def test_usage_failure_retains_model_and_reservations_with_resumable_audit(accounting, stage):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)
    getattr(state.writer, stage).side_effect = ValueError("durable usage unavailable")
    with pytest.raises(ValueError, match="durable usage"):
        await apply(state, preview)
    assert audit(state)["phase"] == "reconciling"
    assert operation(state) == state.base.model
    assert await state.redis.hgetall(state.project.key()) == state.original_project
    assert await state.redis.hgetall(state.run.key()) == state.original_run
    getattr(state.writer, stage).side_effect = None
    assert (await apply(state, preview))["status"] == "complete"


@pytest.mark.asyncio
async def test_partial_positive_meter_settlement_resumes_without_double_charge(accounting, monkeypatch):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)
    original_eval, count = state.redis.eval, 0

    async def flaky(*args):
        nonlocal count
        count += 1
        if count == 2:
            raise ValueError("second meter unavailable")
        return await original_eval(*args)

    monkeypatch.setattr(state.redis, "eval", flaky)
    with pytest.raises(ValueError, match="second meter"):
        await apply(state, preview)
    assert operation(state) == state.base.model and audit(state)["phase"] == "reconciling"
    assert (await apply(state, preview))["status"] == "complete"
    assert Decimal((await state.redis.hget(state.project.key(), "__settled__")).split(":")[0]) == Decimal("12.340696")


@pytest.mark.asyncio
async def test_final_native_transaction_failure_keeps_exact_positive_debit_retryable(accounting, monkeypatch):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)
    original, count = state.base.client.transact_write_items, 0

    def fail_final(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            raise ValueError("native commit unavailable")
        return original(**kwargs)

    monkeypatch.setattr(state.base.client, "transact_write_items", fail_final)
    with pytest.raises(ValueError, match="native commit"):
        await apply(state, preview)
    assert operation(state) == state.base.model
    assert (await apply(state, preview))["status"] == "complete"
    assert Decimal((await state.redis.hget(state.project.key(), "__settled__")).split(":")[0]) == Decimal("12.340696")


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["usage", "tool", "validation", "task", "foreign_audit"])
async def test_native_change_between_preview_and_apply_never_persists_usage(accounting, change):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)
    if change == "usage":
        row, table = deepcopy(state.base.model), "requests"
        row["usage"]["output_tokens"] = 3
    elif change == "tool":
        row, table = deepcopy(state.base.tool), "requests"
        row["content"] = "reconstructed"
    elif change == "validation":
        row, table = deepcopy(state.base.validation), "validation"
        row["validation_active_operation"] = "new"
    elif change == "task":
        row, table = deepcopy(state.base.task), "requests"
        row["version"] += 1
    else:
        row, table = {**state.base.tool, "arrived_at": "MODEL_ACCOUNTING_RECOVERY#other"}, "requests"
    state.base.client.put_item(TableName=table, Item=_serialize(row))
    with pytest.raises(ValueError):
        await apply(state, preview)
    state.writer.write.assert_not_awaited()
    assert audit(state) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["zero", "different", "estimated"])
async def test_unproven_zero_or_different_price_never_releases_reservation(accounting, change):
    state = accounting
    decision = {"confidence": "verified", "ledger_cost_usd": "0.040696"}
    decision.update({"ledger_cost_usd": "0" if change == "zero" else "0.05"} if change != "estimated" else {"confidence": "estimated"})
    state.resolver.side_effect = None
    state.resolver.return_value = decision
    with pytest.raises(ValueError, match="positive provider cost"):
        await reconcile_model_accounting(**state.args)
    state.writer.preview.assert_not_awaited()
    assert await state.redis.hgetall(state.run.key()) == state.original_run


@pytest.mark.asyncio
async def test_pricing_counters_must_match_original_provider_measurement(accounting):
    state = accounting
    state.base.model["usage"]["output_tokens"] += 1
    state.base.client.put_item(TableName="requests", Item=_serialize(state.base.model))
    with pytest.raises(ValueError, match="original measured provider counters"):
        await reconcile_model_accounting(**state.args)
    state.writer.preview.assert_not_awaited()
    assert audit(state) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["reservation", "run_deadline", "project_anchor", "settlement_amount"])
async def test_changed_original_meter_refuses_receipt_promotion(accounting, change):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)

    async def race(plan):
        if change == "reservation":
            await state.redis.hset(state.run.key(), "turn", "1:" + state.original_run["turn"].split(":")[1])
        elif change == "run_deadline":
            await state.redis.hset(state.run.key(), "turn", "0.040696:99999999999")
            await state.redis.hdel(state.run.key(), "pending:turn")
        elif change == "project_anchor":
            await state.redis.hset(state.project.key(), "__settled__", "invalid")
        else:
            await state.redis.set(state.project.key() + ":settled:turn", "0")

    state.writer.write.side_effect = race
    with pytest.raises(ValueError, match="meter changed"):
        await apply(state, preview)
    assert operation(state) == state.base.model


@pytest.mark.asyncio
async def test_existing_canonical_project_positive_settlement_is_idempotent(accounting):
    state = accounting
    preview = await reconcile_model_accounting(**state.args)

    async def tracker(plan):
        await state.budget.reservations.release_project_receipt("turn", Decimal("0.040696"), state.project)

    state.writer.write.side_effect = tracker
    await apply(state, preview)
    assert Decimal((await state.redis.hget(state.project.key(), "__settled__")).split(":")[0]) == Decimal("12.340696")


@pytest.mark.asyncio
async def test_tracker_after_operator_does_not_double_debit_project(accounting):
    state = accounting
    await apply(state)
    before = await state.redis.hgetall(state.project.key())
    await state.budget.reservations.release_project_receipt("turn", Decimal("0.040696"), state.project)
    assert await state.redis.hgetall(state.project.key()) == before


@pytest.mark.asyncio
@pytest.mark.parametrize("tracker_mode", ["absent", "actual", "unchanged"])
async def test_original_hierarchy_is_released_only_after_durable_sql_evidence(accounting, tracker_mode):
    state = accounting
    target = ReservationTarget("fixture", "user", "owner", "daily", "2026-01-01", Decimal("20"))
    await state.budget.reservations.reserve("turn", Decimal("5.842584"), [target])
    await state.budget.reservations.reserve("unrelated", Decimal("1"), [target])
    before = await state.redis.hgetall(target.key())
    verified = False

    async def verify(plan):
        nonlocal verified
        if verified:
            return
        verified = True
        if tracker_mode == "absent":
            await state.redis.hdel(target.key(), "turn", "pending:turn")
        elif tracker_mode == "actual":
            await state.redis.hset(target.key(), "turn", "0.040696:9999999999")
            await state.redis.hdel(target.key(), "pending:turn")

    state.writer.verify.side_effect = verify
    await apply(state)
    assert verified
    assert await state.redis.get(target.key() + ":settled:turn") == "0.040696"
    assert await state.redis.hgetall(target.key()) == {key: value for key, value in before.items() if not key.endswith("turn")}


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["usage_logged", "validation_active_operation"])
async def test_new_optional_native_field_between_read_and_final_cas_is_not_overwritten(accounting, monkeypatch, field):
    state = accounting
    if field == "usage_logged":
        state.base.model.pop("usage_logged")
        state.base.client.put_item(TableName="requests", Item=_serialize(state.base.model))
    preview = await reconcile_model_accounting(**state.args)
    original, count = state.base.client.transact_write_items, 0

    def race(**kwargs):
        nonlocal count
        count += 1
        if count == 2:
            row = {**(state.base.model if field == "usage_logged" else state.base.validation), field: True if field == "usage_logged" else "new"}
            state.base.client.put_item(TableName="requests" if field == "usage_logged" else "validation", Item=_serialize(row))
        return original(**kwargs)

    monkeypatch.setattr(state.base.client, "transact_write_items", race)
    with pytest.raises(Exception):
        await apply(state, preview)
    assert audit(state)["phase"] == "reconciling"
    assert operation(state)["reservation_status"] == "reserved"


@pytest.mark.asyncio
async def test_audit_row_bound_is_checked_in_preview_before_any_side_effect(accounting):
    state = accounting
    state.writer.preview.side_effect = None
    state.writer.preview.return_value = {"oversized": "x" * 350000}
    with pytest.raises(ValueError, match="bounded native row"):
        await reconcile_model_accounting(**state.args)
    state.writer.write.assert_not_awaited()
    assert audit(state) is None
