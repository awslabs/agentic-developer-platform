"""Smart Endpoint routing at the Bedrock invoke-model chokepoint."""

import asyncio
import json
import time
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from jsonschema import validate

from src.auth.agent_registry import agent_entry_to_token_context
from src.proxy.model_resolver import DEFAULT_MODEL_ALIASES
from src.proxy.service import ProxyService
from src.proxy.smart_endpoint_choice import CHOICE_SCHEMA, TIER_ALIASES
from src.shared.config import get_settings
from src.shared.models.persona_models import ServicePrincipal, ServicePrincipalAlias
from src.shared.models.smart_endpoint import SmartEndpointPreference

BODY = {
    "anthropic_version": "bedrock-2023-05-31",
    "max_tokens": 16,
    "messages": [{"role": "user", "content": [{"type": "text", "text": "Refactor this module and add tests"}]}],
}
REQUESTED_MODEL = "claude-3.5-sonnet"


@pytest.fixture
def von_contract():
    """JSON schemas generated from von-sdk 1.3.7 server/types Pydantic models."""
    contract = json.loads((Path(__file__).parent / "fixtures/von_systemone_1_3_7.json").read_text())
    requirements = Path(__file__).resolve().parents[3] / "smart-gateway/endpoint/requirements.gpu.txt"
    assert contract["package"] in requirements.read_text().splitlines()
    return contract


def von_response(tier):
    return {
        "model": "von-latest",
        "answers": {
            "route": {
                "type": "choice",
                "choice": tier,
                "probabilities": {choice: float(choice == tier) for choice in TIER_ALIASES},
                "confidence": 1.0,
            }
        },
        "usage": {"input_tokens": 16, "output_tokens": 1},
    }


@pytest.mark.parametrize("tier", ["opus", "sonnet", "haiku"])
async def test_enabled_classification_reaches_model_resolver(tier, monkeypatch, db_session_factory, mock_pool_service, token_context, von_contract):
    from src.proxy import service as service_module

    schema_path = Path(__file__).resolve().parents[3] / "smart-gateway/endpoint/eval/choice_schema.json"
    assert CHOICE_SCHEMA == json.loads(schema_path.read_text())

    monkeypatch.setattr(service_module, "get_request_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(service_module, "current_state", AsyncMock(return_value=SimpleNamespace(observed="enabled")))
    monkeypatch.setattr(service_module, "_resolve_caller", AsyncMock(return_value=("human", "jwt", token_context.user_id)))

    def respond(request):
        assert request.url == get_settings().smart_endpoint_von_url
        payload = json.loads(request.content)
        validate(payload, von_contract["request"])
        validate(payload["questions"]["route"], von_contract["choice"])
        assert payload == {
            "state": "Refactor this module and add tests",
            "questions": {"route": CHOICE_SCHEMA},
        }
        response = von_response(tier)
        validate(response, von_contract["response"])
        return httpx.Response(200, json=response)

    async_client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs))

    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    proxy._model_resolver.resolve_model.assert_called_once_with(TIER_ALIASES[tier])
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES[TIER_ALIASES[tier]]


@pytest.fixture
def enabled_classification(monkeypatch, db_session_factory, token_context):
    from src.proxy import service as service_module

    monkeypatch.setattr(service_module, "get_request_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(service_module, "current_state", AsyncMock(return_value=SimpleNamespace(observed="enabled")))
    monkeypatch.setattr(service_module, "_resolve_caller", AsyncMock(return_value=("human", "jwt", token_context.user_id)))
    return service_module


async def test_slow_von_keeps_requested_model_within_total_timeout(monkeypatch, enabled_classification, mock_pool_service, token_context):
    service_module = enabled_classification

    async def slow_response(request):
        await asyncio.sleep(1)
        return httpx.Response(200, json=von_response("opus"))

    async_client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(slow_response), **kwargs))
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    start = time.monotonic()
    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    assert time.monotonic() - start < 0.4
    proxy._model_resolver.resolve_model.assert_called_once_with(REQUESTED_MODEL)
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES[REQUESTED_MODEL]


@pytest.mark.parametrize(
    "response",
    [
        httpx.Response(503),
        httpx.Response(200, json=von_response("unknown")),
        httpx.Response(200, json={"choice": "opus"}),
        httpx.Response(200, json={"answers": {"other": {"choice": "opus"}}}),
        httpx.Response(200, json={"answers": {"route": {}}}),
        httpx.Response(200, text="bad json"),
    ],
)
async def test_von_failure_keeps_requested_model(response, monkeypatch, enabled_classification, mock_pool_service, token_context):
    service_module = enabled_classification
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(lambda request: response), **kwargs)
    )
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    proxy._model_resolver.resolve_model.assert_called_once_with(REQUESTED_MODEL)
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES[REQUESTED_MODEL]


