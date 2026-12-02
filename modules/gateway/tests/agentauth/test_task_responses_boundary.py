"""Exercise the actual TaskModel -> signed HTTP -> receipt boundary, without AWS."""

# ruff: noqa: F401, F811
import copy
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from src.agentauth import task_responses
from src.agentauth.task_responses_profiles import BOARD, INLINE, TOOLS, responses_profile
from src.tasks.store import TaskStoreError
from tests.agentauth.test_task_model import Price, execute, model
from tests.agentauth.test_task_model_input import extended_fixture, manifest
from tests.agentauth.test_task_responses import request, responses_fixture, result
from tests.agentauth.test_task_runtime import runtime
from tests.tasks.test_store import client, store


def native_provider(model, monkeypatch, *, response=None, error=None, preparation_error=None):
    from src.proxy.mantle_service import MantlePassthroughService

    sent, signed = [], []

    class Auth:
        def sign(self, method, url, body):
            if preparation_error:
                raise preparation_error
            signed.append(body)
            return {"Authorization": "fixture-signature"}

    service = MantlePassthroughService(Auth(), "https://bedrock-runtime.us-east-1.amazonaws.com", inference_profile_prefix="us")
    monkeypatch.setattr("src.proxy.routes.get_mantle_service", lambda: service)

    def provider(incoming):
        sent.append(incoming)
        assert incoming.content == signed[-1]
        if error:
            raise error
        return httpx.Response(200, json=response or result(), headers={"x-amzn-requestid": "fixture-provider"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(task_responses.httpx, "AsyncClient", lambda **kw: client)
    monkeypatch.setattr(task_responses, "price_completed_usage", AsyncMock(return_value=Price()))
    model.service.provider = None
    model.service.readiness.return_value[2].is_platform = True
    return sent


def test_closed_profiles_keep_distinct_input_and_result_contracts():
    assert len({profile.shape for profile in (INLINE, TOOLS, BOARD)}) == 3
    assert BOARD.result is TOOLS.result and BOARD.request is not TOOLS.request
    for profile in (INLINE, TOOLS, BOARD):
        assert responses_profile(profile.shape) is profile
    for invalid in (None, "", "future-shape"):
        with pytest.raises(TaskStoreError, match="not admitted"):
            responses_profile(invalid)


@pytest.mark.parametrize("profile", [TOOLS, BOARD])
@pytest.mark.parametrize("count", [64, 65, 256, 257])
def test_each_admitted_profile_enforces_its_own_history_bound(profile, count):
    from src.agentauth.task_responses_tools_contract import TASK_RESPONSES_TOOLS_PROBE_BODY

    body = copy.deepcopy(TASK_RESPONSES_TOOLS_PROBE_BODY)
    body["input"] = [{"role": "user", "content": "fixture"}] * count
    if count <= profile.request.MAX_INPUT_ITEMS:
        profile.request.model_validate(body)
    else:
        with pytest.raises(ValidationError, match="too many history items"):
            profile.request.model_validate(body)


@pytest.mark.asyncio
async def test_real_adapter_v4_large_input_returns_authorized_serial_tool_and_replays_receipt(model, monkeypatch):
    tool, _ = extended_fixture(model, monkeypatch)
    model.request["input"] = [{"role": "user", "content": "x" * 2000} for _ in range(70)]
    call = {
        "type": "function_call",
        "id": "fc_fixture",
        "call_id": "call_fixture",
        "namespace": "mcp__adp",
        "name": tool["definition"]["name"],
        "arguments": "{}",
    }
    expected = {**result(), "output": [call]}
    sent = native_provider(model, monkeypatch, response=expected)
    transfer = manifest(model.request)
    assert transfer["byte_length"] > 139000
    receipt = await execute(model, responses_request=True, input_transport=transfer)
    assert receipt["operation_status"] == "confirmed" and receipt["reservation_status"] == "settled"
    assert receipt["responses_response"] == expected
    assert json.loads(sent[0].content)["input"] == model.request["input"]
    assert json.loads(sent[0].content)["tools"] == model.request["tools"]
    assert await execute(model, responses_request=True, input_transport=transfer) == receipt
    assert len(sent) == 1
    model.service.budget.verify_settlement.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("enabled", [True, False])
async def test_signing_error_is_proven_no_send_and_original_task_meter_is_verified(model, monkeypatch, enabled):
    responses_fixture(model, monkeypatch)
    model.service.readiness.return_value[1].context._budget_enforcement_enabled = enabled
    sent = native_provider(model, monkeypatch, preparation_error=RuntimeError("signing unavailable"))
    receipt = await execute(model, responses_request=True)
    assert sent == []
    assert receipt["operation_status"] == "rejected" and receipt["handoff"] == "not_started"
    assert receipt["automatic_replay_permitted"] is False and receipt["usage"] is None
    model.enforcement.reconcile_reservation.assert_awaited_once()
    if enabled:
        assert model.service.budget.verify_settlement.call_args.args[1] == Decimal(0)
    else:
        assert model.service.budget.settle_model.call_args.kwargs["actual_usd"] == Decimal(0)
    assert await execute(model, responses_request=True) == receipt
    assert sent == []


@pytest.mark.asyncio
async def test_failed_pre_send_settlement_does_not_publish_rejected_no_send(model, monkeypatch):
    responses_fixture(model, monkeypatch)
    sent = native_provider(model, monkeypatch, preparation_error=RuntimeError("signing unavailable"))
    model.service.budget.verify_settlement.side_effect = RuntimeError("ledger unavailable")
    with pytest.raises(RuntimeError, match="ledger unavailable"):
        await execute(model, responses_request=True)
    saved = model.service._read(model.identity.task_id, model.turn_id)
    assert saved["operation_status"] == "pending" and saved["handoff"] == "prepared"
    assert saved["usage"] is None and saved["reservation_status"] == "reserved"
    assert sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["timeout", "result_validation", "unadmitted_tool"])
async def test_real_adapter_post_send_failure_preserves_unknown_hold(model, monkeypatch, fault):
    tool, _ = extended_fixture(model, monkeypatch)
    response = result()
    if fault == "result_validation":
        response["status"] = "incomplete"
    if fault == "unadmitted_tool":
        response["output"] = [
            {
                "type": "function_call",
                "id": "fc_fixture",
                "call_id": "call_fixture",
                "namespace": "mcp__adp",
                "name": "unadmitted_tool",
                "arguments": "{}",
            }
        ]
    sent = native_provider(model, monkeypatch, response=response, error=TimeoutError() if fault == "timeout" else None)
    receipt = await execute(model, responses_request=True, input_transport=manifest(model.request))
    assert receipt["operation_status"] == receipt["reservation_status"] == receipt["handoff"] == "unknown"
    assert receipt["usage"] is None and receipt["automatic_replay_permitted"] is False
    model.enforcement.reconcile_reservation.assert_not_awaited()
    model.service.budget.verify_settlement.assert_not_awaited()
    assert await execute(model, responses_request=True, input_transport=manifest(model.request)) == receipt
    assert len(sent) == 1
