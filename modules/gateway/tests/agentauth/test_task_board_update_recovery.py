"""Unknown output remains unknown; only a fenced historical no-effect audit changes."""

import copy
import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import boto3
import pytest
import rfc8785
from moto import mock_aws

from src.agentauth.task_board_update_recovery import (
    CONTRACT,
    SCHEMA_CONTRACT,
    SCHEMA_SOURCE_HASHES,
    _read,
    audit_key,
    contract_sources,
    has_update_closure,
    reconcile_board_update,
)
from src.agentauth.task_budget import TaskBudget, TaskBudgetError
from src.agentauth.task_recovery_eligibility import inspect_recovery
from src.agentauth.task_tool_policy import codex_tool_name
from src.tasks.records import (
    event_sort_key,
    payload_digest,
    report_sort_key,
    task_events_partition,
    task_ops_partition,
    task_partition,
    task_report_partition,
)
from src.tasks.store import TaskStore, _deserialize, _serialize, _serialize_authority

TASK = "tsk_10000000-0000-4000-8000-000000000001"


def uuid(number):
    return str(UUID(f"10000000-0000-4000-8000-{number:012d}"))


def proof(basis):
    contract = basis["contract"]
    sources = contract_sources(contract)
    return {
        "contract": contract,
        "sources": sources,
        "basis_sha256": payload_digest(basis),
        "mutable_effect": "none",
        "output": "unavailable",
        "replay_permitted": False,
        "image_provenance": {key: {"sources": value, "manifest_sha256": "sha256:" + "b" * 64} for key, value in sources.items()},
        "request_evidence": {"http_receipt_attributed_to_task": False},
    }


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
        identity = {"task_id": TASK, "invocation_id": uuid(2), "generation": 1, "runtime_attempt_id": uuid(3), "scope": scope}
        items = [
            {
                "id": name,
                "title": name,
                "description": "",
                "dependencies": [],
                "input_refs": [],
                "acceptance_criteria": ["Regression passes"],
                "status": status,
                "activity": "Original progress",
                "evidence_refs": [],
                "updated_at": "2026-01-01T10:00:00Z",
            }
            for name, status in (("first", "in_progress"), ("second", "blocked"))
        ]
        board = {
            "schema_version": "1.0",
            "artifact_id": "art_" + uuid(4),
            "content_sha256": "a" * 64,
            "revision": 2,
            "title": "Repair",
            "acceptance_criteria": [],
            "items": items,
        }
        task = {
            **identity,
            "event_id": task_partition(TASK),
            "arrived_at": "META",
            "state": "failed",
            "version": 11,
            "child_exit": {"confirmed": True, "stopped_at": "2026-01-01T10:00:09Z"},
            "queue_ack_status": "confirmed",
            "recovery_required": False,
            "terminal_event_id": TASK + ":3",
            "finalize_digest": "a" * 64,
            "task_board": board,
            "event_sequence": 3,
            "budget_reservation": {"reservation_id": "admission", "targets": []},
            "tool_grants": ["task_board.update"],
            "committed_result_refs": [],
            "result_artifact_ids": [],
        }
        grant = {
            **identity,
            **scope,
            "pk": "TENANT#fixture",
            "sk": "TASK_RUN#" + identity["invocation_id"] + "#GEN#0000000001",
            "execution_capacity_released": True,
            "limits": {"max_usd": "20"},
            "tool_grants": ["task_board.update"],
            "harness": {"tools": [{"permission": "task_board.update", "definition": {"name": codex_tool_name("task_board.update")}}]},
            "workload_uid": uuid(5),
            "workload_name": "worker-pod",
            "workload_namespace": "workers",
        }
        arguments = {
            "expected_revision": 2,
            "updates": [
                {"item_id": name, "status": "validating", "activity": "Ready for checks", "evidence_refs": []} for name in ("first", "second")
            ],
        }
        call = {
            "type": "function_call",
            "call_id": "call_unknown",
            "namespace": "mcp__adp",
            "name": codex_tool_name("task_board.update"),
            "arguments": rfc8785.dumps(arguments).decode(),
        }
        model = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "MODEL#" + uuid(6),
            "turn_id": uuid(6),
            "operation_status": "confirmed",
            "handoff": "confirmed",
            "provider_request_id": "provider-one",
            "usage": {"input_tokens": 10, "output_tokens": 2},
            "responses_response": {"output": [call]},
            "pricing_decision": {"confidence": "verified", "ledger_cost_usd": "0.04"},
            "usage_logged": True,
            "reservation_status": "settled",
            "owner_token": uuid(7),
            "claimed_at": "2026-01-01T10:00:01Z",
            "completed_at": "2026-01-01T10:00:03Z",
            "request_digest": "c" * 64,
            "model_input_transport": {"version": 1, "byte_length": 2000, "content_sha256": "c" * 64},
        }
        tool = {
            **identity,
            "event_id": task_ops_partition(TASK),
            "arrived_at": "TOOL#" + hashlib.sha256(b"call_unknown").hexdigest(),
            "turn_id": uuid(6),
            "call_id": "call_unknown",
            "tool": "task_board.update",
            "arguments_json": call["arguments"],
            "operation_status": "unknown",
            "content": None,
            "automatic_replay_permitted": False,
            "is_error": False,
            "owner_token": uuid(8),
            "claimed_at": "2026-01-01T10:00:04Z",
            "completed_at": "2026-01-01T10:00:08Z",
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
            "validation_operation_count": 0,
        }
        events = []
        for sequence, kind, data, timestamp in [
            (1, "task.accepted", {"status": "accepted"}, "2026-01-01T09:59:00Z"),
            (2, "board.item.updated", {"board_revision": 2, "board_items": copy.deepcopy(items)}, "2026-01-01T10:00:00Z"),
            (3, "task.failed", {"status": "failed", "version": 10}, "2026-01-01T10:00:10Z"),
        ]:
            events.append(
                {
                    **identity,
                    "event_id": task_events_partition(TASK),
                    "arrived_at": event_sort_key(sequence),
                    "sequence": sequence,
                    "task_event_id": f"{TASK}:{sequence}",
                    "type": kind,
                    "data": data,
                    "timestamp": timestamp,
                }
            )
        report = {
            **identity,
            "event_id": task_report_partition(TASK),
            "arrived_at": report_sort_key(generation=1, report_id=uuid(9)),
            "report_id": uuid(9),
            "event_type": "board.item.updated",
            "sequence": 2,
            "task_event_id": TASK + ":2",
            "report_digest": "d" * 64,
        }
        for row in (task, model, tool, *events, report):
            client.put_item(TableName="requests", Item=_serialize(row))
        client.put_item(TableName="authority", Item=_serialize_authority(grant))
        client.put_item(TableName="validation", Item=_serialize(validation))
        evidence = SimpleNamespace(read=AsyncMock(side_effect=lambda basis: proof(basis)))
        budget = TaskBudget(SimpleNamespace())
        budget.verify_settlement = AsyncMock()
        args = dict(repository=repo, task_id=TASK, validation_table="validation", evidence=evidence, reason="Review historical impossible batch")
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
            events=events,
            report=report,
        )


