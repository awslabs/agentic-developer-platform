"""The registration adapter never persists or substitutes Product credentials."""

import uuid

import httpx
import pytest
from app.adapters import product_aws_session as adapter
from app.config import settings
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from fastapi import HTTPException


def request():
    return ExistingClusterRegistrationRequest(
        operation_id=uuid.uuid4(),
        name="external-inference",
        product_id="example-product",
        credential_reference_id=uuid.uuid4(),
        aws_account_id="123456789012",
        region="eu-west-1",
        cluster_name="example-eks",
        namespace="inference",
    )


def transport(monkeypatch, handler):
    original = httpx.AsyncClient
    monkeypatch.setattr(
        adapter.httpx,
        "AsyncClient",
        lambda **kwargs: original(transport=httpx.MockTransport(handler), **kwargs),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("prefix", ["", "/api", "/api/"])
async def test_uses_exact_product_connection_and_pinned_base_project(
    monkeypatch, prefix
):
    body = request()
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.invalid" + prefix
    )
    calls = []

    def handle(inbound):
        calls.append(inbound)
        assert inbound.headers["authorization"] == "Bearer test-only-token"
        if inbound.url.path == prefix.rstrip("/") + "/v1/products":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": body.product_id,
                            "base_project_id": "base-project",
                            "project_ids": ["base-project"],
                        }
                    ],
                    "next_cursor": None,
                },
            )
        if inbound.url.path.endswith("/session"):
            assert inbound.method == "POST"
            assert inbound.content == b'{"project_id":"base-project"}'
            return httpx.Response(
                200,
                json={
                    "access_key_id": "temporary",
                    "secret_access_key": "do-not-print",
                    "session_token": "temporary",
                    "expiration": "2099-01-01T00:00:00Z",
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(body.credential_reference_id),
                    "service": "aws",
                    "scope": "product",
                    "credential_type": "aws_role",
                    "product_id": body.product_id,
                    "scopes": {
                        "account_id": body.aws_account_id,
                        "role_arn": f"arn:aws:iam::{body.aws_account_id}:role/example",
                    },
                }
            ],
        )

    transport(monkeypatch, handle)
    project, connection, session = await adapter.product_session(
        "Bearer test-only-token", body
    )
    assert project == "base-project"
    assert connection["id"] == str(body.credential_reference_id)
    assert session["access_key_id"] == "temporary"
    assert [call.url.path.removeprefix(prefix.rstrip("/")) for call in calls] == [
        "/v1/products",
        f"/auth/credentials/aws/product/{body.product_id}/connections",
        f"/auth/credentials/aws/product/{body.product_id}/connections/{body.credential_reference_id}/session",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "origin",
    [
        "",
        "http://gateway.example.invalid",
        "https://user@gateway.example.invalid",
        "https://gateway.example.invalid/redirect",
        "https://gateway.example.invalid/api/redirect",
        "https://gateway.example.invalid/api/../redirect",
        "https://gateway.example.invalid/api?redirect=1",
        "https://gateway.example.invalid/api#redirect",
        "https://gateway.example.invalid?redirect=1",
    ],
)
async def test_untrusted_origin_never_sends_bearer(monkeypatch, origin):
    monkeypatch.setattr(settings, "adp_gateway_public_url", origin)
    with pytest.raises(HTTPException) as error:
        await adapter.product_session("Bearer test-only-token", request())
    assert error.value.status_code == 503


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "connection",
    [
        None,
        {"scope": "user"},
        {"scope": "product", "scopes": {"account_id": "000000000000"}},
        {
            "service": "aws",
            "scope": "product",
            "credential_type": "aws_role",
            "product_id": "example-product",
            "scopes": {
                "account_id": "123456789012",
                "role_arn": "arn:aws:iam::123456789012:role/",
            },
        },
    ],
)
async def test_missing_or_mismatched_connection_never_requests_session(
    monkeypatch, connection
):
    body = request()
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.invalid"
    )
    calls = []

    def handle(inbound):
        calls.append(inbound.url.path)
        if inbound.url.path == "/v1/products":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": body.product_id,
                            "base_project_id": "base-project",
                            "project_ids": ["base-project"],
                        }
                    ]
                },
            )
        assert not inbound.url.path.endswith("/session")
        return httpx.Response(
            200,
            json=[]
            if connection is None
            else [{"id": str(body.credential_reference_id), **connection}],
        )

    transport(monkeypatch, handle)
    with pytest.raises(HTTPException) as error:
        await adapter.product_session("Bearer test-only-token", body)
    assert error.value.status_code in {404, 422}
    assert len(calls) == 2


@pytest.mark.asyncio
async def test_product_is_redacted_before_connection_request(monkeypatch):
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.invalid"
    )
    calls = []

    def handle(inbound):
        calls.append(inbound.url.path)
        return httpx.Response(200, json={"items": []})

    transport(monkeypatch, handle)
    with pytest.raises(HTTPException) as error:
        await adapter.product_session("Bearer test-only-token", request())
    assert error.value.status_code == 404
    assert calls == ["/v1/products"]


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", "Basic not-bearer", "Bearer "])
async def test_missing_bearer_never_calls_gateway(monkeypatch, token):
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.invalid"
    )

    def forbidden(_):
        raise AssertionError("unverified bearer reached Gateway")

    transport(monkeypatch, forbidden)
    with pytest.raises(HTTPException) as error:
        await adapter.product_session(token, request())
    assert error.value.status_code == 401


@pytest.mark.asyncio
@pytest.mark.parametrize("denial_path", ["product", "connection", "session"])
async def test_gateway_rechecks_product_and_connection_at_session_boundary(
    monkeypatch, denial_path
):
    body = request()
    monkeypatch.setattr(
        settings, "adp_gateway_public_url", "https://gateway.example.invalid"
    )
    calls = []

    def handle(inbound):
        path = inbound.url.path
        calls.append(path)
        if (
            denial_path == "product"
            or (denial_path == "connection" and path.endswith("/connections"))
            or (denial_path == "session" and path.endswith("/session"))
        ):
            return httpx.Response(
                403, json={"detail": "never forward internal details"}
            )
        if path == "/v1/products":
            return httpx.Response(
                200,
                json={
                    "items": [
                        {
                            "id": body.product_id,
                            "base_project_id": "base",
                            "project_ids": ["base"],
                        }
                    ]
                },
            )
        return httpx.Response(
            200,
            json=[
                {
                    "id": str(body.credential_reference_id),
                    "service": "aws",
                    "credential_type": "aws_role",
                    "scope": "product",
                    "product_id": body.product_id,
                    "scopes": {
                        "account_id": body.aws_account_id,
                        "role_arn": f"arn:aws:iam::{body.aws_account_id}:role/fictional",
                    },
                }
            ],
        )

    transport(monkeypatch, handle)
    with pytest.raises(HTTPException) as error:
        await adapter.product_session("Bearer offline", body)
    assert error.value.status_code == 403
    assert error.value.detail["code"] == "product_access_denied"
    assert "never forward" not in str(error.value.detail)
    assert len(calls) == {"product": 1, "connection": 2, "session": 3}[denial_path]
