"""Owner-bound tool admission uses the original signed invocation and durable release."""

import base64
import hashlib
import hmac
import json
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine
from sqlalchemy.pool import StaticPool

from src.agentauth import routes as agent_routes
from src.auth import atlassian_mcp_routes
from src.internal import tool_adapter_authority, tools_knowledge
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.github_oauth import credential_digest
from src.shared.database import get_db
from src.shared.models.base import Base
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import Department, Organization, Team, TeamMembership, User
from src.shared.models.tool_entitlement import ToolEntitlement
from src.shared.models.vault import OAuthConnectionBinding, ToolAdapterActivation, UserCredential

RELEASE = {
    "contract_version": "1.0",
    "source_revision": "a" * 40,
    "image_digest": "sha256:" + "b" * 64,
    "group": "atlassian-foundation",
    "group_generation": 1,
    "backend_generation": 1,
}
KEY = "arn:aws:kms:us-east-1:123456789012:key/11111111-1111-1111-1111-111111111111"
ADAPTER_ROLE = "arn:aws:iam::123456789012:role/adp-adapter"
FACADE_ROLE = "arn:aws:iam::123456789012:role/adp-facade"
SCOPES = ["read:jira:agent-interface", "search:jira:agent-interface", "offline_access"]


def canonical(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False).encode()


def encode(value):
    return base64.urlsafe_b64encode(value).decode().rstrip("=")


@pytest.fixture
async def authority(monkeypatch):
    engine = create_async_engine("sqlite+aiosqlite:///:memory:", poolclass=StaticPool)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    async with async_sessionmaker(engine, expire_on_commit=False)() as db:
        db.add_all(
            [
                Organization(
                    id="org-acme", name="Acme", aws_accounts=[], role_mappings={}, settings={}, github_installation_ids=[], cognito_client_ids=[]
                ),
                Department(id="dept-eng", org_id="org-acme", name="Engineering"),
                Team(id="team-eng", org_id="org-acme", department_id="dept-eng", name="Engineering"),
                User(id="alice", org_id="org-acme", team_id="team-eng", email="alice@example.test"),
                User(id="bob", org_id="org-acme", team_id="team-eng", email="bob@example.test"),
                TenantMembership(id="tenant-alice", tenant_id="org-acme", user_id="alice", is_active=True),
                TeamMembership(id="team-alice", org_id="org-acme", user_id="alice", team_id="team-eng", is_primary=True),
                ToolEntitlement(org_id="org-acme", team_id="", tool_name="atlassian.get_jira_issue", enabled=True),
                ToolAdapterActivation(group=RELEASE["group"], status="active", release=dict(RELEASE)),
            ]
        )
        credential = UserCredential(
            id="credential-alice",
            org_id="org-acme",
            user_id="alice",
            service="atlassian-mcp",
            credential_type="oauth_token",
            provider="agentcore-identity",
            label="Atlassian MCP OAuth",
            secret_arn="agentcore-identity:adp-tools-dev-atlassian-mcp-oauth-user:atlassian-mcp",
            scopes={"oauth_scopes": SCOPES},
            strict=True,
            agent_consent=True,
        )
        db.add(credential)
        await db.flush()
        binding = OAuthConnectionBinding(
            credential_id=credential.id,
            org_id="org-acme",
            user_id="alice",
            provider="atlassian-mcp",
            revision="revision-1",
            credential_digest=credential_digest(credential),
            provider_account_id="provider-alice",
            observed_scopes=SCOPES,
            observed_resources=[{"site_id": "site-1", "scopes": SCOPES}],
            selected_site_id="site-1",
            verified_at=datetime.now(UTC),
        )
        db.add(binding)
        await db.commit()
        app = FastAPI()
        app.include_router(tool_adapter_authority.router)

        async def get_session():
            yield db

        async def iam(request: Request):
            request.state.token_context = SimpleNamespace(
                auth_source="iam",
                user_id="adapter",
                scope="internal",
                org_id="__adapter__",
                credential_scopes={"tools:adapter:authorize", "tools:adapter:dispatch", "internal:cross-tenant"},
            )

        app.dependency_overrides[get_db] = get_session
        app.dependency_overrides[verify_internal_or_irsa] = iam
        monkeypatch.setattr(tool_adapter_authority, "verified_caller_identity", lambda request: ADAPTER_ROLE)
        monkeypatch.setattr(
            tool_adapter_authority,
            "get_settings",
            lambda: SimpleNamespace(
                atlassian_identity_compatibility_verified=True,
                oauth_workload_name="adp-tools-dev-oauth-user",
            ),
        )
        monkeypatch.setattr(agent_routes, "get_agent_runtime", lambda: SimpleNamespace(store=SimpleNamespace(table="fixture", client=MagicMock())))
        monkeypatch.setattr(
            tools_knowledge.ToolsPolicyStore,
            "get",
            lambda self, **kwargs: {
                "status": "active",
                "consent_mode": "explicit",
                "allowed_tools": ["atlassian.get_jira_issue"],
                "consented_tools": ["atlassian.get_jira_issue"],
                "tool_max_cost_usd": {"atlassian.get_jira_issue": "1.00"},
                "revision": 1,
            },
        )
        monkeypatch.setenv("ADP_TOOL_ADAPTER_OBSERVE_URL", "https://adapter.example.test/internal/v1/tool-adapters/observe")
        monkeypatch.setenv("ADP_TOOL_ADAPTER_ASSERTION_KEY_ARN", KEY)
        monkeypatch.setenv("ADP_TOOL_ADAPTER_CORE_ROLE_ARN", "arn:aws:iam::123456789012:role/adp-core")
        monkeypatch.setenv("ADP_TOOL_ADAPTER_ADAPTER_ROLE_ARN", ADAPTER_ROLE)
        monkeypatch.setenv("ADP_TOOL_ADAPTER_RELEASE", json.dumps(RELEASE))
        monkeypatch.setenv("ADP_TOOLS_FACADE_ROLE_ARN", FACADE_ROLE)
        monkeypatch.setenv("ADP_TOOLS_ASSERTION_KEY_ARN", KEY)
        kms = MagicMock()
        kms.verify.side_effect = lambda **kwargs: {
            "SignatureValid": kwargs["KeyId"] == KEY
            and hmac.compare_digest(kwargs["Signature"], hmac.digest(b"fixture-key", kwargs["Message"], "sha256"))
        }
        monkeypatch.setattr(tool_adapter_authority.boto3, "client", lambda name: kms if name == "kms" else None)
        yield TestClient(app, raise_server_exceptions=True), db, credential, binding, kms
    await engine.dispose()


