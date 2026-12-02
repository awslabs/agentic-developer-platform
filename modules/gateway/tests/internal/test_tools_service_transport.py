"""Dedicated Tools roles retain exact transport and owner guards when mounted."""

from dataclasses import asdict
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from starlette.requests import Request

from src.agentauth.routes import require_agent_transport
from src.auth.caller_provenance import verified_caller_identity
from src.internal import auth_deps, tools_authorize
from src.internal import routes as internal_routes
from src.shared.exceptions import UnregisteredServiceAccountError
from tests.internal.test_tools_authorize import HUMAN, bearer_identity, decision_api  # noqa: F401

ACCOUNT = "123456789012"
FACADE = f"arn:aws:iam::{ACCOUNT}:role/tools-facade"
RECONCILER = f"arn:aws:iam::{ACCOUNT}:role/tools-reconciler"
PROVENANCE = "offline-edge-proof"
AUTHORIZE = "/internal/v1/tools/authorize"


def headers(role="tools-facade", account=ACCOUNT, **updates):
    return {
        "x-caller-identity": f"arn:aws:sts::{account}:assumed-role/{role}/pod",
        "x-adp-edge-provenance": PROVENANCE,
        **updates,
    }


def request(path=AUTHORIZE, *, method="POST", values=None):
    values = headers() if values is None else values
    pairs = values.items() if isinstance(values, dict) else values
    return Request(
        {
            "type": "http",
            "method": method,
            "path": path,
            "scheme": "https",
            "server": ("gateway.invalid", 443),
            "query_string": b"",
            "headers": [(name.encode(), value.encode()) for name, value in pairs],
        }
    )


@pytest.fixture
def transport(monkeypatch):
    settings = SimpleNamespace(trust_apigw_headers=True, apigw_provenance_secret=PROVENANCE)
    monkeypatch.setenv("ADP_TOOLS_FACADE_ROLE_ARN", FACADE)
    monkeypatch.setenv("ADP_TOOLS_RECONCILER_ROLE_ARN", RECONCILER)
    monkeypatch.delenv("ADP_TOOLS_GATEWAY_ROLE_ARN", raising=False)
    monkeypatch.setattr(auth_deps, "get_settings", lambda: settings)
    registry = Mock(side_effect=UnregisteredServiceAccountError("unregistered-offline-role"))
    monkeypatch.setattr(auth_deps, "extract_iam_identity_from_headers", registry)
    return settings, registry


@pytest.mark.parametrize(
    "role,paths",
    [
        ("tools-facade", ["authorize", "native-dispatch", "outcome", "l5-list", "l5-call"]),
        ("tools-reconciler", ["native-cleanup", "outcome-repair"]),
    ],
)
async def test_dedicated_roles_authorize_only_transport_without_registry(transport, role, paths):
    _, registry = transport
    for path in paths:
        incoming = request("/internal/v1/tools/" + path, values=headers(role))
        await require_agent_transport(incoming)
        assert asdict(incoming.state.internal_identity) == {
            "kind": "tools_service",
            "service_id": None,
            "tenant_id": None,
            "provenance": "configured_tools_role",
        }
        assert not hasattr(incoming.state, "token_context")
    registry.assert_not_called()


@pytest.mark.parametrize(
    "role,path,method",
    [
        ("tools-facade", "/internal/v1/tools/native-cleanup", "POST"),
        ("tools-facade", "/internal/v1/tools/outcome-repair", "POST"),
        ("tools-reconciler", AUTHORIZE, "POST"),
        ("tools-facade", "/internal/v1/resolve-user", "POST"),
        ("tools-reconciler", "/internal/v1/resolve-user", "POST"),
        ("tools-facade", AUTHORIZE, "GET"),
        ("tools-facade", AUTHORIZE + "/extra", "POST"),
    ],
)
async def test_dedicated_role_cannot_become_generic_or_cross_role_authority(transport, role, path, method):
    _, registry = transport
    with pytest.raises(HTTPException) as error:
        await require_agent_transport(request(path, method=method, values=headers(role)))
    assert error.value.status_code == 403
    registry.assert_not_called()


