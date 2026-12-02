"""Real Dynamo transactions; recovered reads never become usable tool output."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import boto3
import pytest
from moto import mock_aws

from src.agentauth.task_board_read_recovery import CONTRACT, SOURCE_HASHES, audit_key, reconcile_board_read
from src.agentauth.task_budget import TaskBudget
from src.agentauth.task_recovery_eligibility import inspect_recovery
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import payload_digest, task_ops_partition, task_partition
from src.tasks.store import TaskStore, _serialize, _serialize_authority

TASK = "tsk_10000000-0000-4000-8000-000000000001"


@pytest.fixture
def recovery():
    with mock_aws():
        client = boto3.client("dynamodb", region_name="us-east-1")
        for table, keys in (("requests", ("event_id", "arrived_at")), ("validation", ("event_id", "arrived_at")), ("authority", ("pk", "sk"))):
            client.create_table(
                TableName=table,
                BillingMode="PAY_PER_REQUEST",
                KeySchema=[{"AttributeName": keys[0], "KeyType": "HASH"}, {"AttributeName": keys[1], "KeyType": "RANGE"}],
                AttributeDefinitions=[{"AttributeName": key, "AttributeType": "S"} for key in keys],
            )
        repo = TaskStore(table_name="requests", authority_table_name="authority", dynamodb_client=client)
        scope = {"tenant": "fixture", "canonical_principal": "human:owner"}
        identity = {
            "task_id": TASK,
            "invocation_id": "10000000-0000-4000-8000-000000000002",
            "generation": 1,
            "runtime_attempt_id": "10000000-0000-4000-8000-000000000003",
            "scope": scope,
        }
        task = {
            **identity,
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "state": "failed",
            "version": 10,
            "child_exit": {"confirmed": True, "stopped_at": "2026-01-01T10:00:00Z"},
            "queue_ack_status": "confirmed",
            "recovery_required": False,
            "terminal_event_id": TASK + ":7",
            "finalize_digest": "a" * 64,
            "task_board": {"revision": 1, "items": [{"status": "pending", "activity": "", "evidence_refs": []}]},
            "budget_reservation": {"reservation_id": "admission", "targets": []},
            "tool_grants": ["task_board.read"],
        }
        grant = {
            **identity,
            "pk": "TENANT#fixture",
            "sk": "TASK_RUN#" + identity["invocation_id"] + "#GEN#0000000001",
            "execution_capacity_released": True,
            "limits": {"max_usd": "20"},
            "tool_grants": ["task_board.read"],
            "harness": {"tools": [{"permission": "task_board.read", "definition": {"name": codex_tool_name("task_board.read")}}]},
            "workload_uid": "worker-uid",
            "workload_name": "worker-pod",
            "workload_namespace": "workers",
        }
        call = {
            "type": "function_call",
            "call_id": "call_123",
            "namespace": "mcp__adp",
            "name": codex_tool_name("task_board.read"),
            "arguments": '{"offset":0,"limit":32}',
        }
        model = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "MODEL#turn",
            "turn_id": "turn",
            "operation_status": "confirmed",
            "handoff": "confirmed",
            "provider_request_id": "provider-one",
            "usage": {"input_tokens": 10, "output_tokens": 2, "estimated_usd": 2},
            "responses_response": {"output": [call]},
            "pricing_decision": {"confidence": "verified", "ledger_cost_usd": "0.04"},
            "usage_logged": True,
            "reservation_status": "settled",
        }
        import hashlib

        tool = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "TOOL#" + hashlib.sha256(b"call_123").hexdigest(),
            "turn_id": "turn",
            "call_id": "call_123",
            "tool": "task_board.read",
            "arguments_json": '{"limit":32,"offset":0}',
            "operation_status": "unknown",
            "content": None,
            "automatic_replay_permitted": False,
            "is_error": False,
        }
        tool["request_digest"] = payload_digest(
            {key: tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )
        validation = {
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "scope": scope,
            "generation": 1,
            "runtime_attempt_id": identity["runtime_attempt_id"],
            "validation_closed_attempt": identity["runtime_attempt_id"],
        }
        for row in (task, model, tool):
            client.put_item(TableName="requests", Item=_serialize(row))
        client.put_item(TableName="authority", Item=_serialize_authority(grant))
        client.put_item(TableName="validation", Item=_serialize(validation))

        async def read(basis):
            return {
                "contract": CONTRACT,
                "sources": SOURCE_HASHES,
                "basis_sha256": payload_digest(basis),
                "mutable_effect": "none",
                "output": "unavailable",
                "replay_permitted": False,
                "image_provenance": {"worker": "sha256:" + "b" * 64},
                "request_evidence": {"event": "retained-event"},
            }

        evidence = SimpleNamespace(read=AsyncMock(side_effect=read))
        budget = TaskBudget(SimpleNamespace())
        budget.verify_settlement = AsyncMock()
        args = dict(repository=repo, task_id=TASK, validation_table="validation", evidence=evidence, reason="Review proven read-only failure")
        yield SimpleNamespace(
            repo=repo,
            client=client,
            task=task,
            grant=grant,
            model=model,
            tool=tool,
            validation=validation,
            evidence=evidence,
            args=args,
            budget=budget,
        )


async def eligible(state):
    return await inspect_recovery(
        state.repo, task_id=TASK, tenant="fixture", principal="human:owner", validation_table="validation", budget=state.budget
    )


@pytest.mark.asyncio
async def test_expired_source_preparation_is_sealed_in_read_closure_and_never_rewritten(recovery):
    state = recovery
    frozen = {"alias": "fixture", "binding": {"source_revision": "a" * 40}}
    state.grant["repository_binding"] = frozen
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    identity = {key: state.task[key] for key in ("task_id", "invocation_id", "generation", "runtime_attempt_id")} | state.task["scope"]
    binding = {"identity": identity, "repository_binding": frozen}
    row = {
        "event_id": task_ops_partition(TASK),
        "arrived_at": "SOURCE_PREPARATION#" + payload_digest(binding),
        "record_type": "TASK_SOURCE_PREPARATION",
        "schema_version": "1.0",
        "binding": binding,
        "request_digest": payload_digest(binding),
        "owner_token": "10000000-0000-4000-8000-000000000004",
        "operation_status": "pending",
        "deadline_at": "2026-01-01T00:00:00.000000Z",
        "lease_expires_at": "2026-01-01T00:00:00.000000Z",
        "worker_authorized_until": "2026-01-01T00:00:00.000000Z",
    }
    state.client.put_item(TableName="requests", Item=_serialize(row))
    preview = await reconcile_board_read(**state.args)
    assert preview["plan"]["basis"]["source_preparations"] == [row]
    await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert state.repo._get(row["event_id"], row["arrived_at"]) == row
    assert (await eligible(state))["allowed"] is True
    changed = {**row, "owner_token": "10000000-0000-4000-8000-000000000005"}
    state.client.put_item(TableName="requests", Item=_serialize(changed))
    assert (await eligible(state))["allowed"] is False


@pytest.mark.asyncio
@pytest.mark.parametrize("key", ["SOURCE_PREPARATION#unbound", "COMPLETION_PREPARATION#unbound"])
async def test_unknown_preparation_cannot_be_hidden_by_board_read_exception(recovery, key):
    state = recovery
    state.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": key}))
    with pytest.raises((KeyError, ValueError)):
        await reconcile_board_read(**state.args)
    state.evidence.read.assert_not_awaited()


@pytest.mark.asyncio
async def test_audited_read_closure_keeps_unknown_receipt_and_preserves_model_and_task(recovery):
    state = recovery
    before = {table: state.client.scan(TableName=table)["Items"] for table in ("requests", "authority", "validation")}
    assert (await eligible(state))["blocker"]["code"] == "task_operation_outcome_unconfirmed"
    preview = await reconcile_board_read(**state.args)
    assert preview["status"] == "review"
    assert {table: state.client.scan(TableName=table)["Items"] for table in before} == before
    result = await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and result["task_resumed"] is False and result["tool_output_available"] is False
    assert state.repo._get(state.tool["event_id"], state.tool["arrived_at"]) == state.tool
    assert state.repo._get(state.model["event_id"], state.model["arrived_at"]) == state.model
    assert state.repo.read_task(TASK) == state.task
    assert (await eligible(state))["allowed"] is True
    state.budget.verify_settlement.assert_awaited()
    assert await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"]) == result


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "tool",
        "arguments",
        "model_call",
        "model_status",
        "model_scope",
        "board",
        "published",
        "running",
        "queue",
        "capacity",
        "validation",
        "pagination",
    ],
)
async def test_incomplete_or_different_native_facts_never_create_audit(recovery, change, monkeypatch):
    state = recovery
    if change == "tool":
        state.tool["tool"] = "task_board.update"
    if change == "arguments":
        state.tool["arguments_json"] = '{"limit":32,"offset":1}'
    if change == "model_call":
        state.model["responses_response"]["output"][0]["call_id"] = "other"
    if change == "model_status":
        state.model["operation_status"] = "unknown"
    if change == "model_scope":
        state.model["scope"] = {"tenant": "another", "canonical_principal": "human:owner"}
    if change == "board":
        state.task["task_board"]["revision"] = 2
    if change == "published":
        state.client.put_item(TableName="requests", Item=_serialize({**state.tool, "arrived_at": "PUBLICATION#one"}))
    if change == "running":
        state.task["state"] = "running"
    if change == "queue":
        state.task["queue_ack_status"] = "unknown"
    if change == "capacity":
        state.grant["execution_capacity_released"] = False
    if change == "validation":
        state.validation["validation_active_operation"] = "active"
    for row in (state.task, state.tool, state.model):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    state.client.put_item(TableName="validation", Item=_serialize(state.validation))
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    if change == "pagination":
        query = state.client.query

        def partial(**kwargs):
            return {**query(**kwargs), "LastEvaluatedKey": {"event_id": {"S": "more"}}}

        monkeypatch.setattr(state.client, "query", partial)
    with pytest.raises(Exception):
        await reconcile_board_read(**state.args)
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"])) is None


@pytest.mark.asyncio
async def test_wrong_source_and_stale_preview_refuse_before_any_write(recovery):
    state = recovery
    preview = await reconcile_board_read(**state.args)
    with pytest.raises(ValueError, match="snapshot changed"):
        await reconcile_board_read(**state.args, apply=True, expected_snapshot="f" * 64)
    original = state.evidence.read.side_effect

    async def altered(basis):
        proof = await original(basis)
        proof["sources"] = {**SOURCE_HASHES, "worker/task_run_client.py": "0" * 64}
        return proof

    state.evidence.read.side_effect = altered
    with pytest.raises(ValueError, match="canonical implementation"):
        await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"])) is None


@pytest.mark.asyncio
async def test_unknown_price_still_blocks_after_read_closure(recovery):
    state = recovery
    preview = await reconcile_board_read(**state.args)
    await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    state.model["pricing_decision"]["confidence"] = "estimated"
    state.model.pop("usage_logged")
    state.client.put_item(TableName="requests", Item=_serialize(state.model))
    assert (await eligible(state))["blocker"]["code"] == "task_model_cost_unconfirmed"
    # Restore actual accounting without changing provider output/token usage.
    state.model["pricing_decision"]["confidence"] = "verified"
    state.model["usage_logged"] = True
    state.client.put_item(TableName="requests", Item=_serialize(state.model))
    assert (await eligible(state))["allowed"] is True


@pytest.mark.asyncio
async def test_changed_inventory_and_concurrent_tool_change_are_fenced(recovery, monkeypatch):
    state = recovery
    preview = await reconcile_board_read(**state.args)
    transact = state.client.transact_write_items

    def race(**kwargs):
        changed = {**state.tool, "content": "unexpected output"}
        state.client.put_item(TableName="requests", Item=_serialize(changed))
        return transact(**kwargs)

    monkeypatch.setattr(state.client, "transact_write_items", race)
    with pytest.raises(state.client.exceptions.TransactionCanceledException):
        await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"])) is None


@pytest.mark.asyncio
async def test_tampered_audit_cannot_authorize_successor(recovery):
    state = recovery
    preview = await reconcile_board_read(**state.args)
    await reconcile_board_read(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    row = state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"]))
    row["plan"]["proof"]["output"] = "reconstructed"
    state.client.put_item(TableName="requests", Item=_serialize(row))
    assert (await eligible(state))["allowed"] is False