def request_body(*, claims_update=None, release=None, connection=None, operation="get_jira_issue"):
    now = int(time.time())
    release = dict(release or RELEASE)
    claims = {
        "audience": "tool-adapters:authorize",
        "purpose": "tool_call",
        "connector": "atlassian",
        "caller_role_arn": FACADE_ROLE,
        "method": "tools/call",
        "tool": "atlassian___" + operation,
        "rpc_id": "operation-1",
        "receipt_id": "receipt-1",
        "arguments_sha256": hashlib.sha256(canonical({"issue": "ADP-1"})).hexdigest(),
        "adapter_release": release,
        "principal": {"user_id": "alice", "tenant_id": "org-acme", "team_id": "team-eng"},
        "root_human_id": "alice",
        "connection": connection or {"id": "credential-alice", "revision": "revision-1", "site_id": "site-1"},
        "issued_at": now,
        "expires_at": now + 15,
    }
    claims.update(claims_update or {})
    signature = hmac.digest(b"fixture-key", canonical(claims), "sha256")
    return {
        "schema_version": "1.0",
        "purpose": "tool_call",
        "connector": "atlassian",
        "operation": operation,
        "binding": {"operation_id": "operation-1", "receipt_id": "receipt-1", "payload_sha256": claims["arguments_sha256"], "release": release},
        "signed_assertion": encode(canonical({"claims": claims, "signature": encode(signature)})),
        "deadline_at_ms": int(time.time() * 1000) + 5000,
    }