@pytest.mark.parametrize(
    "case",
    [
        "wrong_role",
        "wrong_account",
        "missing_role",
        "wrong_role_binding",
        "missing_proof",
        "bad_proof",
        "untrusted",
        "jwt_only",
        "gateway_assertion",
        "duplicate_identity",
        "duplicate_provenance",
    ],
)
async def test_transport_never_accepts_unproven_or_mismatched_identity(transport, monkeypatch, case):
    settings, _ = transport
    values = headers()
    if case == "wrong_role":
        values = headers("other-role")
    elif case == "wrong_account":
        values = headers(account="999999999999")
    elif case == "missing_role":
        monkeypatch.delenv("ADP_TOOLS_FACADE_ROLE_ARN")
    elif case == "wrong_role_binding":
        monkeypatch.setenv("ADP_TOOLS_FACADE_ROLE_ARN", FACADE + "-other")
    elif case == "missing_proof":
        del values["x-adp-edge-provenance"]
    elif case == "bad_proof":
        values["x-adp-edge-provenance"] = "wrong"
    elif case == "untrusted":
        settings.trust_apigw_headers = False
    elif case == "jwt_only":
        values = {"authorization": "Bearer ordinary-owner"}
    elif case == "gateway_assertion":
        values["x-adp-assertion"] = "unrelated-proof"
    elif case == "duplicate_identity":
        values = list(values.items()) + [("x-caller-identity", headers("other-role")["x-caller-identity"])]
    elif case == "duplicate_provenance":
        values = list(values.items()) + [("x-adp-edge-provenance", "wrong")]
    with pytest.raises(HTTPException) as error:
        await require_agent_transport(request(values=values))
    assert error.value.status_code == 403


@pytest.fixture
def mounted_tools(decision_api, transport, monkeypatch):  # noqa: F811
    standalone, runtime, policy_read, policy, budget, _ = decision_api
    settings, registry = transport
    monkeypatch.setattr(tools_authorize, "get_settings", lambda: settings)
    monkeypatch.setattr(tools_authorize, "verified_caller_identity", verified_caller_identity)
    _, validator, membership = bearer_identity(monkeypatch)
    policy["catalog"] = [{"name": "websearch___search", "description": "Search", "inputSchema": {"type": "object"}}]
    app = FastAPI()
    # Use the exact parent router mounted by create_app, with all inherited
    # dependencies. The old standalone tests replaced require_agent_transport.
    app.include_router(internal_routes.router)
    app.state.native_test_runtime = standalone.app.state.native_test_runtime
    app.state.tool_activity_recorder = standalone.app.state.tool_activity_recorder
    app.dependency_overrides = {fn: value for fn, value in standalone.app.dependency_overrides.items() if fn is not require_agent_transport}
    with TestClient(app) as client:
        yield client, registry, validator, membership, policy_read, budget, runtime


def test_mounted_owner_discovery_accepts_dedicated_facade_without_agent_registration(mounted_tools):
    client, registry, validator, membership, policy_read, budget, runtime = mounted_tools
    response = client.post(
        AUTHORIZE, json={"schema_version": "1.0", "action": "list"}, headers=headers(**{"x-adp-user-authorization": "Bearer signed-login"})
    )
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["allowed"] is True
    assert result["principal"]["user_id"] == result["principal"]["root_human_id"] == HUMAN
    assert "websearch___search" in {tool["name"] for tool in result["tools"]}
    registry.assert_not_called()
    validator.assert_awaited()
    membership.assert_awaited()
    policy_read.assert_called()
    budget.assert_awaited_once()
    assert budget.await_args.kwargs["reserve"] is False
    runtime.authenticate.assert_not_called()


@pytest.mark.parametrize("case", ["wrong_role", "wrong_account", "untrusted", "jwt_only", "revoked_owner"])
def test_mounted_discovery_keeps_transport_and_owner_checks(mounted_tools, case):
    client, registry, validator, membership, policy_read, budget, runtime = mounted_tools
    values = headers(**{"x-adp-user-authorization": "Bearer signed-login"})
    if case == "wrong_role":
        values.update(headers("other-role"))
    elif case == "wrong_account":
        values.update(headers(account="999999999999"))
    elif case == "untrusted":
        values["x-adp-edge-provenance"] = "untrusted"
    elif case == "jwt_only":
        values = {"authorization": "Bearer signed-login"}
    elif case == "revoked_owner":
        validator.side_effect = HTTPException(401, "revoked")
    response = client.post(AUTHORIZE, json={"schema_version": "1.0", "action": "list"}, headers=values)
    assert response.status_code == 403, response.text
    policy_read.assert_not_called()
    budget.assert_not_awaited()
    runtime.authenticate.assert_not_called()
    if case == "revoked_owner":
        registry.assert_not_called()
        validator.assert_awaited_once()
        membership.assert_not_awaited()
