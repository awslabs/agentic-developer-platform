"""Smart Endpoint routing for Bedrock and Anthropic Messages callers."""

import asyncio
import json
import time
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from jsonschema import validate

from src.auth.agent_registry import agent_entry_to_token_context
from src.proxy.model_resolver import DEFAULT_MODEL_ALIASES, ModelResolver
from src.proxy.schemas import AnthropicMessagesRequest
from src.proxy.service import (
    ADAPTIVE_THINKING_MODEL_IDS,
    ProxyService,
    drop_incompatible_legacy_thinking,
    strip_system_reminders,
)
from src.proxy.smart_endpoint_choice import CHOICE_SCHEMA, TIER_ALIASES
from src.shared.config import get_settings
from src.shared.exceptions import ModelNotAllowedError
from src.shared.models.persona_models import ServicePrincipal, ServicePrincipalAlias
from src.shared.models.smart_endpoint import SmartEndpointPreference

BODY = {
    "anthropic_version": "bedrock-2023-05-31",
    "max_tokens": 16,
    "messages": [{"role": "user", "content": [{"type": "text", "text": "Refactor this module and add tests"}]}],
}
REQUESTED_MODEL = "claude-3.5-sonnet"


@pytest.fixture(params=["bedrock", "anthropic", "anthropic_stream"])
def invoke_api(request):
    async def invoke(proxy, model, body, context):
        if request.param == "bedrock":
            dispatch = AsyncMock(return_value={"content": []})
            proxy._invoke_bedrock_response = dispatch
            await proxy.invoke_model(model, body, context)
        else:
            stream = request.param == "anthropic_stream"
            dispatch = Mock() if stream else AsyncMock()
            setattr(proxy, "_stream_anthropic_response" if stream else "_invoke_anthropic_response", dispatch)
            message = AnthropicMessagesRequest.model_validate({**body, "model": model, "stream": stream})
            original = message.model_dump(mode="json")
            await proxy.messages(message, context)
            assert message.model_dump(mode="json") == original
            assert dispatch.call_args.args[2] == model
        assert dispatch.call_args.args[-1] is context
        return dispatch.call_args

    return invoke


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
async def test_enabled_classification_reaches_model_resolver(
    tier, monkeypatch, db_session_factory, mock_pool_service, token_context, von_contract, invoke_api
):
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
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    dispatched = await invoke_api(proxy, REQUESTED_MODEL, BODY, token_context)

    proxy._model_resolver.resolve_model.assert_called_once_with(TIER_ALIASES[tier])
    assert dispatched.args[1] == DEFAULT_MODEL_ALIASES[TIER_ALIASES[tier]]