@pytest.mark.asyncio
async def test_signed_observation_admission_denies_foreign_owner_and_superseded_attempt(authority):
    from src.shared.models.vault import OAuthConnectionAttempt

    client, db, credential, binding, kms = authority
    original_iam = client.app.dependency_overrides[verify_internal_or_irsa]

    async def observation_iam(request: Request):
        await original_iam(request)
        request.state.token_context.credential_scopes.add("tools:adapter:observe")

    client.app.dependency_overrides[verify_internal_or_irsa] = observation_iam
    attempt = OAuthConnectionAttempt(
        state_digest="f" * 64,
        org_id="org-acme",
        user_id="alice",
        provider="atlassian-mcp",
        session_uri="opaque-session",
        requested_scopes=SCOPES,
        connection_snapshot={
            "credential_sha256": credential_digest(credential),
            "binding_revision": binding.revision,
            "config_revision": "c" * 64,
        },
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        identity_completed_at=datetime.now(UTC),
    )
    db.add(attempt)
    await db.commit()

    def signed_request(owner):
        deadline = int(time.time() * 1000) + 5000
        binding_claim = {
            "operation_id": attempt.state_digest,
            "receipt_id": attempt.state_digest,
            "payload_sha256": hashlib.sha256(
                canonical(
                    {
                        "owner": owner,
                        "tenant": "org-acme",
                        "attempt": attempt.state_digest,
                    }
                )
            ).hexdigest(),
            "release": RELEASE,
        }
        claims = {
            "audience": "tool-adapters:observe",
            "caller_role_arn": "arn:aws:iam::123456789012:role/adp-core",
            "purpose": "connection_observe",
            "user_id": owner,
            "tenant_id": "org-acme",
            "attempt_id": attempt.state_digest,
            "config_revision": "c" * 64,
            "binding": binding_claim,
            "deadline_at_ms": deadline,
        }
        return {
            "schema_version": "1.0",
            "purpose": "connection_observe",
            "connector": "atlassian",
            "operation": "observe",
            "binding": binding_claim,
            "signed_assertion": encode(
                canonical(
                    {
                        "claims": claims,
                        "signature": encode(hmac.digest(b"fixture-key", canonical(claims), "sha256")),
                    }
                )
            ),
            "deadline_at_ms": deadline,
        }

    allowed = client.post("/internal/v1/tool-adapters/authorize", json=signed_request("alice"))
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["identity"]["canonical_user_id"] == "alice"
    assert allowed.json()["context"]["connection_id"] is None
    foreign = client.post("/internal/v1/tool-adapters/authorize", json=signed_request("bob"))
    assert foreign.status_code == 403, foreign.text
    attempt.superseded_at = datetime.now(UTC)
    await db.commit()
    stale = client.post("/internal/v1/tool-adapters/authorize", json=signed_request("alice"))
    assert stale.status_code == 403, stale.text
    assert kms.verify.call_count == 3


