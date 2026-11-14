"""Real Dynamo CAS and Redis Lua settlement, including interrupted reconciliation."""

# ruff: noqa: F401, F811
import asyncio
import copy
from dataclasses import replace
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import fakeredis.aioredis
import pytest

from src.agentauth import task_model_pre_send_recovery as recovery_module
from src.agentauth.bootstrap import BootstrapStore
from src.agentauth.task_budget import TaskBudget
from src.agentauth.task_model_pre_send_evidence import DEFECT
from src.agentauth.task_model_pre_send_recovery import reconcile_pre_send
from src.budget.project_budget import project_target
from src.budget.reservations import ReservationStore
from src.tasks.records import task_ops_partition, task_partition
from src.tasks.store import _serialize
from tests.agentauth.test_task_model import execute, model
from tests.agentauth.test_task_model_input import extended_fixture, manifest
from tests.agentauth.test_task_runtime import runtime
from tests.tasks.test_store import AUTHORITY_TABLE, NOW, client, store


@pytest.mark.asyncio
async def test_inventory_completes_past_sparse_and_receipt_pages_before_reading_original_fields(recovery, monkeypatch):
    state = recovery
    originals = await state.redis.keys("*")
    tenant = state.task["scope"]["tenant"]
    prefix = "budget:resv:{" + tenant + "}:"
    pages = [(index, [] if index % 2 else [prefix + f"project:unrelated:run:1970-01-01:settled:{index}"]) for index in range(1, 151)]
    scan = AsyncMock(side_effect=[*pages, (0, originals)])
    monkeypatch.setattr(state.redis, "scan", scan)
    preview = await reconcile_pre_send(**state.args)
    assert preview["status"] == "review"
    assert {row["target"]["entity_type"] for row in preview["plan"]["targets"]} == {"run", "project"}
    assert scan.await_count == 151
    assert all(call.kwargs == {"match": prefix + "*", "count": 1000} for call in scan.await_args_list)
    assert await state.redis.hgetall(state.project.key()) == state.original_project


@pytest.mark.asyncio
async def test_inventory_page_limit_never_returns_partial_keys(monkeypatch):
    monkeypatch.setattr(recovery_module, "_INVENTORY_MAX_PAGES", 2)
    client = SimpleNamespace(scan=AsyncMock(return_value=(1, ["budget:resv:{fixture}:partial"])))
    with pytest.raises(ValueError, match="pagination incomplete"):
        await recovery_module._reservation_keys(client, "fixture", "run-key")
    assert client.scan.await_count == 2


@pytest.mark.asyncio
async def test_inventory_matching_key_cap_still_applies_on_final_page():
    client = SimpleNamespace(scan=AsyncMock(return_value=(0, [f"key-{index}" for index in range(5000)])))
    with pytest.raises(ValueError, match="inventory exceeds bound"):
        await recovery_module._reservation_keys(client, "fixture", "run-key")


@pytest.mark.asyncio
async def test_inventory_deadline_never_returns_partial_keys(monkeypatch):
    monkeypatch.setattr(recovery_module, "_INVENTORY_SECONDS", 0.001)

    async def slow_scan(*args, **kwargs):
        await asyncio.sleep(1)
        return 0, []

    with pytest.raises(ValueError, match="deadline incomplete"):
        await recovery_module._reservation_keys(SimpleNamespace(scan=slow_scan), "fixture", "run-key")


@pytest.mark.asyncio
async def test_inventory_rejects_unbounded_tenant_pattern_before_scan():
    client = SimpleNamespace(scan=AsyncMock())
    with pytest.raises(ValueError, match="tenant namespace"):
        await recovery_module._reservation_keys(client, "fixture*", "run-key")
    client.scan.assert_not_awaited()