@pytest.fixture
def enabled_classification(monkeypatch, db_session_factory, token_context):
    from src.proxy import service as service_module

    monkeypatch.setattr(service_module, "get_request_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(service_module, "current_state", AsyncMock(return_value=SimpleNamespace(observed="enabled")))
    monkeypatch.setattr(service_module, "_resolve_caller", AsyncMock(return_value=("human", "jwt", token_context.user_id)))
    return service_module


@pytest.mark.parametrize("admission_delay", [0, 0.5])
async def test_slow_von_keeps_requested_model_within_total_timeout(
    admission_delay, monkeypatch, enabled_classification, mock_pool_service, token_context
):
    service_module = enabled_classification
    # Decoupled from the production default (0.5, tuned for real traffic
    # latency -- see test_von_timeout_budget_covers_measured_real_traffic_latency)
    # so this test's own margin stays meaningful regardless of future tuning.
    monkeypatch.setenv("BG_SMART_ENDPOINT_VON_TIMEOUT_SECONDS", "0.1")

    async def admitted_state(db):
        await asyncio.sleep(admission_delay)
        return SimpleNamespace(observed="enabled")

    monkeypatch.setattr(service_module, "current_state", AsyncMock(side_effect=admitted_state))
    transport_cancelled = asyncio.Event()
    classification_durations = []

    async def slow_response(request):
        try:
            await asyncio.sleep(1)
        except asyncio.CancelledError:
            transport_cancelled.set()
            raise
        return httpx.Response(200, json=von_response("opus"))

    async_client = httpx.AsyncClient

    @asynccontextmanager
    async def timed_client(**kwargs):
        assert kwargs["timeout"] == 0.1
        start = time.monotonic()
        try:
            async with async_client(transport=httpx.MockTransport(slow_response), **kwargs) as client:
                yield client
        finally:
            classification_durations.append(time.monotonic() - start)

    monkeypatch.setattr(service_module.httpx, "AsyncClient", timed_client)
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    await proxy.invoke_model(REQUESTED_MODEL, BODY, token_context)

    assert len(classification_durations) == 1
    assert classification_durations[0] < 0.4
    assert transport_cancelled.is_set()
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
async def test_von_failure_keeps_requested_model(response, monkeypatch, enabled_classification, mock_pool_service, token_context, invoke_api):
    service_module = enabled_classification
    async_client = httpx.AsyncClient
    monkeypatch.setattr(
        service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(lambda request: response), **kwargs)
    )
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    dispatched = await invoke_api(proxy, REQUESTED_MODEL, BODY, token_context)

    proxy._model_resolver.resolve_model.assert_called_once_with(REQUESTED_MODEL)
    assert dispatched.args[1] == DEFAULT_MODEL_ALIASES[REQUESTED_MODEL]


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
    observed, preference_scope, expected_alias, monkeypatch, db_session_factory, mock_pool_service, token_context, invoke_api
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
    proxy._model_resolver.resolve_model = Mock(wraps=proxy._model_resolver.resolve_model)

    dispatched = await invoke_api(proxy, REQUESTED_MODEL, BODY, token_context)

    state.assert_awaited_once()
    if observed == "disabled":
        caller.assert_not_awaited()
    else:
        caller.assert_awaited_once()
    assert consulted.call_count == (0 if expected_alias == REQUESTED_MODEL else 1)
    proxy._model_resolver.resolve_model.assert_called_once_with(expected_alias)
    assert dispatched.args[1] == DEFAULT_MODEL_ALIASES[expected_alias]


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


def test_von_timeout_budget_covers_measured_real_traffic_latency():
    """#9710-latency: 0.15 was set against a toy payload and missed on every
    real request (von's own fp32 forward pass alone measured ~156ms against
    the real criteria text and a realistic task description). 0.5 is the
    value verified live, alongside the fp16 autocast fix, to classify every
    call in a real Claude Code session with zero fallbacks.
    """
    assert get_settings().smart_endpoint_von_timeout_seconds == 0.5


HAIKU_BEDROCK_ID = DEFAULT_MODEL_ALIASES["claude-haiku-4-5"]
SONNET5_BEDROCK_ID = DEFAULT_MODEL_ALIASES["sonnet5"]
LEGACY_THINKING_BODY = {
    **BODY,
    "thinking": {"type": "enabled", "budget_tokens": 1024},
}


class TestDropIncompatibleLegacyThinking:
    """Unit coverage for the pure helper, independent of the classification wiring above."""

    def test_adaptive_model_drops_legacy_enabled_thinking(self):
        patched = drop_incompatible_legacy_thinking(LEGACY_THINKING_BODY, SONNET5_BEDROCK_ID)
        assert "thinking" not in patched
        # Original body is untouched -- callers elsewhere must not see it mutated.
        assert LEGACY_THINKING_BODY["thinking"]["type"] == "enabled"

    @pytest.mark.parametrize("model_id", sorted(ADAPTIVE_THINKING_MODEL_IDS))
    def test_drops_for_every_adaptive_thinking_model(self, model_id):
        assert "thinking" not in drop_incompatible_legacy_thinking(LEGACY_THINKING_BODY, model_id)

    def test_legacy_model_keeps_legacy_thinking(self):
        patched = drop_incompatible_legacy_thinking(LEGACY_THINKING_BODY, HAIKU_BEDROCK_ID)
        assert patched["thinking"] == LEGACY_THINKING_BODY["thinking"]
        assert patched is LEGACY_THINKING_BODY

    def test_already_adaptive_thinking_is_left_alone(self):
        body = {**BODY, "thinking": {"type": "adaptive"}, "output_config": {"effort": "high"}}
        patched = drop_incompatible_legacy_thinking(body, SONNET5_BEDROCK_ID)
        assert patched is body
        assert patched["thinking"] == {"type": "adaptive"}
        assert patched["output_config"] == {"effort": "high"}

    def test_no_thinking_field_is_a_no_op(self):
        assert drop_incompatible_legacy_thinking(BODY, SONNET5_BEDROCK_ID) is BODY