@pytest.mark.parametrize(
    ("observed", "preference_scope", "expected_alias"),
    [
        ("disabled", None, REQUESTED_MODEL),
        ("enabled", "caller_disabled", REQUESTED_MODEL),
        ("enabled", "caller_enabled", "opus5"),
        ("enabled", None, "opus5"),
        ("enabled", "other_org_disabled", "opus5"),
        ("enabled", "other_principal_disabled", "opus5"),
        ("enabled", "other_persona_disabled", "opus5"),
    ],
)
async def test_both_toggles_and_preference_scope(
    observed, preference_scope, expected_alias, monkeypatch, db_session_factory, mock_pool_service, token_context
):
    from src.proxy import service as service_module

    canonical_principal_id = "canonical-user"
    state = AsyncMock(return_value=SimpleNamespace(desired="enabled", observed=observed))
    caller = AsyncMock(return_value=("human", "jwt", canonical_principal_id))
    monkeypatch.setattr(service_module, "get_request_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(service_module, "current_state", state)
    monkeypatch.setattr(service_module, "_resolve_caller", caller)
    if preference_scope is not None:
        preference = SmartEndpointPreference(
            org_id="different-org" if preference_scope == "other_org_disabled" else token_context.org_id,
            principal_kind="human",
            principal_id=token_context.user_id if preference_scope == "other_principal_disabled" else canonical_principal_id,
            persona_key="different-persona" if preference_scope == "other_persona_disabled" else "claude-code",
            enabled=preference_scope == "caller_enabled",
            updated_by=canonical_principal_id,
        )
        async with db_session_factory() as db:
            db.add(preference)
            await db.commit()

    consulted = Mock()

    def respond(request):
        consulted()
        return httpx.Response(200, json=von_response("opus"))

    async_client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs))
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    state.assert_awaited_once()
    if observed == "disabled":
        caller.assert_not_awaited()
    else:
        caller.assert_awaited_once()
    assert consulted.call_count == (0 if expected_alias == REQUESTED_MODEL else 1)
    proxy._model_resolver.resolve_model.assert_called_once_with(expected_alias)
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES[expected_alias]


async def test_preference_read_failure_skips_classification(monkeypatch, enabled_classification, mock_pool_service, token_context):
    service_module = enabled_classification

    def unavailable_factory():
        raise RuntimeError("database unavailable")

    monkeypatch.setattr(service_module, "get_request_session_factory", unavailable_factory)
    client = Mock(side_effect=AssertionError("von must not be consulted"))
    monkeypatch.setattr(service_module.httpx, "AsyncClient", client)
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    client.assert_not_called()
    proxy._model_resolver.resolve_model.assert_called_once_with(REQUESTED_MODEL)


@pytest.mark.parametrize(
    ("registration", "preference_enabled", "expected_alias"),
    [
        ("active", True, "opus5"),
        ("active", False, REQUESTED_MODEL),
        ("unregistered", True, REQUESTED_MODEL),
        ("other_source", True, REQUESTED_MODEL),
        ("other_org", True, REQUESTED_MODEL),
        ("principal_other_org", True, REQUESTED_MODEL),
        ("revoked", True, REQUESTED_MODEL),
        ("suspended", True, REQUESTED_MODEL),
    ],
)
async def test_registered_iam_invocation_uses_canonical_preference(
    registration, preference_enabled, expected_alias, monkeypatch, db_session_factory, mock_pool_service
):
    from src.proxy import service as service_module

    context = agent_entry_to_token_context({"agent_id": "coding-agent", "org_id": "test-org", "team_id": "test-team"})
    assert context.canonical_service_principal_id == context.canonical_alias_source == ""
    canonical_id = "canonical-coding-agent"
    monkeypatch.setattr(service_module, "get_request_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(service_module, "current_state", AsyncMock(return_value=SimpleNamespace(observed="enabled")))
    async with db_session_factory() as db:
        db.add(
            ServicePrincipal(
                canonical_service_principal_id=canonical_id,
                org_id="other-org" if registration in {"other_org", "principal_other_org"} else context.org_id,
                display_name="Coding agent",
                status="suspended" if registration == "suspended" else "active",
                approved_by="test-admin",
            )
        )
        await db.flush()
        if registration != "unregistered":
            db.add(
                ServicePrincipalAlias(
                    canonical_service_principal_id=canonical_id,
                    org_id="other-org" if registration == "other_org" else context.org_id,
                    alias_source="cognito_m2m" if registration == "other_source" else "agent_registry",
                    alias_id=context.user_id,
                    is_active=registration != "revoked",
                    revoked_at=datetime.now(UTC) if registration == "revoked" else None,
                    registered_by="test-admin",
                )
            )
        db.add_all(
            [
                SmartEndpointPreference(
                    org_id=context.org_id,
                    principal_kind="service_account",
                    principal_id=principal_id,
                    persona_key="claude-code",
                    enabled=enabled,
                    updated_by="test-admin",
                )
                for principal_id, enabled in [(canonical_id, preference_enabled), (context.user_id, not preference_enabled)]
            ]
        )
        await db.commit()

    consulted = Mock()

    def respond(request):
        consulted()
        return httpx.Response(200, json=von_response("opus"))

    async_client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs))
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, context)

    assert consulted.call_count == (0 if expected_alias == REQUESTED_MODEL else 1)
    proxy._model_resolver.resolve_model.assert_called_once_with(expected_alias)
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES[expected_alias]
    assert context.canonical_service_principal_id == context.canonical_alias_source == ""
