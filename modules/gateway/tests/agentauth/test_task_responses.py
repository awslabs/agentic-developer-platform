"""Responses preserves Task receipts/authority and uses gateway-owned routing."""

# ruff: noqa: F811
import importlib
import json
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from pydantic import ValidationError

from src.agentauth import task_responses as module
from src.agentauth.task_responses_contract import TASK_RESPONSES_REQUEST_SHAPE, TaskResponsesRequest, TaskResponsesResult
from src.agentauth.task_runtime_routes import ModelBody
from src.tasks.records import payload_digest
from src.tasks.store import TaskStoreError
from tests.agentauth.test_task_model import _make_model_fixture, execute, model  # noqa: F401
from tests.agentauth.test_task_runtime import runtime  # noqa: F401
from tests.tasks.test_store import client, store  # noqa: F401


def request():
    return {
        "input": [{"role": "user", "content": [{"type": "input_text", "text": "fixture"}]}],
        "reasoning": {"effort": "medium"},
        "max_output_tokens": 64,
    }


def result():
    return {
        "id": "resp_fixture",
        "status": "completed",
        "output": [
            {
                "id": "msg_fixture",
                "type": "message",
                "role": "assistant",
                "status": "completed",
                "content": [{"type": "output_text", "text": "fixture", "annotations": []}],
            }
        ],
        "usage": {
            "input_tokens": 20,
            "output_tokens": 10,
            "input_tokens_details": {"cached_tokens": 4},
            "output_tokens_details": {"reasoning_tokens": 2},
        },
    }


def test_route_roundtrip_preserves_exact_digest_without_messages_fields():
    uid = "00000000-0000-4000-8000-000000000001"
    body = {
        "schema_version": "1.0",
        "attempt": {"run": {"task_id": "tsk_" + uid, "invocation_id": uid, "generation": 1}, "runtime_attempt_id": uid},
        "turn_id": uid,
        "request_digest": payload_digest(request()),
        "responses_request": request(),
    }
    parsed = ModelBody.model_validate(body)
    assert parsed.invocation() == request()
    assert payload_digest(parsed.invocation()) == body["request_digest"]
    for extra in ({"max_tokens": 64}, {"system": "override"}, {"messages": [{"role": "user", "content": [{"type": "text", "text": "ambiguous"}]}]}):
        with pytest.raises(ValidationError):
            ModelBody.model_validate({**body, **extra})


@pytest.mark.parametrize(
    "override",
    [
        {"model": "override"},
        {"endpoint": "https://example.invalid"},
        {"store": True},
        {"previous_response_id": "foreign"},
        {"tools": []},
        {"input": [{"type": "function_call", "name": "shell"}]},
        {"max_output_tokens": True},
    ],
)
def test_responses_contract_rejects_unsupported_authority_and_history(override):
    with pytest.raises(ValidationError):
        TaskResponsesRequest.model_validate({**request(), **override})


def test_responses_usage_is_inclusive_and_reasoning_is_bounded():
    assert TaskResponsesResult.model_validate(result()).usage.input_tokens == 20
    for usage in (
        {"input_tokens": 20, "output_tokens": 10, "input_tokens_details": {"cached_tokens": 21}},
        {"input_tokens": 20, "output_tokens": 10, "output_tokens_details": {"reasoning_tokens": 11}},
    ):
        with pytest.raises(ValidationError):
            TaskResponsesResult.model_validate({**result(), "usage": usage})


