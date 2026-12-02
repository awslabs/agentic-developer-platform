"""V4 logical input preserves real claims, complete history, budgets and stops."""

# ruff: noqa: F401, F811
import copy
import json
import uuid
from types import SimpleNamespace

import pytest
import rfc8785
from pydantic import ValidationError

from src.agentauth import task_model
from src.agentauth.task_model_input import (
    TASK_MODEL_INPUT_POLICY,
    TASK_MODEL_INPUT_PROBE_BODY,
    TASK_MODEL_INPUT_REQUEST_SHAPE,
    TASK_MODEL_INPUT_REVISION,
    TaskBoardResponsesRequest,
)
from src.agentauth.task_responses_tools_contract import TaskToolsResponsesRequest
from src.agentauth.task_tool_policy import codex_tool_name
from src.agentauth.task_tool_receipts import TaskToolReceipts
from src.agentauth.task_tool_routes import authorize_tool
from src.agentauth.task_turns import TaskTurnStore
from src.tasks.board_tools import runtime_tools
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError, _serialize
from tests.agentauth.test_task_model import _make_model_fixture, execute, model
from tests.agentauth.test_task_responses import responses_fixture, result
from tests.agentauth.test_task_runtime import runtime
from tests.tasks.test_store import NOW, client, store


def extended_fixture(model, monkeypatch):
    responses_fixture(model, monkeypatch)
    binding = {**model.service.readiness.return_value[0], "request_shape_version": TASK_MODEL_INPUT_REQUEST_SHAPE}
    grant = model.repository._get_authority(
        "TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}"
    )
    harness = grant["harness"]
    tool = {
        "permission": "websearch.search",
        "capability": "artifacts.publish",
        "definition": {
            "type": "function",
            "name": codex_tool_name("websearch.search"),
            "description": "Read fixture evidence.",
            "strict": False,
            "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        },
    }
    harness["tools"] = [*runtime_tools(), tool]
    harness["model_input_transport"] = TASK_MODEL_INPUT_POLICY
    harness["policy"]["limits"]["maxTurns"] = 8
    grant["tool_grants"] = [item["permission"] for item in harness["tools"]]
    model.repository._client.put_item(TableName=model.repository.authority_table_name, Item=_serialize(grant))
    task = model.repository.read_task(model.identity.task_id)
    task["tool_grants"] = grant["tool_grants"]
    model.repository._client.put_item(TableName=model.repository.table_name, Item=_serialize(task))
    _make_model_fixture(model, "agent-task-gpt-fixture", binding, harness)
    model.service.readiness.return_value = (binding, *model.service.readiness.return_value[1:])
    model.request = {
        "input": [{"role": "user", "content": "Process every item."}],
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 64,
        "parallel_tool_calls": False,
        "tools": [
            {
                "type": "namespace",
                "name": "mcp__adp",
                "description": "Authorized ADP tools.",
                "tools": [item["definition"] for item in harness["tools"]],
            }
        ],
    }
    policy = {"status": "active", "allowed_personas": ["agent-task-gpt-fixture"], "allowed_tools": grant["tool_grants"]}
    monkeypatch.setattr("src.agentauth.task_service_policy.TaskServicePolicyStore.get", lambda self, **kw: policy)
    monkeypatch.setenv("ADP_TASK_PERSONA_TOOLS", json.dumps({"agent-task-gpt-fixture": grant["tool_grants"]}))
    monkeypatch.setattr("src.agentauth.task_tool_routes.time.time", lambda: NOW.timestamp())
    # Provider context is covered separately below; this fixture substitutes all
    # provider/pricing I/O while keeping real DynamoDB model/tool receipt fences.
    monkeypatch.setattr("src.agentauth.task_model_input.require_context_capacity", lambda *_: None)
    journal = TaskToolReceipts(
        model.repository,
        authorize=lambda identity, name: authorize_tool(model.repository, SimpleNamespace(get=lambda **kw: policy), identity, name),
        catalogue={item["permission"]: item["definition"]["name"] for item in harness["tools"]},
        clock=lambda: NOW,
    )
    return tool, journal


def manifest(request):
    return {"version": 1, "byte_length": len(rfc8785.dumps(request)), "content_sha256": payload_digest(request)}


@pytest.mark.asyncio
async def test_large_logical_input_is_priced_and_dispatched_in_full_once(model, monkeypatch):
    extended_fixture(model, monkeypatch)
    text = "x" * 139067
    model.request["input"][0]["content"] = [{"type": "input_text", "text": text[i : i + 16000]} for i in range(0, len(text), 16000)]
    receipt = await execute(model, responses_request=True, input_transport=manifest(model.request))
    assert receipt["operation_status"] == "confirmed"
    assert model.provider.call_args.kwargs["request"] == model.request
    quoted = json.loads(task_model.quote_request.call_args.args[0])
    assert quoted["input"] == model.request["input"]
    assert model.service.readiness.call_args.kwargs["responses_input_transport"] is True
    assert model.service._read(model.identity.task_id, model.turn_id)["model_input_transport"] == manifest(model.request)
    assert await execute(model, responses_request=True, input_transport=manifest(model.request)) == receipt
    model.provider.assert_awaited_once()


@pytest.mark.asyncio
async def test_seven_reads_keep_all_authenticated_history_and_reject_tampering(model, monkeypatch):
    tool, journal = extended_fixture(model, monkeypatch)
    history = []
    for index in range(8):
        if index:
            model.turn_id = str(uuid.uuid4())
            TaskTurnStore(model.repository, clock=lambda: NOW).commit(
                identity=model.identity, request_id=model.turn_id, expected_transcript_version=index + 1, allow_autonomous=True
            )
        model.request["input"] = [{"role": "user", "content": "Keep all criteria."}, *copy.deepcopy(history)]
        call = {
            "type": "function_call",
            "id": "item_" + str(index),
            "namespace": "mcp__adp",
            "call_id": "call_" + str(index),
            "name": tool["definition"]["name"],
            "arguments": "{}",
        }
        model.provider.return_value["responses_response"] = {**result(), "output": [call]} if index < 7 else result()
        if index == 7:
            assert len(rfc8785.dumps(model.request)) > 139067
            original = copy.deepcopy(model.request)
            for bad in (history[:-2], list(reversed(history)), [{**history[0], "arguments": '{"forged":true}'}, *history[1:]]):
                model.request["input"] = [{"role": "user", "content": "Keep all criteria."}, *bad]
                with pytest.raises((TaskStoreError, ValidationError)):
                    await execute(model, responses_request=True, input_transport=manifest(model.request))
            assert model.provider.await_count == 7
            model.request = original
        receipt = await execute(model, responses_request=True, input_transport=manifest(model.request))
        assert receipt["operation_status"] == "confirmed"
        if index < 7:
            row, created = journal.claim(
                identity=model.identity, turn_id=model.turn_id, call_id=call["call_id"], tool=tool["permission"], arguments={}
            )
            assert created
            content = json.dumps({"finding": index, "evidence": "x" * 20000})
            journal.settle(identity=model.identity, call_id=call["call_id"], owner_token=row["owner_token"], status="confirmed", content=content)
            history.extend(
                [
                    {key: value for key, value in call.items() if key != "id"},
                    {
                        "type": "function_call_output",
                        "call_id": call["call_id"],
                        "output": [{"type": "input_text", "text": "Wall time: 0 seconds\nOutput:"}, {"type": "input_text", "text": content}],
                    },
                ]
            )
    assert model.provider.await_count == 8
    assert model.provider.call_args.kwargs["request"]["input"][1:] == history


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["manifest", "budget", "unknown", "cancel", "context"])
async def test_extended_input_preserves_native_stops_and_unknown_outcome(model, monkeypatch, failure):
    extended_fixture(model, monkeypatch)
    transfer = manifest(model.request)
    if failure == "manifest":
        transfer["content_sha256"] = "0" * 64
    if failure == "budget":
        model.enforcement.check_budget_hierarchy.return_value.allowed = False
    if failure == "unknown":
        model.provider.side_effect = TimeoutError()
    if failure == "cancel":
        task = model.repository.read_task(model.identity.task_id)
        task["state"] = "cancel_requested"
        model.repository._client.put_item(TableName=model.repository.table_name, Item=_serialize(task))
    if failure == "context":

        def refuse(*_):
            raise TaskStoreError("provider context bound")

        monkeypatch.setattr("src.agentauth.task_model_input.require_context_capacity", refuse)
    if failure in {"manifest", "cancel", "context"}:
        with pytest.raises(TaskStoreError):
            await execute(model, responses_request=True, input_transport=transfer)
        model.provider.assert_not_awaited()
        assert model.service._read(model.identity.task_id, model.turn_id) is None
    else:
        first = await execute(model, responses_request=True, input_transport=transfer)
        assert first["operation_status"] == ("unknown" if failure == "unknown" else "rejected")
        assert await execute(model, responses_request=True, input_transport=transfer) == first
        assert model.provider.await_count == (1 if failure == "unknown" else 0)