def stored(state):
    return {table: sorted(state.client.scan(TableName=table)["Items"], key=repr) for table in ("requests", "authority", "validation")}


async def eligible(state):
    return await inspect_recovery(
        state.repo, task_id=TASK, tenant="fixture", principal="human:owner", validation_table="validation", budget=state.budget
    )


@pytest.mark.asyncio
async def test_audit_is_the_only_write_and_never_becomes_tool_output(recovery):
    state = recovery
    before = stored(state)
    assert (await eligible(state))["blocker"]["code"] == "task_operation_outcome_unconfirmed"
    preview = await reconcile_board_update(**state.args)
    assert preview["status"] == "review" and stored(state) == before
    assert preview["plan"]["basis"]["board"]["impossible_items"] == ["second"]
    result = await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and not result["task_resumed"] and not result["tool_output_available"]
    after = stored(state)
    assert after["authority"] == before["authority"] and after["validation"] == before["validation"]
    added = [row for row in after["requests"] if row not in before["requests"]]
    assert len(added) == 1 and _deserialize(added[0])["arrived_at"] == audit_key(state.tool["call_id"])
    assert all(row in after["requests"] for row in before["requests"])
    assert state.repo._get(state.tool["event_id"], state.tool["arrived_at"]) == state.tool
    assert (await eligible(state))["allowed"] is True
    state.budget.verify_settlement.assert_awaited()
    assert await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"]) == result