@pytest.fixture
async def recovery(model, monkeypatch):
    extended_fixture(model, monkeypatch)
    model.provider.side_effect = TimeoutError()
    await execute(model, responses_request=True, input_transport=manifest(model.request))
    repo = model.repository
    task = repo.read_task(model.identity.task_id)
    task.update(
        state="failed",
        recovery_required=False,
        queue_ack_status="confirmed",
        child_exit={"confirmed": True},
        terminal_event_id="terminal-fixture",
        finalize_digest="f" * 64,
    )
    task["budget_reservation"] = {"reservation_id": "fixture-admission", "targets": []}
    repo._client.put_item(TableName=repo.table_name, Item=_serialize(task))
    grant = repo._get_authority("TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}")
    grant["execution_capacity_released"] = True
    grant["input"]["work_scope"] = {"tenant_id": model.identity.tenant, "project_id": "fixture-project", "product_id": "fixture-product"}
    repo._client.put_item(TableName=repo.authority_table_name, Item=_serialize(grant))
    repo._client.create_table(
        TableName="validation",
        BillingMode="PAY_PER_REQUEST",
        KeySchema=[{"AttributeName": "event_id", "KeyType": "HASH"}, {"AttributeName": "arrived_at", "KeyType": "RANGE"}],
        AttributeDefinitions=[{"AttributeName": name, "AttributeType": "S"} for name in ("event_id", "arrived_at")],
    )
    native = {
        "event_id": task_partition(task["task_id"]),
        "arrived_at": "META",
        "runtime_attempt_id": task["runtime_attempt_id"],
        "scope": task["scope"],
        "generation": task["generation"],
        "validation_closed_attempt": task["runtime_attempt_id"],
    }
    repo._client.put_item(TableName="validation", Item=_serialize(native))
    redis = fakeredis.aioredis.FakeRedis(decode_responses=True)
    reservations = ReservationStore(None, 86400, client=redis, clock=lambda: NOW.timestamp())
    budget = TaskBudget(BootstrapStore(table_name=AUTHORITY_TABLE, dynamodb_client=repo._client), reservations=reservations, clock=lambda: NOW)
    run = replace(budget._target(scope="task:" + task["task_id"], cap=grant["limits"]["max_usd"]), entity_type="run")
    await budget.reserve_model_target(operation_id=model.turn_id, target=run, amount=Decimal("0.3"))
    project = project_target(model.identity.tenant, "fixture-project")
    await reservations.initialize_project_meter(project, Decimal("12.3"))
    assert await reservations.observe(model.turn_id, [project])
    assert await reservations.observe("unrelated-unknown", [project])
    original_project = await redis.hgetall(project.key())
    evidence = SimpleNamespace(read=AsyncMock(return_value={"defect": DEFECT, "fixture": "independent-reader-tested-separately"}))
    args = dict(
        repository=repo,
        budget=budget,
        evidence=evidence,
        task_id=task["task_id"],
        turn_id=model.turn_id,
        validation_table="validation",
        reason="Reviewed historical schema dispatch defect",
    )
    return SimpleNamespace(
        model=model,
        repo=repo,
        task=task,
        grant=grant,
        redis=redis,
        budget=budget,
        run=run,
        project=project,
        original_project=original_project,
        args=args,
    )


async def apply(state):
    preview = await reconcile_pre_send(**state.args)
    return await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])