@pytest.mark.asyncio
async def test_atlassian_tool_admission_resolves_signed_owner_policy_site_and_identity(authority, monkeypatch):
    client, _, _, _, kms = authority
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / "modules/tools"))
    from adp_tools.adapter_contracts import Admission, AuthorizeRequest

    response = client.post("/internal/v1/tool-adapters/authorize", json=AuthorizeRequest.model_validate(request_body()).model_dump())
    assert response.status_code == 200, response.text
    admission = response.json()
    Admission.model_validate(admission)
    assert admission["purpose"] == "tool_call" and admission["context"] == {
        "tenant_id": "org-acme",
        "canonical_user_id": "alice",
        "connection_id": "credential-alice",
        "binding_revision": "revision-1",
        "site_id": "site-1",
        "scopes": SCOPES,
    }
    assert admission["identity"]["canonical_user_id"] == "alice"
    assert "token" not in response.text.lower() and "provider-alice" not in response.text
    assert kms.verify.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    ["purpose", "role", "transport_role", "owner", "site", "receipt", "generation", "new_generation", "reconnect", "fenced", "scope", "policy"],
)
async def test_atlassian_tool_admission_denies_stale_or_substituted_authority(authority, change, monkeypatch):
    client, db, credential, binding, kms = authority
    body = request_body()
    if change == "purpose":
        body = request_body(claims_update={"purpose": "connection_observe"})
    elif change == "role":
        body = request_body(claims_update={"caller_role_arn": ADAPTER_ROLE})
    elif change == "transport_role":
        monkeypatch.setattr(tool_adapter_authority, "verified_caller_identity", lambda request: FACADE_ROLE)
    elif change == "owner":
        body = request_body(claims_update={"principal": {"user_id": "bob", "tenant_id": "org-acme", "team_id": "team-eng"}, "root_human_id": "bob"})
    elif change == "site":
        body = request_body(connection={"id": "credential-alice", "revision": "revision-1", "site_id": "site-2"})
    elif change == "receipt":
        body["binding"]["receipt_id"] = "another-receipt"
    elif change == "generation":
        changed_release = {**RELEASE, "group_generation": 2}
        body = request_body(release=changed_release)
    elif change == "new_generation":
        activation = await db.get(ToolAdapterActivation, RELEASE["group"])
        activation.release = {**RELEASE, "group_generation": 2}
        await db.commit()
    elif change == "reconnect":
        binding.revision = "revision-2"
        await db.commit()
    elif change == "fenced":
        activation = await db.get(ToolAdapterActivation, RELEASE["group"])
        activation.status = "fenced"
        await db.commit()
    elif change == "scope":
        binding.observed_resources = [{"site_id": "site-1", "scopes": []}]
        await db.commit()
    elif change == "policy":
        monkeypatch.setattr(
            tools_knowledge.ToolsPolicyStore,
            "get",
            lambda self, **kwargs: {
                "status": "active",
                "consent_mode": "explicit",
                "allowed_tools": [],
                "consented_tools": [],
                "tool_max_cost_usd": {},
                "revision": 2,
            },
        )
    response = client.post("/internal/v1/tool-adapters/authorize", json=body)
    assert response.status_code == 403, (change, response.text)
    assert "accessToken" not in response.text and "provider-alice" not in response.text


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["absent_group", "revoked_member", "invalid_contract", "expired", "invalid_shape", "missing_receipt", "bad_digest"]
)
async def test_atlassian_tool_admission_fails_closed_before_dispatch(authority, change):
    client, db, _, _, kms = authority
    body = request_body()
    if change == "absent_group":
        await db.delete(await db.get(ToolAdapterActivation, RELEASE["group"]))
        await db.commit()
    elif change == "revoked_member":
        member = await db.get(TenantMembership, "tenant-alice")
        member.is_active = False
        await db.commit()
    elif change == "invalid_contract":
        body["binding"]["release"]["contract_version"] = "2.0"
    elif change == "expired":
        body["deadline_at_ms"] = 1
    elif change == "invalid_shape":
        body["binding"]["extra"] = "untrusted"
    elif change == "missing_receipt":
        body = request_body(claims_update={"receipt_id": ""})
        body["binding"]["receipt_id"] = ""
    elif change == "bad_digest":
        body = request_body(claims_update={"arguments_sha256": "not-a-sha256"})
    response = client.post("/internal/v1/tool-adapters/authorize", json=body)
    assert response.status_code == 403, (change, response.text)
    assert "credential-alice" not in response.text


def dispatch_body(admission):
    return {
        "schema_version": "1.0",
        "admission_id": admission["admission_id"],
        "binding": admission["binding"],
        "binding_revision": admission["context"]["binding_revision"],
    }


@pytest.mark.asyncio
async def test_adapter_dispatch_consumes_one_receipt_and_rejects_replay(authority, monkeypatch):
    client, db, _, _, kms = authority
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / "modules/tools"))
    from adp_tools.adapter_contracts import Admission, DispatchReceipt, DispatchRequest

    admission = Admission.model_validate(client.post("/internal/v1/tool-adapters/authorize", json=request_body()).json())
    request = DispatchRequest.model_validate(dispatch_body(admission.model_dump())).model_dump()
    response = client.post("/internal/v1/tool-adapters/dispatch", json=request)
    assert response.status_code == 200, response.text
    DispatchReceipt.model_validate(response.json())
    assert response.json()["admission_id"] == admission.admission_id
    replay = client.post("/internal/v1/tool-adapters/dispatch", json=request)
    assert replay.status_code == 403
    duplicate = client.post("/internal/v1/tool-adapters/authorize", json=request_body()).json()
    assert duplicate["admission_id"] != admission.admission_id
    assert client.post("/internal/v1/tool-adapters/dispatch", json=dispatch_body(duplicate)).status_code == 409
    from src.shared.models.vault import OAuthToolReceipt

    receipt = await db.get(OAuthToolReceipt, admission.admission_id)
    assert receipt.consumed_at is not None and receipt.authorization["binding"] == admission.binding.model_dump()
    assert all("token" not in str(item).lower() for item in (receipt.authorization, response.json()))


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["fenced", "new_generation", "reconnect", "site", "consent", "changed_receipt", "changed_revision"])
async def test_adapter_dispatch_rechecks_generation_and_owner_before_receipt(authority, change):
    client, db, credential, binding, kms = authority
    admission = client.post("/internal/v1/tool-adapters/authorize", json=request_body()).json()
    assert "admission_id" in admission
    request = dispatch_body(admission)
    if change == "fenced":
        activation = await db.get(ToolAdapterActivation, RELEASE["group"])
        activation.status = "fenced"
        await db.commit()
    elif change == "new_generation":
        activation = await db.get(ToolAdapterActivation, RELEASE["group"])
        activation.release = {**RELEASE, "group_generation": 2}
        await db.commit()
    elif change == "reconnect":
        binding.revision = "revision-2"
        await db.commit()
    elif change == "site":
        binding.selected_site_id = "site-2"
        await db.commit()
    elif change == "consent":
        credential.agent_consent = False
        await db.commit()
    elif change == "changed_receipt":
        request["binding"]["receipt_id"] = "replay"
    elif change == "changed_revision":
        request["binding_revision"] = "revision-2"
    response = client.post("/internal/v1/tool-adapters/dispatch", json=request)
    assert response.status_code == 403, (change, response.text)
    from src.shared.models.vault import OAuthToolReceipt

    receipt = await db.get(OAuthToolReceipt, admission["admission_id"])
    assert receipt.consumed_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["registry_scope", "transport_role", "malformed_receipt"])