def malformed_request(state):
    arguments = json.loads(state.tool["arguments_json"])
    arguments["updates"][0]["evidence_refs"] = [{"artifact_id": "art_" + uuid(4), "content_sha256": "a" * 60}]
    encoded = rfc8785.dumps(arguments).decode()
    state.tool["arguments_json"] = encoded
    state.tool["request_digest"] = payload_digest(
        {key: state.tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    state.model["responses_response"]["output"][0]["arguments"] = encoded
    for row in (state.tool, state.model):
        state.client.put_item(TableName="requests", Item=_serialize(row))


@pytest.mark.asyncio
async def test_schema_rejection_has_separate_proof_and_preserves_original_unknown(recovery):
    state = recovery
    malformed_request(state)
    before = stored(state)
    preview = await reconcile_board_update(**state.args)
    assert stored(state) == before
    basis = preview["plan"]["basis"]
    assert basis["contract"] == SCHEMA_CONTRACT and preview["plan"]["proof"]["sources"] == SCHEMA_SOURCE_HASHES
    assert basis["schema_errors"] == [{"loc": ["updates", 0, "evidence_refs", 0, "content_sha256"], "type": "string_pattern_mismatch"}]
    assert basis["board"]["impossible_items"] == []
    result = await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and not result["task_resumed"]
    assert state.repo._get(state.tool["event_id"], state.tool["arrived_at"]) == state.tool
    assert (await eligible(state))["allowed"] is True


@pytest.mark.asyncio
async def test_schema_recovery_cannot_reuse_legacy_image_proof(recovery):
    state = recovery
    malformed_request(state)
    state.evidence.read.side_effect = lambda basis: proof({**basis, "contract": CONTRACT})
    before = stored(state)
    with pytest.raises(ValueError, match="Independent historical"):
        await reconcile_board_update(**state.args)
    assert stored(state) == before


@pytest.mark.asyncio
async def test_unreviewed_schema_failure_does_not_establish_historical_no_effect(recovery):
    state = recovery
    malformed_request(state)
    arguments = json.loads(state.tool["arguments_json"])
    arguments["updates"][0]["activity"] = None
    state.tool["arguments_json"] = rfc8785.dumps(arguments).decode()
    state.model["responses_response"]["output"][0]["arguments"] = state.tool["arguments_json"]
    for row in (state.tool, state.model):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    before = stored(state)
    with pytest.raises(ValueError, match="Unsupported historical schema"):
        await reconcile_board_update(**state.args)
    assert stored(state) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "possible",
        "revision",
        "missing_field",
        "duplicate_item",
        "cycle",
        "model_call",
        "manifest",
        "request_hash",
        "other_unknown",
        "running",
        "capacity",
        "queue",
        "child",
        "validation",
        "publication",
        "event_gap",
        "event_revision",
        "event_item",
        "report_missing",
        "report_duplicate",
        "report_scope",
        "report_same_request",
        "grant_principal",
        "grant_tenant",
    ],
)
async def test_unknown_is_never_automatically_safe(recovery, change):
    state = recovery
    if change == "possible":
        state.task["task_board"]["items"][1]["status"] = "in_progress"
    elif change == "revision":
        state.task["task_board"]["revision"] = 3
    elif change == "missing_field":
        del state.task["task_board"]["items"][1]["dependencies"]
    elif change == "duplicate_item":
        state.task["task_board"]["items"][1]["id"] = "first"
    elif change == "cycle":
        state.task["task_board"]["items"][0]["dependencies"] = ["second"]
        state.task["task_board"]["items"][1]["dependencies"] = ["first"]
    elif change == "model_call":
        state.model["responses_response"]["output"][0]["call_id"] = "different"
    elif change == "manifest":
        state.model["model_input_transport"]["content_sha256"] = "e" * 64
    elif change == "request_hash":
        state.tool["request_digest"] = "e" * 64
    elif change == "other_unknown":
        state.model["operation_status"] = "unknown"
    elif change == "running":
        state.task["state"] = "running"
    elif change == "capacity":
        state.grant["execution_capacity_released"] = False
    elif change == "grant_principal":
        state.grant["canonical_principal"] = "human:other"
    elif change == "grant_tenant":
        state.grant["tenant"] = "other"
    elif change == "queue":
        state.task["queue_ack_status"] = "unknown"
    elif change == "child":
        state.task["child_exit"]["confirmed"] = False
    elif change == "validation":
        state.validation["validation_active_operation"] = "still-active"
    elif change == "publication":
        state.client.put_item(TableName="requests", Item=_serialize({"event_id": task_ops_partition(TASK), "arrived_at": "PUBLICATION#attempt"}))
    elif change == "event_gap":
        state.client.delete_item(TableName="requests", Key=_serialize({key: state.events[0][key] for key in ("event_id", "arrived_at")}))
    elif change == "event_revision":
        state.events[1]["data"]["board_revision"] = 3
    elif change == "event_item":
        state.events[1]["data"]["board_items"][1]["activity"] = "different history"
    elif change == "report_missing":
        state.client.delete_item(TableName="requests", Key=_serialize({key: state.report[key] for key in ("event_id", "arrived_at")}))
    elif change == "report_duplicate":
        extra = {**state.report, "report_id": uuid(10), "arrived_at": report_sort_key(generation=1, report_id=uuid(10))}
        state.client.put_item(TableName="requests", Item=_serialize(extra))
    elif change == "report_scope":
        state.report["scope"] = {"tenant": "other", "canonical_principal": "human:owner"}
    elif change == "report_same_request":
        preview = await reconcile_board_update(**state.args)
        state.report["report_digest"] = preview["plan"]["basis"]["history"]["rejected_report_digest"]
    for row in (state.task, state.model, state.tool, state.events[1], state.events[2]):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    if change != "report_missing":
        state.client.put_item(TableName="requests", Item=_serialize(state.report))
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    state.client.put_item(TableName="validation", Item=_serialize(state.validation))
    before = stored(state)
    with pytest.raises((ValueError, TypeError, KeyError)):
        await reconcile_board_update(**state.args)
    assert stored(state) == before
    assert not (await eligible(state)).get("allowed", False)


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["sources", "attributed", "replay", "output", "manifest"])
async def test_bad_provenance_cannot_create_audit(recovery, change):
    state = recovery

    def changed(basis):
        value = copy.deepcopy(proof(basis))
        if change == "sources":
            value["sources"]["gateway"]["app/src/tasks/store.py"] = "e" * 64
        elif change == "attributed":
            value["request_evidence"]["http_receipt_attributed_to_task"] = True
        elif change == "replay":
            value["replay_permitted"] = True
        elif change == "output":
            value["output"] = "fabricated rejection"
        else:
            value["image_provenance"]["gateway"]["manifest_sha256"] = "latest"
        return value

    state.evidence.read.side_effect = changed
    before = stored(state)
    with pytest.raises(ValueError):
        await reconcile_board_update(**state.args)
    assert stored(state) == before