def responses_fixture(model, monkeypatch):
    binding = {
        **model.service.readiness.return_value[0],
        "transport": "openai_responses",
        "model_id": "openai.gpt-6-astra",
        "request_shape_version": TASK_RESPONSES_REQUEST_SHAPE,
    }
    # No production persona is enabled by this fixture. Real admission still
    # requires the authoritative registry and distinct invocability evidence.
    import hashlib
    from datetime import datetime
    from pathlib import Path

    import rfc8785

    golden = Path(__file__).resolve().parents[4] / "docs/task-api/contracts/v1/fixtures/valid/bootstrap-codex-response.json"
    harness = json.loads(golden.read_text())["harness"]
    definition = json.loads(harness["snapshot"]["definition"])
    definition.update(key="gpt-fixture", effort="medium")
    raw = rfc8785.dumps(definition).decode()
    digest = hashlib.sha256(raw.encode()).hexdigest()
    harness["snapshot"].update(definition=raw, digest=digest)
    grant = model.repository._get_authority(
        "TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}"
    )
    harness["policy"].update(
        personaKey="gpt-fixture",
        personaDigest=digest,
        canonicalModel=binding["model_id"],
        allowedEfforts=["medium"],
        deadlineMs=int(datetime.fromisoformat(grant["limits"]["deadline_at"].replace("Z", "+00:00")).timestamp() * 1000),
    )
    _make_model_fixture(model, "agent-task-gpt-fixture", binding, harness)
    # The harness captures this registry function on import. Load its normal
    # binding before replacing the model-service lookup, or a later Task test
    # can retain this fixture's persona-only lambda after monkeypatch teardown.
    importlib.import_module("src.agentauth.task_harness")
    monkeypatch.setattr(
        "src.admin.persona_models.catalogue.persona_compatibility_class", lambda persona: "codex-sdk" if persona == "agent-task-gpt-fixture" else None
    )
    model.service.readiness.return_value = (binding, *model.service.readiness.return_value[1:])
    model.request = request()
    model.provider.return_value.update(content=[], stop_reason="completed", responses_response=result(), usage=result()["usage"])


@pytest.mark.asyncio
async def test_messages_grant_cannot_dispatch_responses(model):
    model.request = request()
    with pytest.raises(TaskStoreError, match="transport does not match grant"):
        await execute(model, responses_request=True)
    model.provider.assert_not_awaited()
    model.enforcement.check_budget_hierarchy.assert_not_awaited()


@pytest.mark.asyncio
async def test_responses_receipt_settles_once_and_replays_without_provider(model, monkeypatch):
    from src.agentauth import task_model

    responses_fixture(model, monkeypatch)
    receipt = await execute(model, responses_request=True)
    assert receipt["operation_status"] == "confirmed" and receipt["reservation_status"] == "settled"
    assert receipt["responses_response"] == result()
    assert task_model.quote_request.call_args.args[1] == "/openai/v1/responses"
    assert await execute(model, responses_request=True) == receipt
    model.provider.assert_awaited_once()
    model.enforcement.reconcile_reservation.assert_awaited_once()


@pytest.mark.asyncio
async def test_responses_unknown_handoff_keeps_hold_and_forbids_replay(model, monkeypatch):
    responses_fixture(model, monkeypatch)
    model.provider.side_effect = TimeoutError()
    receipt = await execute(model, responses_request=True)
    assert receipt["operation_status"] == "unknown"
    assert await execute(model, responses_request=True) == receipt
    model.provider.assert_awaited_once()
    model.enforcement.reconcile_reservation.assert_not_awaited()


@pytest.mark.asyncio
async def test_responses_budget_denial_has_no_provider_effect(model, monkeypatch):
    responses_fixture(model, monkeypatch)
    model.enforcement.check_budget_hierarchy.return_value.allowed = False
    receipt = await execute(model, responses_request=True)
    assert receipt["error_code"] == "budget_exceeded"
    model.provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_responses_requires_codex_class_before_reserving(model, monkeypatch):
    responses_fixture(model, monkeypatch)
    monkeypatch.setattr("src.admin.persona_models.catalogue.persona_compatibility_class", lambda _: "claude-agent-sdk")
    with pytest.raises(TaskStoreError, match="admitted Codex persona"):
        await execute(model, responses_request=True)
    model.provider.assert_not_awaited()
    model.enforcement.check_budget_hierarchy.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("bad", [None, "usage", "status", "tool", "request_id", "oversize"])