async def test_adapter_dispatch_denies_untrusted_transport_or_corrupt_receipt(authority, monkeypatch, change):
    from src.shared.models.vault import OAuthToolReceipt

    client, db, _, _, _ = authority
    admission = client.post("/internal/v1/tool-adapters/authorize", json=request_body()).json()
    receipt = await db.get(OAuthToolReceipt, admission["admission_id"])
    if change == "registry_scope":
        original = client.app.dependency_overrides[verify_internal_or_irsa]

        async def ungranted(request: Request):
            await original(request)
            request.state.token_context.credential_scopes.discard("tools:adapter:dispatch")

        client.app.dependency_overrides[verify_internal_or_irsa] = ungranted
    elif change == "transport_role":
        monkeypatch.setattr(tool_adapter_authority, "verified_caller_identity", lambda request: FACADE_ROLE)
    else:
        receipt.authorization = {**receipt.authorization, "expires_at": "not-a-timestamp"}
        await db.commit()
    refused = client.post("/internal/v1/tool-adapters/dispatch", json=dispatch_body(admission))
    assert refused.status_code == 403, refused.text
    assert (await db.get(OAuthToolReceipt, admission["admission_id"])).consumed_at is None


@pytest.mark.asyncio
async def test_adapter_consumer_rechecks_core_dispatch_through_schema_validated_transport(authority, monkeypatch):
    import httpx
    from fastapi import HTTPException

    client, db, _, _, _ = authority
    root = Path(__file__).resolve().parents[4]
    monkeypatch.syspath_prepend(str(root / "modules/tools/adapters"))
    monkeypatch.syspath_prepend(str(root / "modules/tools"))
    from adp_tools.adapter_contracts import Admission
    from tool_adapters import dispatch
    from tool_adapters.config import AdapterConfiguration

    config = AdapterConfiguration.model_validate(
        {
            "schema_version": "1.0",
            "mode": "observation",
            "release": RELEASE,
            "observation": {
                "core_authorize_url": "https://core.example.test/internal/v1/tool-adapters/authorize",
                "core_role_arn": "arn:aws:iam::123456789012:role/adp-core",
                "assertion_key_arn": KEY,
                "edge_provenance_sha256": "c" * 64,
                "identity_workload": "adp-tools-dev-atlassian-mcp-oauth-user",
                "identity_provider": "adp-tools-dev-atlassian-mcp-user",
                "config_revision": "a" * 64,
                "subject_schema_sha256": "b" * 64,
                "sites_schema_sha256": "c" * 64,
            },
        }
    )
    admission = Admission.model_validate(client.post("/internal/v1/tool-adapters/authorize", json=request_body()).json())
    monkeypatch.setattr(dispatch, "_sign_dispatch", lambda url, payload: {"content-type": "application/json"})
    native_post = httpx.AsyncClient.post

    async def core_post(self, url, *, content, headers):
        assert url == "https://core.example.test/internal/v1/tool-adapters/dispatch"
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=client.app), base_url="https://core.example.test") as forwarded:
            return await native_post(forwarded, url, content=content, headers=headers)

    monkeypatch.setattr(dispatch.httpx.AsyncClient, "post", core_post)
    receipt = await dispatch.consume_dispatch(admission, config)
    assert receipt.admission_id == admission.admission_id
    with pytest.raises(HTTPException) as replay:
        await dispatch.consume_dispatch(admission, config)
    assert replay.value.status_code == 503
    activation = await db.get(ToolAdapterActivation, RELEASE["group"])
    activation.status = "fenced"
    await db.commit()
    with pytest.raises(HTTPException) as fenced:
        await dispatch.consume_dispatch(admission, config)
    assert fenced.value.status_code == 503


