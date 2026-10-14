"""Exercise the production broker authentication dependency, not an injected route state."""

import base64
import hashlib
import time
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Depends, FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.exc import SQLAlchemyError

from src.internal import auth_deps, tools_credential_auth
from src.internal.credential_routes import get_secrets_manager
from src.internal.credential_routes import router as credential_router
from src.shared.database import get_db

ROLE = "arn:aws:iam::123456789012:role/adp-tools-dev-gateway"
FACADE = "arn:aws:iam::123456789012:role/adp-dev-role-tools-facade"
BODY = {"user_id": "user-alice", "agent_id": "tools-facade", "task_id": "task-1"}


def encoded(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


def assertion(body=BODY, **changes):
    now = int(time.time())
    claims = {
        "caller_role_arn": FACADE,
        "principal": {"user_id": "user-alice", "tenant_id": "org-test", "team_id": "team-eng"},
        "root_human_id": "user-alice",
        "tool": "credentials___assume_role",
        "method": "tools/call",
        "arguments_sha256": hashlib.sha256(tools_credential_auth._canonical(body)).hexdigest(),
        "receipt_id": "receipt-1",
        "issued_at": now - 1,
        "expires_at": now + 20,
        **changes,
    }
    return encoded(tools_credential_auth._canonical({"claims": claims, "signature": encoded(b"signature")}))


class Session:
    def __init__(self, rows):
        self.rows = rows

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return None

    async def scalars(self, statement):
        return self.rows


@pytest.fixture
def client(monkeypatch):
    monkeypatch.setenv("ADP_TOOLS_GATEWAY_ROLE_ARN", ROLE)
    monkeypatch.setenv("ADP_TOOLS_FACADE_ROLE_ARN", FACADE)
    monkeypatch.setenv("ADP_TOOLS_ASSERTION_KEY_ARN", "arn:aws:kms:us-east-1:123456789012:key/fixture")
    monkeypatch.setattr(auth_deps, "has_caller_identity_assertion", lambda request: True)
    monkeypatch.setattr(
        auth_deps, "verified_caller_identity", lambda request, settings: "arn:aws:sts::123456789012:assumed-role/adp-tools-dev-gateway/session"
    )
    monkeypatch.setattr(
        tools_credential_auth, "verified_caller_identity", lambda request: "arn:aws:sts::123456789012:assumed-role/adp-tools-dev-gateway/session"
    )
    kms = SimpleNamespace(verify=lambda **kwargs: {"SignatureValid": True})
    monkeypatch.setattr(tools_credential_auth.boto3, "client", lambda service: kms)
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: SimpleNamespace(store=SimpleNamespace(table="test", client=None)))
    policy = {"status": "active", "allowed_tools": ["credentials.assume_role"], "consented_tools": ["credentials.assume_role"]}
    monkeypatch.setattr(tools_credential_auth.ToolsPolicyStore, "get", lambda self, **kwargs: policy)
    monkeypatch.setattr(tools_credential_auth, "effective_entitlement", AsyncMock(return_value=(True, None)))
    rows = [SimpleNamespace(id="cred-1", agent_consent=True)]
    monkeypatch.setattr(tools_credential_auth, "get_session_factory", lambda: lambda: Session(rows))

    app = FastAPI()

    @app.post("/internal/v1/credential-assume-role")
    async def broker(request: Request, _: None = Depends(auth_deps.verify_internal_or_irsa)):
        return {"consented": sorted(request.state.agent_tools_credential_authority.credential_ids)}

    return TestClient(app), policy, rows, kms


def send(client, body=BODY, signed=None):
    return client.post(
        "/internal/v1/credential-assume-role",
        json=body,
        headers={
            "X-Caller-Identity": "arn:aws:sts::123456789012:assumed-role/adp-tools-dev-gateway/session",
            "x-adp-assertion": signed or assertion(),
        },
    )


def test_verified_gateway_is_bound_to_request_and_current_consent(client):
    transport, policy, rows, _ = client
    assert send(transport).json() == {"consented": ["cred-1"]}
    assert send(transport, {**BODY, "agent_id": "another-agent"}).status_code == 403
    assert send(transport, signed=assertion(tool="credentials___raw_read")).status_code == 403
    rows[0].agent_consent = False
    assert send(transport).json() == {"consented": []}
    policy["consented_tools"].clear()
    denied = send(transport)
    assert denied.status_code == 403
    assert denied.json()["detail"]["error"] == "not_consented"


def test_signature_and_edge_identity_must_both_be_verified(client, monkeypatch):
    transport, _, _, kms = client
    monkeypatch.setattr(kms, "verify", lambda **kwargs: {"SignatureValid": False})
    assert send(transport).status_code == 403
    monkeypatch.setattr(tools_credential_auth, "verified_caller_identity", lambda request: "arn:aws:sts::123456789012:assumed-role/other/session")
    assert send(transport).status_code == 403


def test_gateway_raw_read_returns_404_with_or_without_tool_assertion(client, monkeypatch):
    monkeypatch.setattr(
        auth_deps,
        "extract_iam_identity_from_headers",
        lambda request: pytest.fail("tools gateway must not enter worker authentication"),
    )
    app = FastAPI()
    app.include_router(credential_router)
    app.dependency_overrides[get_db] = lambda: object()
    app.dependency_overrides[get_secrets_manager] = lambda: object()
    transport = TestClient(app)
    body = {**BODY, "service": "aws", "label": "prod"}
    headers = {
        "X-Caller-Identity": "arn:aws:sts::123456789012:assumed-role/adp-tools-dev-gateway/session",
        "x-adp-assertion": assertion(body=body, tool="credentials___raw_read"),
    }
    signed = transport.post("/internal/v1/credential-raw-read", json=body, headers=headers)
    assert signed.status_code == 404
    assert signed.json()["detail"] == "not found"

    unsigned = transport.post(
        "/internal/v1/credential-raw-read",
        json=body,
        headers={"X-Caller-Identity": headers["X-Caller-Identity"]},
    )
    assert unsigned.status_code == 404
    assert unsigned.json()["detail"] == "not found"


def test_broker_second_fence_rechecks_current_team_entitlement(client, monkeypatch):
    transport, policy, _, _ = client
    assert send(transport).status_code == 200
    grant = AsyncMock(return_value=(False, None))
    monkeypatch.setattr(tools_credential_auth, "effective_entitlement", grant)
    denied = send(transport)
    assert denied.status_code == 403
    assert denied.json()["detail"]["error"] == "not_entitled"
    grant.assert_awaited_with(grant.call_args.args[0], tenant_id="org-test", team_id="team-eng", tool_name="credentials.assume_role")
    assert policy["consented_tools"] == ["credentials.assume_role"]
    grant.side_effect = SQLAlchemyError("database unavailable")
    assert send(transport).status_code == 503