async def test_actual_responses_transport_signs_bound_model_and_validates_provider(monkeypatch, bad):
    from src.proxy.mantle_service import MantlePassthroughService

    signed = []

    class Auth:
        def sign(self, method, url, body):
            signed.append((method, url, body))
            return {"Authorization": "fixture-signature"}

    service = MantlePassthroughService(Auth(), "https://bedrock-runtime.us-east-1.amazonaws.com", inference_profile_prefix="us")
    monkeypatch.setattr("src.proxy.routes.get_mantle_service", lambda: service)
    calls = []

    def provider(incoming):
        calls.append(incoming)
        assert incoming.content == signed[-1][2]
        assert json.loads(incoming.content)["model"] == "us.openai.gpt-6-astra"
        assert json.loads(incoming.content)["store"] is False
        response = result()
        if bad == "usage":
            response["usage"]["output_tokens"] = 65
        if bad == "status":
            response["status"] = "incomplete"
        if bad == "tool":
            response["output"] = [{"type": "function_call", "name": "view_image"}]
        if bad == "oversize":
            response["output"][0]["content"][0]["text"] = "x" * 65536
        return httpx.Response(200, json=response, headers={} if bad == "request_id" else {"x-amzn-requestid": "provider-fixture"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: client)
    price = AsyncMock(return_value=object())
    monkeypatch.setattr(module, "price_completed_usage", price)
    invocation = dict(
        db=object(),
        identity=SimpleNamespace(tenant="fixture-tenant", canonical_principal="fixture-principal"),
        binding={"model_id": "openai.gpt-6-astra", "request_shape_version": TASK_RESPONSES_REQUEST_SHAPE},
        target=SimpleNamespace(is_platform=True, region="us-east-1"),
        request=request(),
        operation_id="fixture-op",
    )
    if bad:
        with pytest.raises((TaskStoreError, ValidationError)):
            await module.invoke_task_responses(**invocation)
        price.assert_not_awaited()
    else:
        actual = await module.invoke_task_responses(**invocation)
        assert actual["responses_response"] == result()
        assert actual["provider_request_id"] == "provider-fixture"
        assert price.call_args.kwargs["api_format"] == "openai"
        assert price.call_args.kwargs["evidence"].forwarded_model_id == "us.openai.gpt-6-astra"
    assert len(calls) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("tier,confidence", [("default", "verified"), ("auto", "estimated")])
@pytest.mark.parametrize("truncated", [False, True])
async def test_responses_aws_default_contract_reaches_native_task_settlement(model, monkeypatch, tier, confidence, truncated):
    from dataclasses import replace

    from pricing_policy import build_pricing_decision, load_snapshot, normalize_usage, verify_pricing_decision
    from src.proxy.mantle_service import MantlePassthroughService

    responses_fixture(model, monkeypatch)
    binding = {**model.service.readiness.return_value[0], "model_id": "openai.gpt-6-sol"}
    grant = model.repository._get_authority(
        "TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}"
    )
    harness = grant["harness"]
    harness["policy"]["canonicalModel"] = binding["model_id"]
    _make_model_fixture(model, "agent-task-gpt-fixture", binding, harness)
    context, target = model.service.readiness.return_value[1:]
    target.is_platform = True
    model.service.readiness.return_value = binding, context, target
    service = MantlePassthroughService(
        SimpleNamespace(sign=lambda *args: {}), "https://bedrock-runtime.us-east-1.amazonaws.com", inference_profile_prefix="us"
    )
    monkeypatch.setattr("src.proxy.routes.get_mantle_service", lambda: service)
    sent = []
    provider_responses = []

    def provider(incoming):
        sent.append(incoming)
        assert incoming.url.path == "/openai/v1/responses"
        assert json.loads(incoming.content)["model"] == "us.openai.gpt-6-sol"
        response = {**result(), "service_tier": tier}
        response["usage"]["input_tokens_details"]["cache_write_tokens"] = 0
        if truncated:
            response.update(
                status="incomplete",
                incomplete_details={"reason": "max_output_tokens"},
                output=[
                    {"type": "reasoning", "encrypted_content": "private-discarded-reasoning"},
                    {"type": "function_call", "name": "write_file", "arguments": '{"content":"partial'},
                ],
            )
            response["usage"]["output_tokens"] = request()["max_output_tokens"]
        provider_responses.append(response)
        return httpx.Response(200, json=response, headers={"x-amzn-requestid": "aws-response-fixture"})

    client = httpx.AsyncClient(transport=httpx.MockTransport(provider))
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kwargs: client)

    async def published_price(**kwargs):
        # Substitute only the rate source, keeping real HTTP parsing, usage
        # normalization, route capture, pricing and TaskModel accounting paths.
        snapshot = load_snapshot()
        rows = tuple(replace(row, verified_at="2026-11-14T17:30:00+00:00") for row in snapshot.rows_for_model("openai.gpt-6-sol"))
        return build_pricing_decision(
            request_id=kwargs["request_id"],
            org_id=kwargs["org_id"],
            usage=normalize_usage(kwargs["raw_usage"], api_format=kwargs["api_format"]),
            evidence=kwargs["evidence"],
            rows=rows,
            snapshot=snapshot,
            generation_id=1,
            pointer_revision=1,
        )

    monkeypatch.setattr(module, "price_completed_usage", published_price)
    model.service.provider = None
    first = await execute(model, responses_request=True)
    stored = model.service._read(model.identity.task_id, model.turn_id)
    assert stored["pricing_decision"]["confidence"] == confidence
    assert stored["pricing_decision"]["routing"]["served_service_tier_raw"] == tier
    if truncated:
        assert first["stop_reason"] == "max_output_tokens"
        assert first["responses_response"]["status"] == "incomplete"
        assert first["responses_response"]["output"] == []
        assert stored["discarded_response_sha256"] == payload_digest(provider_responses[0])
        assert "private-discarded" not in json.dumps(stored)
        assert "write_file" not in json.dumps(first)
    if confidence == "verified":
        assert first["reservation_status"] == "settled" and stored["usage_logged"] is True
        actual_cost = verify_pricing_decision(stored["pricing_decision"], request_id=model.turn_id, org_id=model.identity.tenant)
        assert actual_cost > Decimal("0.000146") if truncated else actual_cost == Decimal("0.000146")
        model.service.usage_writer.assert_awaited_once()
        model.service.event_writer.assert_awaited_once()
        model.service.budget.verify_settlement.assert_awaited_once()
    else:
        assert first["reservation_status"] == "reserved" and not stored.get("usage_logged")
        model.service.usage_writer.assert_not_awaited()
        model.service.event_writer.assert_not_awaited()
        model.enforcement.reconcile_reservation.assert_not_awaited()
    assert await execute(model, responses_request=True) == first
    assert len(sent) == 1