async def test_tier_swap_to_adaptive_thinking_model_drops_legacy_thinking_block(
    monkeypatch, enabled_classification, mock_pool_service, token_context, invoke_api
):
    """#9710-latency: a caller explicitly addressing claude-haiku-4-5 with a
    legacy thinking block built for haiku gets classified up to sonnet5 for a
    hard task; Bedrock rejects thinking.type=="enabled" for that model
    (confirmed live: ValidationException "'thinking.type.enabled' is not
    supported for this model"). The swap must not turn into a failed call.
    """
    service_module = enabled_classification
    async_client = httpx.AsyncClient
    sonnet_transport = httpx.MockTransport(lambda request: httpx.Response(200, json=von_response("sonnet")))
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=sonnet_transport, **kwargs))
    proxy = ProxyService(pool_service=mock_pool_service)

    dispatched = await invoke_api(proxy, "claude-haiku-4-5", LEGACY_THINKING_BODY, token_context)

    bedrock_request, bedrock_model_id = dispatched.args[:2]
    assert bedrock_model_id == SONNET5_BEDROCK_ID
    assert "thinking" not in bedrock_request.model_extra


async def test_no_swap_keeps_legacy_thinking_block(monkeypatch, enabled_classification, mock_pool_service, token_context, invoke_api):
    """The same legacy thinking block is untouched when classification keeps
    the caller on a legacy-generation model (no tier swap happened here: von
    unavailable keeps the originally requested haiku, which is not in
    ADAPTIVE_THINKING_MODEL_IDS)."""
    service_module = enabled_classification
    monkeypatch.setattr(service_module.httpx, "AsyncClient", Mock(side_effect=httpx.ConnectError("von unreachable")))
    proxy = ProxyService(pool_service=mock_pool_service)

    dispatched = await invoke_api(proxy, "claude-haiku-4-5", LEGACY_THINKING_BODY, token_context)

    bedrock_request, bedrock_model_id = dispatched.args[:2]
    assert bedrock_model_id == HAIKU_BEDROCK_ID
    assert bedrock_request.model_extra["thinking"] == LEGACY_THINKING_BODY["thinking"]


async def test_classification_cannot_select_a_model_outside_callers_policy(
    monkeypatch, enabled_classification, mock_pool_service, token_context, invoke_api
):
    async_client = httpx.AsyncClient
    transport = httpx.MockTransport(lambda request: httpx.Response(200, json=von_response("sonnet")))
    monkeypatch.setattr(enabled_classification.httpx, "AsyncClient", lambda **kwargs: async_client(transport=transport, **kwargs))
    resolver = ModelResolver(allowed_models_config={token_context.org_id: [HAIKU_BEDROCK_ID]})
    proxy = ProxyService(pool_service=mock_pool_service, model_resolver=resolver)

    with pytest.raises(ModelNotAllowedError):
        await invoke_api(proxy, "claude-haiku-4-5", BODY, token_context)

    assert mock_pool_service.get_client_calls == 0
    for name in ("_invoke_bedrock_response", "_invoke_anthropic_response", "_stream_anthropic_response"):
        dispatch = getattr(proxy, name)
        if isinstance(dispatch, Mock):
            dispatch.assert_not_called()