@pytest.mark.asyncio
async def test_preview_is_read_only_and_apply_settles_exact_original_targets_before_receipt(recovery):
    state = recovery
    op = state.model.service._read(state.task["task_id"], state.model.turn_id)
    tables = {
        name: state.repo._client.scan(TableName=name)["Items"] for name in (state.repo.table_name, state.repo.authority_table_name, "validation")
    }
    before_run = await state.redis.hgetall(state.run.key())
    preview = await reconcile_pre_send(**state.args)
    assert preview["status"] == "review" and preview["task_resumed"] is False
    assert {r["target"]["entity_type"] for r in preview["plan"]["targets"]} == {"run", "project"}
    assert preview["plan"]["operation"] == op
    assert await state.redis.hgetall(state.run.key()) == before_run
    assert await state.redis.hgetall(state.project.key()) == state.original_project
    assert {name: state.repo._client.scan(TableName=name)["Items"] for name in tables} == tables
    done = await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert done["status"] == "complete" and done["task_resumed"] is False
    actual = state.model.service._read(state.task["task_id"], state.model.turn_id)
    assert actual["operation_status"] == "rejected" and actual["handoff"] == "not_started" and actual["reservation_status"] == "settled"
    assert actual["usage"] is None and actual["automatic_replay_permitted"] is False
    assert state.repo.read_task(state.task["task_id"])["state"] == "failed"
    audit = state.repo._get(task_ops_partition(state.task["task_id"]), "MODEL_RECOVERY#" + state.model.turn_id)
    assert audit["plan"]["operation"] == op and audit["phase"] == "complete"
    await state.budget.verify_settlement(state.model.turn_id, 0, [state.run, state.project])
    remaining = await state.redis.hgetall(state.project.key())
    assert remaining == {k: v for k, v in state.original_project.items() if not k.endswith(state.model.turn_id)}
    assert remaining["__settled__"] == state.original_project["__settled__"]
    assert await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"]) == done


@pytest.mark.asyncio
async def test_partial_redis_failure_keeps_unknown_and_resumes_only_the_same_audit(recovery, monkeypatch):
    state = recovery
    preview = await reconcile_pre_send(**state.args)
    original_eval = state.redis.eval
    failed = False

    async def interrupted(script, count, key, *args):
        nonlocal failed
        if key == state.project.key() and not failed:
            failed = True
            raise ConnectionError("simulated interruption")
        return await original_eval(script, count, key, *args)

    monkeypatch.setattr(state.redis, "eval", interrupted)
    with pytest.raises(ConnectionError):
        await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    op = state.model.service._read(state.task["task_id"], state.model.turn_id)
    assert op["operation_status"] == op["reservation_status"] == op["handoff"] == "unknown"
    assert await state.redis.hgetall(state.project.key()) == state.original_project
    assert state.repo._get(task_ops_partition(state.task["task_id"]), "MODEL_RECOVERY#" + state.model.turn_id)["phase"] == "reconciling"
    assert (await reconcile_pre_send(**state.args))["snapshot"] == preview["snapshot"]
    assert (await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"]))["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["provider_receipt", "confirmed", "usage", "wrong_manifest", "wrong_profile", "running", "scope", "active_validation"]
)
async def test_unproved_or_post_send_outcomes_cannot_clear_holds(recovery, fault):
    state = recovery
    op = state.model.service._read(state.task["task_id"], state.model.turn_id)
    task, grant = copy.deepcopy(state.task), copy.deepcopy(state.grant)
    if fault == "provider_receipt":
        op["provider_request_id"] = "actual-provider"
    if fault == "confirmed":
        op["operation_status"] = "confirmed"
    if fault == "usage":
        op["usage"] = {"input_tokens": 1}
    if fault == "wrong_manifest":
        op["model_input_transport"]["content_sha256"] = "0" * 64
    if fault == "wrong_profile":
        grant["model_binding"]["request_shape_version"] = "0" * 64
    if fault == "running":
        task["state"] = "running"
    if fault == "scope":
        op["scope"]["tenant"] = "foreign"
    if fault == "active_validation":
        row = {"event_id": task_partition(task["task_id"]), "arrived_at": "VALIDATION#job", "phase": "running"}
        state.repo._client.put_item(TableName="validation", Item=_serialize(row))
    state.repo._client.put_item(TableName=state.repo.table_name, Item=_serialize(op))
    state.repo._client.put_item(TableName=state.repo.table_name, Item=_serialize(task))
    state.repo._client.put_item(TableName=state.repo.authority_table_name, Item=_serialize(grant))
    with pytest.raises(ValueError):
        await reconcile_pre_send(**state.args)
    assert await state.redis.hgetall(state.project.key()) == state.original_project