@pytest.mark.asyncio
async def test_stale_plan_and_changed_inventory_cannot_apply(recovery):
    state = recovery
    with pytest.raises(ValueError, match="snapshot changed"):
        await reconcile_board_update(**state.args, apply=True, expected_snapshot="f" * 64)

    def change_during_proof(basis):
        state.task["version"] += 1
        state.client.put_item(TableName="requests", Item=_serialize(state.task))
        return proof(basis)

    state.evidence.read.side_effect = change_during_proof
    with pytest.raises(ValueError, match="inventory changed"):
        await reconcile_board_update(**state.args)
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"])) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("race", ["board", "tool", "late_accounting"])
async def test_native_transaction_fences_late_writes(recovery, monkeypatch, race):
    state = recovery
    other = {**state.model, "arrived_at": "MODEL#" + uuid(20), "turn_id": uuid(20)}
    state.client.put_item(TableName="requests", Item=_serialize(other))
    preview = await reconcile_board_update(**state.args)
    transact = state.client.transact_write_items

    def concurrent(**kwargs):
        if race == "tool":
            state.client.put_item(TableName="requests", Item=_serialize({**state.tool, "content": "unexpected output"}))
        else:
            changed = copy.deepcopy(state.task)
            changed["version"] += 1
            if race == "board":
                changed["task_board"]["revision"] += 1
            else:
                other["pricing_decision"] = {"confidence": "verified", "ledger_cost_usd": "0.05"}
                state.client.put_item(TableName="requests", Item=_serialize(other))
            state.client.put_item(TableName="requests", Item=_serialize(changed))
        return transact(**kwargs)

    monkeypatch.setattr(state.client, "transact_write_items", concurrent)
    with pytest.raises(state.client.exceptions.TransactionCanceledException):
        await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"])) is None