@pytest.mark.asyncio
async def test_destination_failure_never_falls_back_to_platform(monkeypatch):
    monkeypatch.setattr("src.proxy.routes.get_mantle_service", lambda: object())
    assume = AsyncMock(side_effect=RuntimeError("fixture destination unavailable"))
    monkeypatch.setattr(module.bedrock_destination_signer, "get_credentials", assume)
    sent = []
    monkeypatch.setattr(module.httpx, "AsyncClient", lambda **kw: sent.append(kw))
    with pytest.raises(RuntimeError, match="fixture destination unavailable"):
        await module.invoke_task_responses(
            object(),
            identity=SimpleNamespace(tenant="tenant", canonical_principal="service-principal"),
            binding={"model_id": "openai.gpt-6-astra", "request_shape_version": TASK_RESPONSES_REQUEST_SHAPE},
            target=SimpleNamespace(is_platform=False),
            request=request(),
            operation_id="fixture-op",
        )
    assert sent == []
    assert assume.call_args.kwargs["user_id"] == "service-principal"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "endpoint",
    [
        "https://bedrock-runtime.eu-west-1.amazonaws.com/openai/v1/responses",
        "https://example.invalid/openai/v1/responses",
        "https://bedrock-runtime.us-east-1.amazonaws.com/openai/v1/responses?override=1",
    ],
)
async def test_destination_must_match_admitted_region_and_aws_endpoint(monkeypatch, endpoint):
    service = SimpleNamespace(_routed_request=lambda _: SimpleNamespace(upstream_url=endpoint))
    monkeypatch.setattr("src.proxy.routes.get_mantle_service", lambda: service)
    with pytest.raises(TaskStoreError, match="destination differs from admitted evidence"):
        await module.invoke_task_responses(
            object(),
            identity=SimpleNamespace(tenant="tenant", canonical_principal="service-principal"),
            binding={"model_id": "openai.gpt-6-astra", "request_shape_version": TASK_RESPONSES_REQUEST_SHAPE},
            target=SimpleNamespace(is_platform=True, region="us-east-1"),
            request=request(),
            operation_id="fixture-op",
        )