@pytest.mark.asyncio
async def test_missing_original_project_is_not_reconstructed_from_current_config(recovery):
    state = recovery
    await state.redis.hdel(state.project.key(), *[p + state.model.turn_id for p in ("", "unbounded:", "retained:")])
    with pytest.raises(ValueError, match="Original Project request reservation is missing"):
        await reconcile_pre_send(**state.args)
    assert state.repo._get(task_ops_partition(state.task["task_id"]), "MODEL_RECOVERY#" + state.model.turn_id) is None


@pytest.mark.asyncio
async def test_changed_snapshot_refuses_before_any_write(recovery):
    state = recovery
    preview = await reconcile_pre_send(**state.args)
    prior = await state.redis.hget(state.run.key(), state.model.turn_id)
    await state.redis.hset(state.run.key(), state.model.turn_id, "0.4:" + prior.split(":", 1)[1])
    with pytest.raises(ValueError, match="snapshot changed"):
        await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert state.repo._get(task_ops_partition(state.task["task_id"]), "MODEL_RECOVERY#" + state.model.turn_id) is None
    assert await state.redis.hgetall(state.project.key()) == state.original_project


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [None, "nan:1000000000000000", "-1:1000000000000000", "12:bad", "12:NaN"])
async def test_missing_or_malformed_project_aggregate_cannot_release_hold(recovery, value):
    state = recovery
    if value is None:
        await state.redis.hdel(state.project.key(), "__settled__")
    else:
        await state.redis.hset(state.project.key(), "__settled__", value)
    with pytest.raises((ValueError, ArithmeticError)):
        await reconcile_pre_send(**state.args)
    assert state.model.service._read(state.task["task_id"], state.model.turn_id)["operation_status"] == "unknown"


@pytest.mark.asyncio
async def test_atomic_project_check_rejects_nan_introduced_after_preview(recovery, monkeypatch):
    state = recovery
    preview = await reconcile_pre_send(**state.args)
    original = state.redis.eval

    async def corrupt(script, count, key, *args):
        if key == state.project.key():
            await state.redis.hset(key, "__settled__", "nan:1000000000000000")
        return await original(script, count, key, *args)

    monkeypatch.setattr(state.redis, "eval", corrupt)
    with pytest.raises(ValueError, match="reservation changed"):
        await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert await state.redis.get(state.project.key() + ":settled:" + state.model.turn_id) is None
    assert await state.redis.hexists(state.project.key(), "retained:" + state.model.turn_id)
    assert state.model.service._read(state.task["task_id"], state.model.turn_id)["operation_status"] == "unknown"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["closure", "harness", "logged_usage"])
async def test_native_evidence_change_before_redis_is_fenced(recovery, monkeypatch, fault):
    state = recovery
    preview = await reconcile_pre_send(**state.args)
    original = state.repo._client.transact_write_items

    def change_then_begin(**kwargs):
        if fault == "closure":
            state.repo._client.update_item(
                TableName="validation",
                Key=_serialize({"event_id": task_partition(state.task["task_id"]), "arrived_at": "META"}),
                UpdateExpression="SET validation_closed_attempt = :other",
                ExpressionAttributeValues=_serialize({":other": "other"}),
            )
        if fault == "harness":
            grant = copy.deepcopy(state.grant)
            grant["harness"]["tools"] = []
            state.repo._client.put_item(TableName=state.repo.authority_table_name, Item=_serialize(grant))
        if fault == "logged_usage":
            op = state.model.service._read(state.task["task_id"], state.model.turn_id)
            op["usage_logged"] = True
            state.repo._client.put_item(TableName=state.repo.table_name, Item=_serialize(op))
        return original(**kwargs)

    monkeypatch.setattr(state.repo._client, "transact_write_items", change_then_begin)
    from botocore.exceptions import ClientError

    with pytest.raises(ClientError):
        await reconcile_pre_send(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert await state.redis.hgetall(state.project.key()) == state.original_project
    assert await state.redis.get(state.run.key() + ":settled:" + state.model.turn_id) is None