@pytest.mark.asyncio
async def test_late_accounting_after_audit_invalidates_closure(recovery):
    state = recovery
    other = {**state.model, "arrived_at": "MODEL#" + uuid(20), "turn_id": uuid(20)}
    state.client.put_item(TableName="requests", Item=_serialize(other))
    preview = await reconcile_board_update(**state.args)
    await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert (await eligible(state))["allowed"] is True
    other["pricing_decision"] = {"confidence": "verified", "ledger_cost_usd": "0.05"}
    state.task["version"] += 1
    state.client.put_item(TableName="requests", Item=_serialize(other))
    state.client.put_item(TableName="requests", Item=_serialize(state.task))
    assert (await eligible(state))["blocker"]["code"] == "task_operation_outcome_unconfirmed"


@pytest.mark.asyncio
async def test_audit_does_not_bypass_budget_settlement(recovery):
    state = recovery
    preview = await reconcile_board_update(**state.args)
    await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    state.budget.verify_settlement.side_effect = TaskBudgetError("not settled")
    assert (await eligible(state))["allowed"] is False


@pytest.mark.asyncio
async def test_large_complete_inventory_uses_small_transaction_and_audit(recovery, monkeypatch):
    state = recovery
    for number in range(100, 214):
        row = {**state.model, "arrived_at": "MODEL#" + uuid(number), "turn_id": uuid(number), "content": "retained output " * 1000}
        state.client.put_item(TableName="requests", Item=_serialize(row))
    preview = await reconcile_board_update(**state.args)
    assert preview["plan"]["basis"]["operation_count"] == 116
    assert len(rfc8785.dumps(preview["plan"])) < 16000
    transact = state.client.transact_write_items
    sizes = []

    def bounded(**kwargs):
        sizes.append(len(kwargs["TransactItems"]))
        assert len(kwargs["TransactItems"]) < 10
        assert len(rfc8785.dumps(_deserialize(kwargs["TransactItems"][0]["Put"]["Item"]))) < 16000
        return transact(**kwargs)

    monkeypatch.setattr(state.client, "transact_write_items", bounded)
    await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert sizes == [7]
    task, grant, operations, validation, _, _ = _read(state.repo, TASK, "validation")
    assert has_update_closure(repository=state.repo, task=task, grant=grant, operations=operations, validation=validation, tool=state.tool)


