"""Logged output reconciliation preserves stopped work and settles only once."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pricing_policy import RoutingEvidence, build_pricing_decision, load_snapshot, normalize_usage
from src.agentauth.task_logged_response_recovery import reconcile_logged_response, validate_logged_response
from src.tasks.records import payload_digest
from src.tasks.store import _serialize, _serialize_authority
from tests.agentauth.test_task_model_accounting_recovery import TASK, accounting, recovery  # noqa: F401


def logged(operation):
    request = {
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "Continue retained work"}]}],
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 64,
    }
    operation["request_digest"] = payload_digest(request)
    response = {
        "id": "provider-response",
        "status": "incomplete",
        "model": "us.openai.gpt-6-sol",
        "max_output_tokens": 64,
        "incomplete_details": {"reason": "max_output_tokens"},
        "completed_at": 1767261600,
        "service_tier": "default",
        "output": [{"type": "function_call", "arguments": '{"broken":'}],
        "usage": {
            "input_tokens": 30,
            "output_tokens": 64,
            "total_tokens": 94,
            "input_tokens_details": {"cached_tokens": 10, "cache_write_tokens": 20},
        },
    }
    event = {
        "accountId": "123456789012",
        "region": "us-east-1",
        "operation": "Responses",
        "modelId": "arn:aws:bedrock:us-east-1:123456789012:inference-profile/us.openai.gpt-6-sol",
        "timestamp": operation["claimed_at"],
        "requestId": "provider-original",
        "input": {"inputTokenCount": 0, "cacheReadInputTokenCount": 10, "cacheWriteInputTokenCount": 20},
        "output": {"outputBodyJson": response, "outputTokenCount": 64},
    }
    return event, {**request, "model": "us.openai.gpt-6-sol", "stream": False, "store": False, "include": ["reasoning.encrypted_content"]}


@pytest.fixture
async def stopped(accounting):  # noqa: F811
    s = accounting
    b = s.base
    original = {
        k: v for k, v in b.model.items() if k not in {"usage_logged", "usage", "pricing_decision", "provider_request_id", "responses_response"}
    }
    original.update(
        operation_status="unknown",
        handoff="unknown",
        reservation_status="unknown",
        usage=None,
        automatic_replay_permitted=False,
        error_code="model_outcome_unknown",
        model_id="openai.gpt-6-sol",
        claimed_at="2026-01-01T09:59:58Z",
    )
    event, request = logged(original)
    b.grant["model_binding"] = {"model_id": original["model_id"], "transport": "openai_responses"}
    b.tool.update(operation_status="confirmed", turn_id="earlier", content="retained checkpoint")
    b.client.put_item(TableName="requests", Item=_serialize(b.tool))
    b.client.put_item(TableName="requests", Item=_serialize(original))
    b.client.put_item(TableName="authority", Item=_serialize_authority(b.grant))
    proof = validate_logged_response(original, b.grant, event, request, account="123456789012", region="us-east-1")
    snapshot = load_snapshot()
    routing = RoutingEvidence(
        original_model_id=original["model_id"],
        billing_model_id=original["model_id"],
        forwarded_model_id="us." + original["model_id"],
        endpoint_host="bedrock-runtime.us-east-1.amazonaws.com",
        endpoint_region="us-east-1",
        geography="geo_cris",
        served_service_tier_raw="default",
    )
    decision = build_pricing_decision(
        request_id="turn",
        org_id="fixture",
        usage=normalize_usage(proof["response"]["usage"], api_format="openai"),
        evidence=routing,
        rows=snapshot.rates,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    ).to_dict()
    assert decision["confidence"] == "verified"
    args = {k: v for k, v in s.args.items() if k != "resolve_decision"}
    args.update(evidence=SimpleNamespace(read=AsyncMock(return_value=proof)), price=AsyncMock(return_value=decision))
    return SimpleNamespace(base=b, accounting=s, args=args, original=original, event=event, request=request, proof=proof)


@pytest.mark.asyncio
async def test_aws_evidence_binds_request_and_quarantines_all_output(stopped):
    s = stopped
    assert s.proof["response"]["output"] == []
    assert s.proof["discarded_response_sha256"] == payload_digest(s.event["output"]["outputBodyJson"])
    for field, value in [("accountId", "other"), ("requestId", ""), ("timestamp", "2026-01-01T09:59:59Z")]:
        with pytest.raises(ValueError):
            validate_logged_response(s.original, s.base.grant, {**s.event, field: value}, s.request, account="123456789012", region="us-east-1")
    with pytest.raises(ValueError, match="digest"):
        validate_logged_response(
            s.original, s.base.grant, s.event, {**s.request, "max_output_tokens": 65}, account="123456789012", region="us-east-1"
        )


@pytest.mark.asyncio
async def test_preview_then_exact_positive_settlement_without_reopening_task(stopped):
    s, a = stopped, stopped.accounting
    before = {table: s.base.client.scan(TableName=table)["Items"] for table in ("requests", "authority", "validation")}
    preview = await reconcile_logged_response(**s.args)
    assert preview["status"] == "review"
    assert {table: s.base.client.scan(TableName=table)["Items"] for table in before} == before
    assert await a.redis.hgetall(a.project.key()) == a.original_project
    done = await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert done["status"] == "complete" and done["task_resumed"] is False
    current = s.base.repo._get(s.original["event_id"], s.original["arrived_at"])
    assert current["responses_response"]["output"] == []
    assert current["usage_logged"] and current["reservation_status"] == "settled"
    assert "error_code" not in current
    assert current["automatic_replay_permitted"] is False
    audit = s.base.repo._get(s.original["event_id"], "LOGGED_RESPONSE_RECOVERY#turn")
    assert audit["plan"]["operation"] == s.original
    assert s.base.repo.read_task(TASK) == {**s.base.task, "version": 11}
    assert s.base.repo._get(s.base.tool["event_id"], s.base.tool["arrived_at"]) == s.base.tool
    project = await a.redis.hgetall(a.project.key())
    assert await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"]) == done
    assert await a.redis.hgetall(a.project.key()) == project
    a.writer.write.assert_awaited_once()


@pytest.mark.asyncio
async def test_partial_accounting_resumes_same_audit_without_discarding_unknown_receipt(stopped, monkeypatch):
    s, a = stopped, stopped.accounting
    preview = await reconcile_logged_response(**s.args)
    original_eval = a.redis.eval
    count = 0

    async def fail_second(*args):
        nonlocal count
        count += 1
        if count == 2:
            raise ValueError("second meter unavailable")
        return await original_eval(*args)

    monkeypatch.setattr(a.redis, "eval", fail_second)
    with pytest.raises(ValueError, match="second meter"):
        await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert s.base.repo._get(s.original["event_id"], s.original["arrived_at"]) == s.original
    monkeypatch.setattr(a.redis, "eval", original_eval)
    assert (await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"]))["status"] == "complete"


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["task", "tool", "validation", "proof", "price"])
async def test_native_or_evidence_changes_refuse_before_writing(stopped, change):
    s = stopped
    preview = await reconcile_logged_response(**s.args)
    if change == "task":
        s.base.client.put_item(TableName="requests", Item=_serialize({**s.base.task, "state": "running"}))
    if change == "tool":
        s.base.client.put_item(TableName="requests", Item=_serialize({**s.base.tool, "turn_id": "turn"}))
    if change == "validation":
        s.base.client.put_item(TableName="validation", Item=_serialize({**s.base.validation, "validation_active_operation": "pending"}))
    if change == "proof":
        proof = deepcopy(s.proof)
        proof["response"]["output"] = [{"type": "function_call"}]
        s.args["evidence"].read.return_value = proof
    if change == "price":
        s.args["price"].return_value = {**s.args["price"].return_value, "ledger_cost_usd": "0"}
    with pytest.raises(ValueError):
        await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    s.accounting.writer.write.assert_not_awaited()
    assert await s.accounting.redis.hgetall(s.accounting.run.key()) == s.accounting.original_run


@pytest.mark.asyncio
async def test_final_transaction_capacity_is_checked_before_any_writes(stopped, monkeypatch):
    import src.agentauth.task_logged_response_recovery as module

    s = stopped
    original = module._bounded_transaction

    def final_too_large(commands):
        if sum("Put" in command for command in commands) == 3:
            raise ValueError("final transaction exceeds bound")
        return original(commands)

    monkeypatch.setattr(module, "_bounded_transaction", final_too_large)
    with pytest.raises(ValueError, match="final transaction"):
        await reconcile_logged_response(**s.args, apply=True, expected_snapshot="not-reached")
    s.accounting.writer.write.assert_not_awaited()
    assert s.base.repo._get(s.original["event_id"], "LOGGED_RESPONSE_RECOVERY#turn") is None


@pytest.mark.asyncio
async def test_completed_audit_rechecks_retained_task_inventory(stopped):
    s = stopped
    preview = await reconcile_logged_response(**s.args)
    await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    s.base.client.put_item(TableName="requests", Item=_serialize({**s.base.tool, "content": "different evidence"}))
    with pytest.raises(ValueError, match="inventory differs"):
        await reconcile_logged_response(**s.args)
