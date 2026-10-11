"""Tests for Proxy routes."""

import json
from collections.abc import AsyncIterator
from datetime import datetime, timedelta
from unittest.mock import AsyncMock

import pytest
from botocore.exceptions import ClientError
from fastapi import FastAPI
from fastapi.testclient import TestClient
from httpx import ASGITransport, AsyncClient

from src.proxy.model_resolver import ModelResolver
from src.proxy.routes import get_proxy_service, get_token_context, router, set_model_resolver, set_proxy_service
from src.proxy.service import ProxyService
from src.shared.schemas.auth import TokenContext
from tests.proxy.conftest import MockBedrockClient, MockPoolService


@pytest.fixture
def mock_token_context() -> TokenContext:
    """Create a mock token context for testing."""
    return TokenContext(
        user_id="test-user-123",
        org_id="test-org-456",
        team_id="test-team-789",
        department_id="test-dept-012",
        account_type="human",
        is_admin=False,
        expires_at=datetime.now() + timedelta(hours=12),
    )


@pytest.fixture
def test_app(
    mock_pool_service: MockPoolService,
    model_resolver: ModelResolver,
    mock_token_context: TokenContext,
    unmapped_routing,
) -> FastAPI:
    """Create a test app with routes configured."""
    app = FastAPI()
    app.include_router(router)

    proxy_service = ProxyService(
        pool_service=mock_pool_service,
        model_resolver=model_resolver,
    )
    set_proxy_service(proxy_service)
    set_model_resolver(model_resolver)

    # Override authentication dependency to bypass Cognito validation
    async def mock_get_token_context() -> TokenContext:
        return mock_token_context

    app.dependency_overrides[get_token_context] = mock_get_token_context

    return app


@pytest.fixture
def client(test_app: FastAPI) -> TestClient:
    """Create a test client."""
    return TestClient(test_app)


@pytest.fixture
async def async_client(test_app: FastAPI) -> AsyncIterator[AsyncClient]:
    """Create an async test client."""
    async with AsyncClient(
        transport=ASGITransport(app=test_app),
        base_url="http://test",
    ) as client:
        yield client