def artifact_read_case(state):
    from src.agentauth.task_board_update_recovery import ARTIFACT_CONTRACT

    artifact_id = "art_" + uuid(71)
    state.task["artifact_ids"] = [artifact_id]
    reference = {"artifact_id": artifact_id, "content_sha256": "e" * 64, "pointer": ""}
    state.task["task_board"]["items"][0]["input_refs"] = [reference]
    state.events[1]["data"]["board_items"][0]["input_refs"] = [reference]
    for row in (state.task, state.grant):
        row["tool_grants"] = ["task_artifacts.read"]
    state.grant["harness"]["tools"] = [{"permission": "task_artifacts.read", "definition": {"name": codex_tool_name("task_artifacts.read")}}]
    arguments = {"artifact_id": artifact_id, "content_sha256": "e" * 80, "pointer": "", "offset": 12288, "limit": 12288}
    state.tool.update(tool="task_artifacts.read", arguments_json=rfc8785.dumps(arguments).decode())
    state.tool["request_digest"] = payload_digest(
        {key: state.tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    state.model["responses_response"]["output"][0].update(name=codex_tool_name("task_artifacts.read"), arguments=state.tool["arguments_json"])
    for row in (state.task, state.tool, state.model, *state.events):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    return ARTIFACT_CONTRACT


async def test_malformed_artifact_read_requires_separate_provenance_audit(recovery):
    state = recovery
    contract = artifact_read_case(state)
    before = stored(state)
    assert (await eligible(state))["allowed"] is False
    preview = await reconcile_board_update(**state.args)
    assert preview["plan"]["basis"]["contract"] == contract
    assert stored(state) == before
    result = await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and result["task_resumed"] is False
    assert state.repo._get(task_ops_partition(TASK), state.tool["arrived_at"])["operation_status"] == "unknown"
    assert state.repo._get(task_ops_partition(TASK), audit_key(state.tool["call_id"], "task_artifacts.read"))["phase"] == "complete"
    assert (await eligible(state))["allowed"] is True
    assert await reconcile_board_update(**state.args) == result


@pytest.mark.parametrize("fault", ["valid_digest", "foreign_artifact", "source_hash", "active_task", "missing_model", "source_provenance", "race"])
async def test_artifact_recovery_preserves_native_gates(recovery, fault):
    state = recovery
    artifact_read_case(state)
    if fault in {"valid_digest", "foreign_artifact"}:
        arguments = json.loads(state.tool["arguments_json"])
        arguments["content_sha256" if fault == "valid_digest" else "artifact_id"] = "e" * 64 if fault == "valid_digest" else "art_" + uuid(99)
        state.tool["arguments_json"] = rfc8785.dumps(arguments).decode()
        state.tool["request_digest"] = payload_digest(
            {key: state.tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
        )
        state.model["responses_response"]["output"][0]["arguments"] = state.tool["arguments_json"]
    elif fault == "source_hash":
        state.task["task_board"]["items"][0]["input_refs"][0]["content_sha256"] = "e" * 80
    elif fault == "active_task":
        state.task["state"] = "running"
    elif fault == "missing_model":
        state.model["responses_response"]["output"] = []
    elif fault == "source_provenance":
        state.evidence.read.side_effect = lambda basis: {**proof(basis), "image_provenance": {}}
    for row in (state.task, state.tool, state.model):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    before = stored(state)
    if fault == "race":
        preview = await reconcile_board_update(**state.args)
        state.task["version"] += 1
        state.client.put_item(TableName="requests", Item=_serialize(state.task))
        with pytest.raises(ValueError, match="snapshot changed"):
            await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    else:
        with pytest.raises((ValueError, TypeError)):
            await reconcile_board_update(**state.args)
        assert stored(state) == before
    assert (await eligible(state))["allowed"] is False


def unknown_validation(state):
    from src.agentauth.task_repository_policy import TaskRepositoryBinding

    state.tool["tool"] = "validation.run"
    state.tool["arguments_json"] = rfc8785.dumps({"check": "not-enrolled", "commit": "a" * 40}).decode()
    state.tool["request_digest"] = payload_digest(
        {key: state.tool[key] for key in ("turn_id", "call_id", "tool", "arguments_json", "invocation_id", "generation", "runtime_attempt_id")}
    )
    state.model["responses_response"]["output"][0].update(arguments=state.tool["arguments_json"], name=codex_tool_name("validation.run"))
    state.task["tool_grants"] = state.grant["tool_grants"] = ["validation.run"]
    state.grant["harness"]["tools"] = [{"permission": "validation.run", "definition": {"name": codex_tool_name("validation.run")}}]
    binding = TaskRepositoryBinding(
        provider="github",
        connection_id="connection",
        repository_id="123",
        repository="org/repo",
        base_branch="main",
        validation_checks=[{"name": "enrolled", "image": "sha256:" + "a" * 64, "argv": ["true"]}],
    )
    state.grant["repository_binding"] = {"alias": "repo", "binding": binding.model_dump()}
    for row in (state.task, state.tool, state.model):
        state.client.put_item(TableName="requests", Item=_serialize(row))
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))


@pytest.mark.asyncio
async def test_unadmitted_check_no_job_audit_preserves_failed_task_and_normal_admission(recovery):
    from src.agentauth.task_board_update_recovery import VALIDATION_CONTRACT

    state = recovery
    unknown_validation(state)
    before = stored(state)
    assert (await eligible(state))["allowed"] is False
    preview = await reconcile_board_update(**state.args)
    assert stored(state) == before and preview["plan"]["basis"]["contract"] == VALIDATION_CONTRACT
    await reconcile_board_update(**state.args, apply=True, expected_snapshot=preview["snapshot"])
    assert (await eligible(state))["allowed"] is True
    after = stored(state)
    assert after["authority"] == before["authority"] and after["validation"] == before["validation"]
    added = [_deserialize(row) for row in after["requests"] if row not in before["requests"]]
    assert len(added) == 1 and added[0]["arrived_at"].startswith("VALIDATION_INPUT_RECOVERY#")
    assert all(row in after["requests"] for row in before["requests"])


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["enrolled", "policy", "job", "model", "sources", "active", "unsettled"])
async def test_unadmitted_check_audit_requires_exact_policy_no_jobs_and_history(recovery, fault):
    state = recovery
    unknown_validation(state)
    if fault == "enrolled":
        state.grant["repository_binding"]["binding"]["validation_checks"][0]["name"] = "not-enrolled"
    elif fault == "policy":
        del state.grant["repository_binding"]
    elif fault == "job":
        state.client.put_item(TableName="validation", Item=_serialize({"event_id": task_partition(TASK), "arrived_at": "VALIDATION#unexpected"}))
    elif fault == "model":
        state.model["responses_response"]["output"][0]["arguments"] = "{}"
    elif fault == "sources":
        state.evidence.read.side_effect = lambda basis: proof({**basis, "contract": CONTRACT})
    elif fault == "active":
        state.validation["validation_active_operation"] = "active"
    else:
        state.model["reservation_status"] = "reserved"
    state.client.put_item(TableName="authority", Item=_serialize_authority(state.grant))
    state.client.put_item(TableName="requests", Item=_serialize(state.model))
    state.client.put_item(TableName="validation", Item=_serialize(state.validation))
    before = stored(state)
    with pytest.raises(ValueError):
        await reconcile_board_update(**state.args)
    assert stored(state) == before