@pytest.mark.asyncio
async def test_disconnect_fences_fresh_admission_and_existing_dispatch_even_with_provider_outage(authority, monkeypatch):
    from unittest.mock import AsyncMock

    from sqlalchemy import select

    from src.auth import atlassian_mcp_routes
    from src.auth.middleware import get_current_user_context
    from src.shared.models.audit import AuditLog
    from tests.auth.test_connections_routes import caller

    client, db, credential, binding, _ = authority
    client.app.include_router(atlassian_mcp_routes.router)
    client.app.dependency_overrides[get_current_user_context] = lambda: caller("alice")
    provider = AsyncMock(side_effect=RuntimeError("provider unavailable"))
    monkeypatch.setattr(atlassian_mcp_routes, "observe_connection", provider)
    admission = client.post("/internal/v1/tool-adapters/authorize", json=request_body())
    assert admission.status_code == 200, admission.text
    path = "/auth/connections/atlassian-mcp"
    assert client.delete(path).status_code == 409
    stale = client.request("DELETE", path, json={"connection_revision": "stale-revision"})
    assert stale.status_code == 409
    assert await db.get(UserCredential, credential.id) is not None
    response = client.request("DELETE", path, json={"connection_revision": binding.revision})
    assert response.status_code == 200, response.text
    assert response.json()["revocation_complete"] is False
    assert response.json()["provider_token_revocation"] == "not_attempted"
    db.expire_all()
    assert await db.get(UserCredential, credential.id) is None
    assert await db.get(OAuthConnectionBinding, credential.id) is None
    denied = client.post("/internal/v1/tool-adapters/authorize", json=request_body())
    assert denied.status_code == 403, denied.text
    dispatch = client.post("/internal/v1/tool-adapters/dispatch", json=dispatch_body(admission.json()))
    assert dispatch.status_code == 403, dispatch.text
    provider.assert_not_awaited()
    repeated = client.request("DELETE", path, json={"connection_revision": binding.revision})
    assert repeated.status_code == 200, repeated.text
    events = (await db.scalars(select(AuditLog).where(AuditLog.event_type == "oauth_connection_disconnected"))).all()
    assert len(events) == 1 and events[0].actor_id == "alice"

    from datetime import timedelta

    from src.shared.models.vault import OAuthConnectionAttempt

    pending = OAuthConnectionAttempt(
        state_digest="f" * 64,
        org_id="org-acme",
        user_id="alice",
        provider="atlassian-mcp",
        session_uri="opaque-session",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
        identity_completion_started_at=datetime.now(UTC),
        identity_completed_at=datetime.now(UTC),
    )
    db.add(pending)
    await db.commit()
    pending_id = pending.state_digest
    cancelled = client.delete(path)
    assert cancelled.status_code == 200, cancelled.text
    db.expire_all()
    assert (await db.get(OAuthConnectionAttempt, pending_id)).superseded_at is not None
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_two_user_callback_replay_and_release_fence_through_real_admission_routes(authority, monkeypatch, record_property):
    from unittest.mock import AsyncMock

    from src.auth.middleware import get_current_user_context
    from src.shared.identity.oauth_setup import get_oauth_setup
    from src.shared.models.vault import OAuthToolReceipt
    from tests.auth.test_connections_routes import caller

    client, db, credential, binding, _ = authority
    client.app.include_router(atlassian_mcp_routes.router)
    client.app.dependency_overrides[get_current_user_context] = lambda: caller("alice")
    setup = SimpleNamespace(
        settings=SimpleNamespace(oauth_workload_name="adp-tools-dev-oauth-user", atlassian_identity_compatibility_verified=True),
        secret_store=object(),
        atlassian_mcp_status=lambda **kwargs: {"status": "ready"},
    )
    client.app.dependency_overrides[get_oauth_setup] = lambda: setup
    identity = MagicMock()
    identity.get_workload_access_token_for_user_id.return_value = {"workloadAccessToken": "workload-sentinel"}
    identity.get_resource_oauth2_token.return_value = {
        "sessionStatus": "IN_PROGRESS",
        "authorizationUrl": "https://example.test/consent",
        "sessionUri": "opaque-session",
    }
    client.app.dependency_overrides[atlassian_mcp_routes.get_identity_client] = lambda: identity
    monkeypatch.setattr(atlassian_mcp_routes, "read_tenant_policy_observation", AsyncMock(return_value="allowed"))
    monkeypatch.setattr(
        atlassian_mcp_routes,
        "atlassian_mcp_config",
        lambda settings, secret_store: {"return_url": "https://example.test/api/auth/connections/atlassian-mcp/return", "metadata_sha256": "c" * 64},
    )
    observation = AsyncMock(
        side_effect=lambda *, attempt, user_id, tenant_id: SimpleNamespace(
            attempt_id=attempt.state_digest,
            config_revision="c" * 64,
            purpose="connection_observe",
            provider_user_id="provider-alice",
            sites=(SimpleNamespace(site_id="site-1", scopes=tuple(SCOPES[:2])),),
            granted_scopes=atlassian_mcp_routes.SCOPES,
        )
    )
    monkeypatch.setattr(atlassian_mcp_routes, "observe_connection", observation)

    admitted = client.post("/internal/v1/tool-adapters/authorize", json=request_body())
    assert admitted.status_code == 200, admitted.text
    old_revision = binding.revision
    start = client.post(
        "/auth/connections/atlassian-mcp/start",
        json={
            "capability_set": "reads",
            "reconnect_revision": old_revision,
        },
    )
    assert start.status_code == 200, start.text
    callback = {"state": start.json()["state"], "session_uri": start.json()["session_uri"]}
    client.app.dependency_overrides[get_current_user_context] = lambda: caller("bob")
    foreign = client.post("/auth/connections/atlassian-mcp/complete", json=callback)
    assert foreign.status_code == 403
    identity.complete_resource_token_auth.assert_not_called()
    observation.assert_not_awaited()
    client.app.dependency_overrides[get_current_user_context] = lambda: caller("alice")
    completed = client.post("/auth/connections/atlassian-mcp/complete", json=callback)
    assert completed.status_code == 201, completed.text
    assert completed.json()["id"] == credential.id and completed.json()["revision"] != old_revision
    replay = client.post("/auth/connections/atlassian-mcp/complete", json=callback)
    assert replay.status_code == 403
    identity.complete_resource_token_auth.assert_called_once()
    observation.assert_awaited_once()

    stale = client.post("/internal/v1/tool-adapters/dispatch", json=dispatch_body(admitted.json()))
    assert stale.status_code == 403, stale.text
    old_receipt = await db.get(OAuthToolReceipt, admitted.json()["admission_id"])
    assert old_receipt.consumed_at is None
    assert client.post("/internal/v1/tool-adapters/authorize", json=request_body()).status_code == 403
    fresh = client.post(
        "/internal/v1/tool-adapters/authorize",
        json=request_body(
            connection={
                "id": credential.id,
                "revision": completed.json()["revision"],
                "site_id": "site-1",
            }
        ),
    )
    assert fresh.status_code == 200, fresh.text
    activation = await db.get(ToolAdapterActivation, RELEASE["group"])
    activation.status = "fenced"
    await db.commit()
    refused = client.post("/internal/v1/tool-adapters/dispatch", json=dispatch_body(fresh.json()))
    assert refused.status_code == 403, refused.text
    assert (await db.get(OAuthToolReceipt, fresh.json()["admission_id"])).consumed_at is None
    assert (
        client.post(
            "/internal/v1/tool-adapters/authorize",
            json=request_body(
                connection={
                    "id": credential.id,
                    "revision": completed.json()["revision"],
                    "site_id": "site-1",
                }
            ),
        ).status_code
        == 403
    )
    identity.complete_resource_token_auth.assert_called_once()
    observation.assert_awaited_once()
    record_property(
        "identity_observation",
        json.dumps(
            {
                "owner": "alice",
                "foreign_status": foreign.status_code,
                "callback_status": completed.status_code,
                "replay_status": replay.status_code,
                "old_dispatch_status": stale.status_code,
                "fenced_dispatch_status": refused.status_code,
                "fresh_admission_status": fresh.status_code,
                "fenced_admission_status": 403,
                "old_attempt": start.json()["attempt_id"],
                "generation": RELEASE["group_generation"],
                "provider_calls": identity.complete_resource_token_auth.call_count,
            }
        ),
    )