def test_inline_reasoning_contract_preserves_ciphertext_and_assistant_phase():
    reasoning = {"type": "reasoning", "encrypted_content": "fixture-opaque-bytes", "summary": []}
    invocation = request()
    invocation["input"] = [reasoning, {"type": "message", "role": "assistant", "phase": "final_answer", "content": "fixture"}]
    assert TaskResponsesRequest.model_validate(invocation).model_dump(exclude_none=True, exclude_unset=True) == invocation
    for invalid in ({**reasoning, "id": "foreign"}, {**reasoning, "content": "plaintext"}, {**reasoning, "encrypted_content": ""}):
        with pytest.raises(ValidationError):
            TaskResponsesRequest.model_validate({**request(), "input": [invalid]})
    response = result()
    response["output"].insert(0, {**reasoning, "id": "rs_fixture"})
    assert TaskResponsesResult.model_validate(response).model_dump(exclude_none=True) == response


@pytest.mark.asyncio
@pytest.mark.parametrize("violation", ["missing", "effort", "deadline"])
async def test_responses_enforces_frozen_persona_before_budget_or_provider(model, monkeypatch, violation):
    from tests.tasks.test_store import NOW

    responses_fixture(model, monkeypatch)
    grant = model.repository._get_authority(
        "TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}"
    )
    if violation == "effort":
        model.request["reasoning"]["effort"] = "high"
    else:
        frozen = grant["harness"] if violation == "deadline" else {}
        if violation == "deadline":
            frozen["policy"]["deadlineMs"] = int(NOW.timestamp() * 1000) - 1
        _make_model_fixture(model, "agent-task-gpt-fixture", grant["model_binding"], frozen)
    with pytest.raises(TaskStoreError, match="harness binding|effort is not admitted|deadline expired"):
        await execute(model, responses_request=True)
    model.enforcement.check_budget_hierarchy.assert_not_awaited()
    model.provider.assert_not_awaited()
    assert model.service._read(model.identity.task_id, model.turn_id) is None


@pytest.mark.asyncio
async def test_codex_autonomous_turn_is_real_and_stops_at_frozen_budget(model, monkeypatch):
    import uuid

    from src.agentauth.task_turns import TaskTurnStore
    from tests.tasks.test_store import NOW

    responses_fixture(model, monkeypatch)
    await execute(model, responses_request=True)
    turns = TaskTurnStore(model.repository, clock=lambda: NOW)
    second = str(uuid.uuid4())
    receipt = turns.commit(identity=model.identity, request_id=second, expected_transcript_version=2, allow_autonomous=True)
    assert receipt["turn"]["turn_number"] == 2
    model.turn_id = second
    await execute(model, responses_request=True)
    assert model.provider.await_count == 2
    grant = model.repository._get_authority(
        "TENANT#" + model.identity.tenant, f"TASK_RUN#{model.identity.invocation_id}#GEN#{model.identity.generation:010d}"
    )
    grant["harness"]["policy"]["limits"]["maxTurns"] = 2
    _make_model_fixture(model, "agent-task-gpt-fixture", grant["model_binding"], grant["harness"])
    with pytest.raises(TaskStoreError, match="persona turn budget"):
        turns.commit(identity=model.identity, request_id=str(uuid.uuid4()), expected_transcript_version=3, allow_autonomous=True)
    assert len(turns.list_turns(model.identity.task_id)) == 2
    assert model.provider.await_count == 2