def test_v4_history_count_is_versioned_and_probe_exceeds_one_frame():
    request = copy.deepcopy(TASK_MODEL_INPUT_PROBE_BODY)
    assert len(json.dumps(request).encode()) > 65536
    assert TASK_MODEL_INPUT_REVISION.endswith("v4")
    request["input"] = [{"role": "user", "content": "bounded"}] * 65
    TaskBoardResponsesRequest.model_validate(request)
    with pytest.raises(ValidationError):
        TaskToolsResponsesRequest.model_validate(request)
    with pytest.raises(ValidationError):
        TaskBoardResponsesRequest.model_validate({**request, "input": request["input"] * 4})


@pytest.mark.parametrize("invalid", [True, 1.0, "1"])
def test_manifest_and_frozen_policy_require_exact_integer_version(invalid):
    from src.agentauth.task_harness import ModelInputTransport
    from src.agentauth.task_runtime_routes import ModelInputManifest

    with pytest.raises(ValidationError):
        ModelInputTransport.model_validate({**TASK_MODEL_INPUT_POLICY, "version": invalid})
    with pytest.raises(ValidationError):
        ModelInputManifest.model_validate({"version": invalid, "byte_length": 12, "content_sha256": "a" * 64})


def test_native_context_fit_uses_complete_history_and_published_bounds(monkeypatch):
    import pricing_policy
    from src.agentauth.task_model_input import require_context_capacity
    from src.budget import pricing_v2_reader
    from src.orchestration.responses_quotes import _request_input_estimate

    body = {"input": [{"role": "user", "content": "é" * 2000}], "max_output_tokens": 128}
    estimate = _request_input_estimate(body) + body["max_output_tokens"]
    snapshot = SimpleNamespace(rates=(), models={"fixture": {"context_tiers": {"default": estimate}}})
    monkeypatch.setattr(pricing_policy, "load_snapshot", lambda: snapshot)
    monkeypatch.setattr(pricing_policy, "canonical_billing_model_id", lambda _: "fixture")
    monkeypatch.setattr(pricing_v2_reader, "cached_rate_state", lambda: SimpleNamespace(rows=()))
    require_context_capacity("fixture", body)
    body["input"].append({"type": "function_call_output", "call_id": "call", "output": "complete history" * 1000})
    with pytest.raises(TaskStoreError, match="context bound"):
        require_context_capacity("fixture", body)
    snapshot.models["fixture"] = {}
    with pytest.raises(TaskStoreError, match="context bound"):
        require_context_capacity("fixture", {"input": [], "max_output_tokens": 1})