# A real logged request from this gateway's own chat-logging bucket
# (eval-regression-integration, 2026-11-09): Claude Code's single user turn is
# 9 text blocks -- 8 `<system-reminder>` blocks (environment, model name,
# deferred-tool and skills catalogues, token budget, date, attribution rules)
# totaling 10,930 characters, then the caller's actual 296-character task
# last. Trimmed to one representative reminder per real category (the real
# skills-catalogue block alone was 6,561 characters) to keep this fixture
# readable while preserving the exact shape that broke classification: well
# over the 4000-char truncation budget before the real task ever appears.
REAL_SHAPE_REMINDER_BLOCKS = [
    "<system-reminder>\n# Environment\nYou have been invoked in the following environment:\n"
    " - Primary working directory: /tmp\n - Is a git repository: false\n - Platform: linux\n</system-reminder>",
    "<system-reminder>\nYou are powered by the model named Haiku 4.5. The exact model ID is "
    "us.anthropic.claude-haiku-4-5. Assistant knowledge cutoff is February 2025.\n</system-reminder>",
    "<system-reminder>\nThe following deferred tools are now available via ToolSearch. "
    + ("Their schemas are NOT loaded. " * 40)
    + "\n</system-reminder>",
    "<system-reminder>\nAvailable agent types for the Agent tool:\n"
    + ("- claude: Catch-all for any task that doesn't fit a more specific agent. " * 20)
    + "\n</system-reminder>",
    "<system-reminder>\nThe following skills are available for use with the Skill tool:\n"
    + ("- a-skill: Does a thing. " * 250)
    + "\n</system-reminder>",
    "<system-reminder>\n<total_tokens>15000000 tokens left</total_tokens>\n</system-reminder>",
    "<system-reminder>\nToday's date is 2026-11-09.\n</system-reminder>",
    "<system-reminder>\nAttribution for git commits and pull requests you create from here on " + ("(see rules) " * 40) + "\n</system-reminder>",
]
REAL_TASK_TEXT = (
    "Design and implement a thread-safe LRU cache with per-key locking that supports concurrent "
    "get/put from multiple threads without a global lock, correctly handling eviction races and "
    "avoiding deadlocks across two other modules that both read and write it during a distributed "
    "transaction rollback."
)
REAL_SHAPE_CLI_BODY = {
    **BODY,
    "messages": [
        {
            "role": "user",
            "content": [{"type": "text", "text": block} for block in REAL_SHAPE_REMINDER_BLOCKS] + [{"type": "text", "text": REAL_TASK_TEXT}],
        }
    ],
}


class TestStripSystemReminders:
    """Unit coverage for the pure helper, independent of the classification wiring above."""

    def test_strips_a_single_reminder_block(self):
        assert strip_system_reminders("<system-reminder>noise</system-reminder>\nreal task") == "real task"

    def test_strips_multiple_non_adjacent_reminder_blocks(self):
        text = "<system-reminder>a</system-reminder>\nmiddle\n<system-reminder>b</system-reminder>\ntail"
        assert strip_system_reminders(text) == "middle\n\ntail"

    def test_no_reminders_is_unchanged_besides_trimming(self):
        assert strip_system_reminders("  just the caller's own text  ") == "just the caller's own text"

    def test_reminder_only_text_becomes_empty(self):
        assert strip_system_reminders("<system-reminder>only noise</system-reminder>") == ""

    def test_reminder_embedded_inside_a_larger_string_is_removed_in_place(self):
        text = "before <system-reminder>noise</system-reminder> after"
        assert strip_system_reminders(text) == "before  after"

    def test_real_shaped_cli_turn_leaves_only_the_actual_task(self):
        joined = "\n".join(block["text"] for block in REAL_SHAPE_CLI_BODY["messages"][0]["content"])
        assert len(joined) > 4000  # the bug: truncating raw joined text never reaches the task
        assert strip_system_reminders(joined) == REAL_TASK_TEXT


async def test_real_shaped_cli_turn_classifies_on_the_task_not_the_wrapper(monkeypatch, enabled_classification, mock_pool_service, token_context):
    """#9710-latency: a real logged Claude Code request from this gateway had
    the caller's actual task as the last of 9 text blocks, after 10,930
    characters of `<system-reminder>` boilerplate -- well past the classifier's
    4000-character budget, so every real session was classified on Claude
    Code's own housekeeping text, not the caller's task (confirmed live: a
    trivial one-line rename and a genuinely hard concurrency task both
    classified identically through the real CLI, while the identical task
    text sent raw, with no wrapper, classified correctly on each side).
    """
    service_module = enabled_classification
    seen_state = {}

    def respond(request):
        payload = json.loads(request.content)
        seen_state["state"] = payload["state"]
        return httpx.Response(200, json=von_response("opus"))

    async_client = httpx.AsyncClient
    monkeypatch.setattr(service_module.httpx, "AsyncClient", lambda **kwargs: async_client(transport=httpx.MockTransport(respond), **kwargs))
    proxy = ProxyService(pool_service=mock_pool_service)
    proxy._invoke_bedrock_response = AsyncMock(return_value={"content": []})

    await proxy.invoke_model("claude-haiku-4-5", REAL_SHAPE_CLI_BODY, token_context)

    assert seen_state["state"] == REAL_TASK_TEXT
    assert proxy._invoke_bedrock_response.await_args.args[1] == DEFAULT_MODEL_ALIASES["opus5"]