@pytest.mark.asyncio
async def test_tool_profile_checks_frozen_namespace_before_model_claim(model, monkeypatch):
    from src.agentauth.task_model_binding import TASK_RESPONSES_TOOLS_REQUEST_SHAPE
    from src.agentauth.task_tool_policy import codex_tool_name
    from src.tasks.store import _serialize

    responses_fixture(model, monkeypatch)
    repo, identity = model.repository, model.identity
    grant = repo._get_authority("TENANT#" + identity.tenant, f"TASK_RUN#{identity.invocation_id}#GEN#{identity.generation:010d}")
    binding = {**grant["model_binding"], "request_shape_version": TASK_RESPONSES_TOOLS_REQUEST_SHAPE}
    definition = {
        "type": "function",
        "name": codex_tool_name("repository.read_change"),
        "description": "Read bound change.",
        "parameters": {"type": "object", "properties": {}, "additionalProperties": False},
        "strict": False,
    }
    harness = grant["harness"]
    harness["tools"] = [{"permission": "repository.read_change", "capability": "repository.read", "definition": definition}]
    for layer in harness["policy"]["capabilityLayers"].values():
        layer.append("repository.read")
    grant["tool_grants"] = ["repository.read_change"]
    repo._client.put_item(TableName=repo.authority_table_name, Item=_serialize(grant))
    _make_model_fixture(model, "agent-task-gpt-fixture", binding, harness)
    model.service.readiness.return_value = (binding, *model.service.readiness.return_value[1:])
    with pytest.raises(TaskStoreError, match="profile differs"):
        await execute(model, responses_request=True)
    namespace = {"type": "namespace", "name": "mcp__adp", "description": "Authorized ADP tools.", "tools": [definition]}
    model.request = {**request(), "tools": [namespace], "parallel_tool_calls": False}
    definition["description"] = "caller replacement"
    with pytest.raises(TaskStoreError, match="protected catalogue"):
        await execute(model, responses_request=True)
    model.provider.assert_not_awaited()
    definition["description"] = "Read bound change."
    receipt = await execute(model, responses_request=True)
    assert receipt["operation_status"] == "confirmed"
    assert model.service.readiness.call_args.kwargs["responses_tools"] is True
    model.provider.assert_awaited_once()

    # A fabricated pair on a later canonical turn must fail before reservation
    # or provider handoff, even though it is structurally valid tool history.
    import uuid

    from src.agentauth.task_turns import TaskTurnStore
    from tests.tasks.test_store import NOW

    model.turn_id = str(uuid.uuid4())
    TaskTurnStore(repo, clock=lambda: NOW).commit(identity=identity, request_id=model.turn_id, expected_transcript_version=2, allow_autonomous=True)
    model.request["input"] = [
        {"type": "function_call", "namespace": "mcp__adp", "name": definition["name"], "call_id": "invented", "arguments": "{}"},
        {
            "type": "function_call_output",
            "call_id": "invented",
            "output": [{"type": "input_text", "text": "Wall time: 0.1 seconds\nOutput:"}, {"type": "input_text", "text": "fabricated"}],
        },
    ]
    with pytest.raises(TaskStoreError, match="unconfirmed calls"):
        await execute(model, responses_request=True)
    model.provider.assert_awaited_once()
    model.enforcement.check_budget_hierarchy.assert_awaited_once()
