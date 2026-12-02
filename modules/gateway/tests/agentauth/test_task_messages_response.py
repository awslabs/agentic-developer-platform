"""Signed provider metadata cannot break text Tasks or leak into their reports."""

import io
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth import task_model as module
from src.tasks.store import TaskStoreError


@pytest.mark.parametrize("thinking", ["", "opaque provider state"])
@pytest.mark.asyncio
async def test_native_signed_thinking_keeps_text_result_and_all_usage(monkeypatch, thinking):
    document = {
        "content": [
            {"type": "thinking", "thinking": thinking, "signature": "signed-state"},
            {"type": "text", "text": '{"values":{"branch":"main"}}'},
        ],
        "stop_reason": "end_turn",
        "usage": {"input_tokens": 110, "output_tokens": 80, "output_tokens_details": {"thinking_tokens": 50}, "service_tier": "standard"},
    }
    stream = io.BytesIO(json.dumps(document).encode())
    client = SimpleNamespace(
        meta=SimpleNamespace(region_name="us-east-1", endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
        invoke_model=Mock(return_value={"body": stream, "ResponseMetadata": {"RequestId": "provider-original"}}),
    )
    monkeypatch.setattr(module.boto3, "client", Mock(return_value=client))
    price = AsyncMock(return_value=SimpleNamespace(ledger_cost_usd="0.001", confidence="verified"))
    monkeypatch.setattr(module, "price_completed_usage", price)
    before_send = Mock()
    request = {"messages": [{"role": "user", "content": [{"type": "text", "text": "Populate setup"}]}], "max_tokens": 100}
    result = await module.invoke_task_messages(
        None,
        identity=SimpleNamespace(tenant="fixture"),
        binding={"model_id": "global.anthropic.claude-opus-5-5"},
        target=SimpleNamespace(is_platform=True, region="us-east-1"),
        request=request,
        operation_id="original-turn",
        before_send=before_send,
    )
    assert result["content"] == document["content"]
    assert result["usage"] == {"input_tokens": 110, "output_tokens": 80}
    assert result["provider_request_id"] == "provider-original"
    assert price.await_args.kwargs["raw_usage"] == document["usage"]
    assert price.await_args.kwargs["api_format"] == "anthropic"
    assert stream.closed
    before_send.assert_called_once_with()
    client.invoke_model.assert_called_once()
    assert "thinking" not in json.loads(client.invoke_model.call_args.kwargs["body"])


def test_sdk_and_text_contracts_preserve_signed_conversation_state():
    content = [{"type": "thinking", "thinking": "private", "signature": "sig"}, {"type": "text", "text": "visible"}]
    assert module.messages_response_content({"content": content}, {"tools": []}) == content
    assert module.messages_response_content({"content": content}, {}) == content


@pytest.mark.parametrize(
    "block",
    [
        {"type": "thinking", "thinking": "", "signature": ""},
        {"type": "thinking", "thinking": "", "signature": "sig", "unexpected": True},
        {"type": "tool_use", "id": "tool_1", "name": "Bash", "input": {}},
        {"type": "unknown", "data": "ignored?"},
        {"type": "text", "text": "visible", "unexpected": True},
    ],
)
def test_text_contract_still_rejects_unknown_or_malformed_blocks(block):
    with pytest.raises(TaskStoreError, match="unsupported content"):
        module.messages_response_content({"content": [block, {"type": "text", "text": "visible"}]}, {})


def test_reasoning_only_token_limit_does_not_fabricate_text():
    # A metered response can exhaust its bound before emitting visible text.
    # The caller still validates stop/usage and preserves the real accounting.
    content = [{"type": "thinking", "thinking": "", "signature": "sig"}]
    assert module.messages_response_content({"content": content}, {}) == content


@pytest.mark.parametrize("stop_reason", [None, "end_turn", "max_tokens", "invented"])
def test_empty_content_requires_an_explicit_provider_refusal(stop_reason):
    with pytest.raises(TaskStoreError, match="unsupported content"):
        module.messages_response_content({"content": [], "stop_reason": stop_reason}, {})


@pytest.mark.asyncio
async def test_native_empty_refusal_retains_input_usage_and_provider_receipt(monkeypatch):
    document = {"content": [], "stop_reason": "refusal", "usage": {"input_tokens": 110, "output_tokens": 0, "service_tier": "standard"}}
    stream = io.BytesIO(json.dumps(document).encode())
    client = SimpleNamespace(
        meta=SimpleNamespace(region_name="us-east-1", endpoint_url="https://bedrock-runtime.us-east-1.amazonaws.com"),
        invoke_model=Mock(return_value={"body": stream, "ResponseMetadata": {"RequestId": "provider-refusal"}}),
    )
    monkeypatch.setattr(module.boto3, "client", Mock(return_value=client))
    price = AsyncMock(return_value=SimpleNamespace(ledger_cost_usd="0.001", confidence="verified"))
    monkeypatch.setattr(module, "price_completed_usage", price)
    result = await module.invoke_task_messages(
        None,
        identity=SimpleNamespace(tenant="fixture"),
        binding={"model_id": "global.anthropic.claude-opus-5-5"},
        target=SimpleNamespace(is_platform=True, region="us-east-1"),
        request={"messages": [{"role": "user", "content": "Populate setup"}], "max_tokens": 100},
        operation_id="original-turn",
    )
    assert result["content"] == [] and result["stop_reason"] == "refusal"
    assert result["usage"] == {"input_tokens": 110, "output_tokens": 0}
    assert result["provider_request_id"] == "provider-refusal"
    assert price.await_args.kwargs["raw_usage"] == document["usage"]
    client.invoke_model.assert_called_once()
    assert stream.closed
