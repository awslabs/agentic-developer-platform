"""Native signed-reasoning recovery is metered once and never resumes work."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from pricing_policy import RoutingEvidence, build_pricing_decision, canonical_billing_model_id, load_snapshot, normalize_usage
from src.agentauth.task_logged_messages_recovery import validate_logged_messages
from src.agentauth.task_logged_response_recovery import reconcile_logged_response
from src.agentauth.task_model_binding import TASK_REQUEST_SHAPE
from src.tasks.records import payload_digest
from src.tasks.store import _serialize, _serialize_authority
from tests.agentauth.test_task_logged_response_recovery import stopped  # noqa: F401
from tests.agentauth.test_task_model_accounting_recovery import TASK, accounting, recovery  # noqa: F401


def native_response(operation):
    model = "global.anthropic.claude-opus-5-5"
    native = {"messages": [{"role": "user", "content": [{"type": "text", "text": "Populate setup"}]}], "max_tokens": 64}
    operation.update(model_id=model, request_digest=payload_digest(native))
    response = {
        "model": "claude-opus-5-5",
        "content": [{"type": "thinking", "thinking": "", "signature": "opaque-signed-state"}, {"type": "text", "text": "{}"}],
        "stop_reason": "end_turn",
        "usage": {
            "input_tokens": 30,
            "output_tokens": 8,
            "output_tokens_details": {"thinking_tokens": 2},
            "service_tier": "standard",
            "cache_read_input_tokens": 0,
            "cache_creation_input_tokens": 0,
            "cache_creation": {"ephemeral_5m_input_tokens": 0, "ephemeral_1h_input_tokens": 0},
        },
    }
    event = {
        "accountId": "123456789012",
        "region": "us-east-1",
        "operation": "InvokeModel",
        "modelId": "arn:aws:bedrock:us-east-1:123456789012:inference-profile/" + model,
        "timestamp": "2026-01-01T09:59:59Z",
        "requestId": "provider-original",
        "input": {"inputTokenCount": 30},
        "output": {"outputBodyJson": response, "outputTokenCount": 8},
    }
    request = {**native, "model": model, "stream": False, "anthropic_version": "bedrock-2023-05-31"}
    return event, request


@pytest.fixture
async def messages(stopped):  # noqa: F811
    s = stopped
    original = deepcopy(s.original)
    event, request = native_response(original)
    binding = {"model_id": original["model_id"], "transport": "anthropic_messages", "request_shape_version": TASK_REQUEST_SHAPE}
    s.base.grant["model_binding"] = binding
    s.base.client.put_item(TableName="requests", Item=_serialize(original))
    s.base.client.put_item(TableName="authority", Item=_serialize_authority(s.base.grant))
    proof = validate_logged_messages(original, s.base.grant, event, request, account="123456789012", region="us-east-1")
    snapshot = load_snapshot()
    routing = RoutingEvidence(
        original_model_id=original["model_id"],
        billing_model_id=canonical_billing_model_id(original["model_id"]),
        forwarded_model_id=original["model_id"],
        endpoint_host="bedrock-runtime.us-east-1.amazonaws.com",
        endpoint_region="us-east-1",
        geography="global_cris",
        served_service_tier_raw="standard",
    )
    decision = build_pricing_decision(
        request_id="turn",
        org_id="fixture",
        usage=normalize_usage(proof["response"]["usage"], api_format="anthropic"),
        evidence=routing,
        rows=snapshot.rates,
        snapshot=snapshot,
        generation_id=1,
        pointer_revision=1,
    ).to_dict()
    assert decision["confidence"] == "verified"
    args = {**s.args, "evidence": SimpleNamespace(read=AsyncMock(return_value=proof)), "price": AsyncMock(return_value=decision)}
    return SimpleNamespace(base=s.base, args=args, original=original, event=event, request=request, proof=proof)


@pytest.mark.asyncio
async def test_original_messages_usage_settles_once_without_task_resume(messages):
    s = messages
    before = s.base.repo.read_task(TASK)
    preview = await reconcile_logged_response(**s.args)
    assert preview["status"] == "review" and preview["task_resumed"] is False
    assert s.base.repo.read_task(TASK) == before
    result = await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert result["status"] == "complete" and result["task_resumed"] is False
    assert await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"]) == result
    task = s.base.repo.read_task(TASK)
    assert task["state"] == "failed" and task.get("result") == before.get("result")
    operation = s.base.repo._get(s.original["event_id"], s.original["arrived_at"])
    assert operation["reservation_status"] == "settled" and operation["usage_logged"] is True
    assert operation["content"] == [{"type": "text", "text": "{}"}]
    assert operation["usage"]["output_tokens"] == 8
    assert operation["provider_request_id"] == "provider-original"


@pytest.mark.asyncio
async def test_text_only_task_without_validation_authority_settles_with_absence_guard(messages):
    s = messages
    task = s.base.repo.read_task(TASK)
    task["tool_grants"] = []
    s.base.grant["tool_grants"] = []
    s.base.client.put_item(TableName="requests", Item=_serialize(task))
    s.base.client.put_item(TableName="authority", Item=_serialize_authority(s.base.grant))
    for table, row in [("requests", s.base.tool), ("validation", s.base.validation)]:
        s.base.client.delete_item(TableName=table, Key=_serialize({k: row[k] for k in ("event_id", "arrived_at")}))
    preview = await reconcile_logged_response(**s.args)
    done = await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"])
    assert done["status"] == "complete" and done["task_resumed"] is False
    assert s.base.client.scan(TableName="validation")["Items"] == []
    assert await reconcile_logged_response(**s.args, apply=True, expected_snapshot=preview["snapshot"]) == done


@pytest.mark.asyncio
async def test_missing_validation_does_not_bypass_frozen_tool_authority(messages):
    s = messages
    s.base.client.delete_item(TableName="validation", Key=_serialize({k: s.base.validation[k] for k in ("event_id", "arrived_at")}))
    with pytest.raises(ValueError, match="frozen text-only"):
        await reconcile_logged_response(**s.args)
    s.args["writer"].write.assert_not_awaited()


@pytest.mark.parametrize(
    "mutation",
    [
        lambda e, r: e.update(accountId="999999999999"),
        lambda e, r: e.update(operation="InvokeModelWithResponseStream"),
        lambda e, r: e.update(timestamp="2026-01-02T00:00:00Z"),
        lambda e, r: e.update(timestamp="2026-01-01T09:00:00Z"),
        lambda e, r: r.update(stream=True),
        lambda e, r: r.update(max_tokens=128),
        lambda e, r: r.update(tools=[]),
        lambda e, r: e["output"].update(outputTokenCount=7),
        lambda e, r: e["input"].update(inputTokenCount=31),
        lambda e, r: e["output"]["outputBodyJson"].update(stop_reason="max_tokens"),
        lambda e, r: e["output"]["outputBodyJson"]["content"][0].update(signature=""),
        lambda e, r: e["output"]["outputBodyJson"]["content"][0].update(unexpected=True),
    ],
)
@pytest.mark.asyncio
async def test_unrelated_unbound_or_malformed_provider_evidence_refused(messages, mutation):
    s = messages
    event, request = deepcopy(s.event), deepcopy(s.request)
    mutation(event, request)
    with pytest.raises(ValueError):
        validate_logged_messages(s.original, s.base.grant, event, request, account="123456789012", region="us-east-1")