class TestOpenAIRoutes:
    """Test OpenAI-compatible routes (US-4.1)."""

    def test_chat_completions_success(self, client: TestClient) -> None:
        """Test POST /v1/chat/completions success."""
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        data = response.json()
        assert "id" in data
        assert "choices" in data
        assert "usage" in data

    def test_chat_completions_with_system_message(self, client: TestClient) -> None:
        """Test chat completions with system message."""
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",
                "messages": [
                    {"role": "system", "content": "You are a helpful assistant."},
                    {"role": "user", "content": "Hello"},
                ],
                "max_tokens": 1024,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

    def test_chat_completions_with_parameters(self, client: TestClient) -> None:
        """Test chat completions with optional parameters."""
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
                "temperature": 0.7,
                "top_p": 0.9,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

    def test_chat_completions_invalid_request(self, client: TestClient) -> None:
        """Test chat completions with invalid request."""
        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",
                # Missing required 'messages' field
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 422  # Validation error

    def test_list_models(self, client: TestClient) -> None:
        """Test GET /v1/models."""
        response = client.get(
            "/v1/models",
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["object"] == "list"
        assert "data" in data
        assert len(data["data"]) > 0

        # Each model should have required fields
        for model in data["data"]:
            assert "id" in model
            assert "object" in model
            assert model["object"] == "model"


class TestAnthropicRoutes:
    """Test Anthropic Messages routes (US-4.2)."""

    def test_upstream_error_event_marks_usage_failed(
        self, client: TestClient, mock_bedrock_client: MockBedrockClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        mock_bedrock_client.stream_chunks = [
            {"type": "message_start", "message": {"id": "upstream", "model": "provider", "usage": {"input_tokens": 82}}},
            {"type": "error", "error": {"type": "api_error", "message": "Upstream rejected the stream"}},
            {"type": "message_stop"},
        ]
        usage_log = AsyncMock()
        monkeypatch.setattr(get_proxy_service(), "_log_usage", usage_log)
        response = client.post(
            "/v1/messages",
            json={"model": "claude-3-5-sonnet", "max_tokens": 128, "stream": True, "messages": [{"role": "user", "content": "Hello"}]},
            headers={"Authorization": "Bearer bg-test-token"},
        )

        frames = [frame for frame in response.text.split("\n\n") if frame and frame.startswith("event:")]
        assert [frame.split("\n", 1)[0] for frame in frames] == ["event: message_start", "event: error"]
        assert json.loads(frames[-1].split("data: ", 1)[1]) == mock_bedrock_client.stream_chunks[1]
        assert usage_log.await_args.kwargs["status_code"] == 500

    def test_stream_error_after_first_chunk_logs_failure(
        self, client: TestClient, mock_bedrock_client: MockBedrockClient, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def broken_stream():
            yield {
                "chunk": {
                    "bytes": json.dumps(
                        {
                            "type": "message_start",
                            "message": {"id": "upstream", "model": "provider", "role": "assistant", "usage": {"input_tokens": 81}},
                        }
                    ).encode()
                }
            }
            raise RuntimeError("connection reset")

        monkeypatch.setattr(mock_bedrock_client, "invoke_model_with_response_stream", AsyncMock(return_value={"body": broken_stream()}))
        usage_log = AsyncMock()
        monkeypatch.setattr(get_proxy_service(), "_log_usage", usage_log)
        response = client.post(
            "/v1/messages",
            json={"model": "claude-3-5-sonnet", "max_tokens": 128, "stream": True, "messages": [{"role": "user", "content": "Hello"}]},
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        frames = [frame for frame in response.text.split("\n\n") if frame and frame.startswith("event:")]
        assert [frame.split("\n", 1)[0] for frame in frames] == ["event: message_start", "event: error"]
        assert json.loads(frames[-1].split("data: ", 1)[1]) == {
            "type": "error",
            "error": {"type": "api_error", "message": "Upstream stream interrupted"},
        }
        assert usage_log.await_args.kwargs["status_code"] == 500
        assert usage_log.await_args.kwargs["input_tokens"] == 81

    def test_tool_fidelity_messages_route_wires_bedrock(self, client: TestClient, mock_bedrock_client: MockBedrockClient) -> None:
        input_schema = {
            "type": "object",
            "properties": {"a": {"type": "integer"}, "b": {"type": "integer"}},
            "required": ["a", "b"],
            "$defs": {"integer": {"type": "integer", "minimum": 0}},
            "additionalProperties": False,
        }
        mock_bedrock_client.response = {
            "id": "msg_tool",
            "model": "provider-model",
            "content": [{"type": "tool_use", "id": "tool_123", "name": "add", "input": {"a": 2, "b": 3}}],
            "stop_reason": "tool_use",
            "usage": {"input_tokens": 87, "output_tokens": 15},
        }
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "max_tokens": 128,
                "messages": [
                    {"role": "user", "content": "Add 2 and 3"},
                    {"role": "assistant", "content": [{"type": "tool_use", "id": "previous", "name": "add", "input": {"a": 1, "b": 1}}]},
                    {
                        "role": "user",
                        "content": [
                            {"type": "tool_result", "tool_use_id": "previous", "content": [{"type": "text", "text": "2"}], "is_error": False}
                        ],
                    },
                ],
                "tools": [{"name": "add", "input_schema": input_schema, "cache_control": {"type": "ephemeral"}}],
                "tool_choice": {"type": "tool", "name": "add"},
                "thinking": {"type": "adaptive"},
                "output_config": {"effort": "high"},
                "metadata": {"user_id": "example-user"},
                "anthropic_beta": ["body-beta"],
            },
            headers={"Authorization": "Bearer bg-test-token", "anthropic-beta": "header-beta"},
        )

        assert response.status_code == 200
        body = mock_bedrock_client.invoke_calls[-1]["body"]
        assert body["tools"] == [{"name": "add", "input_schema": input_schema, "cache_control": {"type": "ephemeral"}}]
        assert body["tool_choice"] == {"type": "tool", "name": "add"}
        assert body["messages"][2]["content"][0]["is_error"] is False
        assert body["messages"][2]["content"][0]["content"] == [{"type": "text", "text": "2"}]
        assert {key: body[key] for key in ("thinking", "output_config", "metadata")} == {
            "thinking": {"type": "adaptive"},
            "output_config": {"effort": "high"},
            "metadata": {"user_id": "example-user"},
        }
        assert body["anthropic_beta"] == ["body-beta", "header-beta"]
        assert response.json()["content"] == mock_bedrock_client.response["content"]
        assert response.json()["usage"]["input_tokens"] >= 50

    def test_tool_fidelity_mixed_bedrock_blocks(self, client: TestClient, mock_bedrock_client: MockBedrockClient) -> None:
        blocks = [
            {"type": "text", "text": "Computing"},
            {"type": "tool_use", "id": "tool_123", "name": "add", "input": {"a": 2, "b": 3}},
            {"type": "thinking", "thinking": "Need arithmetic", "signature": "signed-fragment"},
            {"type": "redacted_thinking", "data": "opaque-data"},
        ]
        mock_bedrock_client.response = {
            "id": "msg_bedrock",
            "type": "message",
            "role": "assistant",
            "content": blocks,
            "model": "provider-model",
            "stop_reason": "tool_use",
            "stop_sequence": "END",
            "usage": {"input_tokens": 87, "output_tokens": 18, "cache_read_input_tokens": 10, "custom_tokens": 4},
            "provider_detail": {"version": 1},
        }
        response = client.post(
            "/v1/messages",
            json={"model": "claude-3-5-sonnet", "max_tokens": 128, "messages": [{"role": "user", "content": "Add 2 and 3"}]},
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        data = response.json()
        assert data["id"] == "msg_bedrock"
        assert data["model"] == "claude-3-5-sonnet"
        assert data["content"] == blocks
        assert data["stop_reason"] == "tool_use"
        assert data["stop_sequence"] == "END"
        for key, value in mock_bedrock_client.response["usage"].items():
            assert data["usage"][key] == value
        assert data["provider_detail"] == {"version": 1}

    def test_unknown_field_reaches_bedrock(self, client: TestClient, mock_bedrock_client: MockBedrockClient) -> None:
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 128,
                "bogus_field": {"nested": [1, 2]},
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        body = mock_bedrock_client.invoke_calls[-1]["body"]
        assert body["bogus_field"] == {"nested": [1, 2]}
        assert "model" not in body
        assert "stream" not in body

    def test_bedrock_rejects_unknown_field_explicitly(self, client: TestClient, mock_bedrock_client: MockBedrockClient) -> None:
        mock_bedrock_client.error = ClientError(
            {"Error": {"Code": "ValidationException", "Message": "Extra inputs are not permitted: bogus_field"}},
            "InvokeModel",
        )
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 128,
                "bogus_field": "unrecognised",
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert mock_bedrock_client.invoke_calls[-1]["body"]["bogus_field"] == "unrecognised"
        assert response.status_code == 400
        assert response.json()["detail"]["error"] == "bedrock_invocation_error"
        assert "bogus_field" in response.json()["detail"]["message"]

    def test_create_message_success(self, client: TestClient) -> None:
        """Test POST /v1/messages success."""
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={
                "Authorization": "Bearer bg-test-token",
                "anthropic-version": "2024-01-01",
            },
        )

        assert response.status_code == 200
        data = response.json()
        assert data["type"] == "message"
        assert data["role"] == "assistant"
        assert "content" in data
        assert "usage" in data

    def test_create_message_with_system(self, client: TestClient) -> None:
        """Test create message with system prompt."""
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
                "system": "You are a helpful assistant.",
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

    def test_create_message_with_x_api_key(self, client: TestClient) -> None:
        """Test create message with X-Api-Key header."""
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={"X-Api-Key": "bg-test-token"},
        )

        assert response.status_code == 200

    def test_create_message_with_anthropic_beta(self, client: TestClient) -> None:
        """Test create message with anthropic-beta header."""
        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={
                "Authorization": "Bearer bg-test-token",
                "anthropic-beta": "computer-use-2024-10-22,prompt-caching-2024-07-31",
            },
        )

        assert response.status_code == 200

    def test_count_tokens(self, client: TestClient) -> None:
        """Test POST /v1/messages/count_tokens."""
        response = client.post(
            "/v1/messages/count_tokens",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello, how are you today?"}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200
        data = response.json()
        assert "input_tokens" in data
        assert data["input_tokens"] > 0


class TestBedrockRoutes:
    """Test Bedrock pass-through routes (US-4.3)."""

    def test_invoke_model_success(self, client: TestClient) -> None:
        """Test POST /bedrock/invoke success."""
        response = client.post(
            "/bedrock/invoke",
            json={
                "model": "anthropic.claude-3-5-sonnet-v2:0",
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

    def test_invoke_model_with_model_id_field(self, client: TestClient) -> None:
        """Test invoke model with modelId field (alternative)."""
        response = client.post(
            "/bedrock/invoke",
            json={
                "modelId": "anthropic.claude-3-5-sonnet-v2:0",
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

    def test_invoke_model_missing_model(self, client: TestClient) -> None:
        """Test invoke model without model ID."""
        response = client.post(
            "/bedrock/invoke",
            json={
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 400
        assert "model" in response.json()["detail"].lower()

    @pytest.mark.usefixtures("unmapped_routing")
    def test_invoke_model_preserves_anthropic_fields(
        self,
        mock_pool_service: MockPoolService,
        model_resolver: ModelResolver,
        mock_token_context: TokenContext,
    ) -> None:
        """Test that anthropic_version and anthropic_beta are preserved."""
        app = FastAPI()
        app.include_router(router)

        proxy_service = ProxyService(
            pool_service=mock_pool_service,
            model_resolver=model_resolver,
        )
        set_proxy_service(proxy_service)
        set_model_resolver(model_resolver)

        # Override authentication dependency to bypass Cognito validation
        async def mock_get_token_context() -> TokenContext:
            return mock_token_context

        app.dependency_overrides[get_token_context] = mock_get_token_context

        client = TestClient(app)

        response = client.post(
            "/bedrock/invoke",
            json={
                "model": "anthropic.claude-3-5-sonnet-v2:0",
                "anthropic_version": "custom-version-2024",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 200

        # Check that the body sent to Bedrock contains the anthropic_version
        bedrock_client = mock_pool_service._client
        assert len(bedrock_client.invoke_calls) > 0
        sent_body = bedrock_client.invoke_calls[0]["body"]
        assert sent_body["anthropic_version"] == "custom-version-2024"


class TestModelNotAllowed:
    """Test Model Not Allowed error (US-9.6)."""

    @pytest.fixture
    def restricted_app(self) -> FastAPI:
        """Create app with restricted model access."""
        app = FastAPI()
        app.include_router(router)

        # Create resolver that only allows Titan models
        # Note: "test-org" matches the mock token context
        resolver = ModelResolver(allowed_models_config={"test-org-456": ["amazon.titan-*"]})
        pool_service = MockPoolService()
        proxy_service = ProxyService(
            pool_service=pool_service,
            model_resolver=resolver,
        )

        set_proxy_service(proxy_service)
        set_model_resolver(resolver)

        # Override authentication dependency to bypass Cognito validation
        # Use org_id "test-org-456" to match the allowed_models_config
        mock_context = TokenContext(
            user_id="test-user-123",
            org_id="test-org-456",
            team_id="test-team-789",
            department_id="test-dept-012",
            account_type="human",
            is_admin=False,
            expires_at=datetime.now() + timedelta(hours=12),
        )

        async def mock_get_token_context() -> TokenContext:
            return mock_context

        app.dependency_overrides[get_token_context] = mock_get_token_context

        return app

    def test_model_not_allowed_openai(self, restricted_app: FastAPI) -> None:
        """Test model not allowed error for OpenAI endpoint."""
        client = TestClient(restricted_app)

        response = client.post(
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",  # Not allowed
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 403
        data = response.json()["detail"]
        assert data["error"] == "model_not_allowed"
        assert "allowed_models" in data

    def test_model_not_allowed_anthropic(self, restricted_app: FastAPI) -> None:
        """Test model not allowed error for Anthropic endpoint."""
        client = TestClient(restricted_app)

        response = client.post(
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",  # Not allowed
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 403

    def test_model_not_allowed_bedrock(self, restricted_app: FastAPI) -> None:
        """Test model not allowed error for Bedrock endpoint."""
        client = TestClient(restricted_app)

        response = client.post(
            "/bedrock/invoke",
            json={
                "model": "anthropic.claude-3-5-sonnet-v2:0",  # Not allowed
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        )

        assert response.status_code == 403


class TestHealthCheck:
    """Test health check endpoint."""

    def test_health_check(self, client: TestClient) -> None:
        """Test GET /v1/health."""
        response = client.get("/v1/health")

        assert response.status_code == 200
        data = response.json()
        assert data["status"] == "healthy"
        assert data["service"] == "proxy"


class TestStreamingRoutes:
    """Test streaming endpoints."""

    @pytest.mark.asyncio
    async def test_chat_completions_streaming(self, async_client: AsyncClient) -> None:
        """Test streaming chat completions."""
        async with async_client.stream(
            "POST",
            "/v1/chat/completions",
            json={
                "model": "claude-3.5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
                "stream": True,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        ) as response:
            assert response.status_code == 200
            assert response.headers["content-type"] == "text/event-stream; charset=utf-8"

            chunks = []
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)

            assert len(chunks) > 0

    @pytest.mark.asyncio
    async def test_messages_streaming(self, async_client: AsyncClient) -> None:
        """Test streaming messages."""
        async with async_client.stream(
            "POST",
            "/v1/messages",
            json={
                "model": "claude-3-5-sonnet",
                "messages": [{"role": "user", "content": "Hello"}],
                "max_tokens": 1024,
                "stream": True,
            },
            headers={"Authorization": "Bearer bg-test-token"},
        ) as response:
            assert response.status_code == 200

            chunks = []
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)

            assert len(chunks) > 0

    @pytest.mark.asyncio
    async def test_bedrock_invoke_streaming(self, async_client: AsyncClient) -> None:
        """Test streaming Bedrock invoke."""
        async with async_client.stream(
            "POST",
            "/bedrock/invoke-with-response-stream",
            json={
                "model": "anthropic.claude-3-5-sonnet-v2:0",
                "anthropic_version": "bedrock-2023-05-31",
                "max_tokens": 1024,
                "messages": [{"role": "user", "content": [{"type": "text", "text": "Hello"}]}],
            },
            headers={"Authorization": "Bearer bg-test-token"},
        ) as response:
            assert response.status_code == 200

            chunks = []
            async for chunk in response.aiter_bytes():
                chunks.append(chunk)

            assert len(chunks) > 0
