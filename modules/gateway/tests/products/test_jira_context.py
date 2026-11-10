"""Current membership, credential rotation and pagination govern shared Jira reads."""

from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from sqlalchemy import delete, select

from src.auth import atlassian_system_routes as admin
from src.auth.dependencies import get_current_user
from src.products import jira_context as context
from src.products.jira_context_contract import JiraContextQuery
from src.products.models import Product, ProductProjectBinding, ProductSourceBinding, Project
from src.shared.database import get_db
from src.shared.models.atlassian_system import AtlassianSystemConnection, AtlassianSystemKey
from src.shared.models.base import utcnow
from src.shared.models.onboarding import TenantMembership
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import UserCredential
from tests.auth.test_connections_routes import caller
from tests.auth.test_connections_routes import session as connection_session

session = connection_session


@pytest.fixture
async def setup(session, monkeypatch):
    monkeypatch.setenv("ADP_TOOLS_ATLASSIAN_SYSTEM_ENABLED", "true")
    monkeypatch.setattr(admin, "get_settings", lambda: SimpleNamespace(oauth_workload_name="adp-tools-test-oauth-user"))
    session.add_all(
        [
            TenantMembership(tenant_id="org-acme", user_id="user-alice", role="member"),
            TeamMembership(org_id="org-acme", user_id="user-alice", team_id="team-eng"),
            Product(
                tenant_id="org-acme",
                id="product-a",
                name="Example",
                purpose="Test",
                intended_users=[],
                owner_user_id="user-alice",
                team_id="team-eng",
                starting_point="existing",
                created_by="user-alice",
            ),
            Project(tenant_id="org-acme", id="project-a", name="App", owner_user_id="user-alice"),
        ]
    )
    await session.flush()
    session.add(ProductProjectBinding(tenant_id="org-acme", id="binding", product_id="product-a", project_id="project-a", provenance={}))
    await session.commit()
    monkeypatch.setattr(admin, "provision_key", AsyncMock())
    monkeypatch.setattr(admin, "remove_key", AsyncMock())
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(return_value={"account_id": "service-account", "schemas": {"listJiraProjects": {}}}))
    actor = caller().model_copy(update={"is_admin": True})
    body = admin.ConnectSystem(
        label="Shared",
        site_id="12345678-1234-1234-1234-123456789abc",
        api_key="secret-value",
        expires_at=utcnow() + timedelta(days=30),
        product_ids=["product-a"],
    )
    saved = await admin.save_connection(body, actor, session)
    return actor, body, saved


async def bind(session, monkeypatch, setup):
    actor, _, saved = setup
    monkeypatch.setattr(context, "adapter_read", AsyncMock(return_value={"data": {"values": [{"id": "100", "key": "APP", "name": "App"}]}}))
    source = await context.select_source(
        "product-a",
        "project-a",
        context.JiraSourceInput(connection_id=saved["id"], jira_project_id="100", jira_project_key="APP", share_with_product=True),
        actor,
        session,
    )
    return JiraContextQuery(product_id="product-a", project_id="project-a", source_id=source["id"], view="issues")


async def test_setup_stores_only_identity_reference_and_org_owner(session, setup):
    _, _, saved = setup
    credential, connection = await admin.current_system(session, saved["id"], "org-acme", "product-a")
    assert credential.owner_scope == "org" and credential.provider == "agentcore-identity"
    assert credential.secret_arn.endswith(connection.provider_name)
    assert "secret-value" not in repr(credential.__dict__)
    assert await session.scalar(select(AtlassianSystemKey.provider_name)) == connection.provider_name
    for tenant, product in [("other-tenant", "product-a"), ("org-acme", "other-product")]:
        with pytest.raises(HTTPException) as error:
            await admin.current_system(session, saved["id"], tenant, product)
        assert error.value.status_code == 404


async def test_product_connections_expose_current_adapter_revision(session, setup):
    actor, _, saved = setup
    connection = await session.get(AtlassianSystemConnection, saved["id"])
    for method in ("service_account", "forge_app"):
        connection.connection_method = method
        await session.commit()
        listing = await context.product_connections("product-a", "project-a", actor, session)
        selected = [item for item in listing["connections"] if item["id"] == saved["id"]]
        assert len(selected) == 1
        assert selected[0]["revision"] == saved["revision"]
        assert selected[0]["site_id"] == connection.site_id
        assert selected[0]["connection_method"] == method
    connection.revision = "rotated"
    await session.commit()
    listing = await context.product_connections("product-a", "project-a", actor, session)
    assert next(item for item in listing["connections"] if item["id"] == saved["id"])["revision"] == "rotated"


async def test_rotation_verifies_before_switch_and_preserves_old_key_on_failure(session, setup, monkeypatch):
    actor, body, saved = setup
    replacement = body.model_copy(update={"expected_revision": saved["revision"]})
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(side_effect=RuntimeError("provider failed")))
    with pytest.raises(HTTPException):
        await admin.save_connection(replacement, actor, session, saved["id"])
    _, current = await admin.current_system(session, saved["id"], "org-acme", "product-a")
    assert current.revision == saved["revision"] and current.status == "ready"
    failed_provider = admin.provision_key.call_args.args[1]
    admin.remove_key.assert_awaited_once_with(failed_provider)
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(return_value={"account_id": "service-account", "schemas": {}}))
    rotated = await admin.save_connection(replacement, actor, session, saved["id"])
    assert rotated["revision"] != saved["revision"]
    assert admin.remove_key.await_count == 2
    with pytest.raises(HTTPException) as error:
        await admin.save_connection(replacement, actor, session, saved["id"])
    assert error.value.status_code == 409


async def test_sources_require_live_membership_and_do_not_follow_project_reassignment(session, setup, monkeypatch):
    query = await bind(session, monkeypatch, setup)
    actor = caller()
    assert len(await context.sources(session, actor, "product-a", "project-a")) == 1
    binding = await session.scalar(select(ProductSourceBinding))
    binding.desired = {**binding.desired, "product_id": "some-other-product"}
    await session.commit()
    assert await context.sources(session, actor, "product-a", "project-a") == []
    binding.desired = {**binding.desired, "product_id": "product-a"}
    await session.execute(delete(TeamMembership).where(TeamMembership.user_id == actor.user_id))
    await session.commit()
    context.adapter_read.reset_mock()
    with pytest.raises(HTTPException):
        await context.read_context(session, actor, query)
    context.adapter_read.assert_not_awaited()


@pytest.mark.parametrize(
    "kind,method,tool",
    [
        ("boards", "service_account", "listJiraBoards"),
        ("boards", "forge_app", "jira:boards"),
        ("projects", "service_account", "listJiraProjects"),
        ("projects", "forge_app", "jira:projects"),
    ],
)
@pytest.mark.parametrize(
    "change",
    [
        None,
        "missing_capability",
        "unsupported_method",
        "wrong_tool",
        "missing_tool",
        "changed_revision",
        "changed_site",
        "changed_method",
        "changed_schema",
        "revoked",
    ],
)
async def test_discovery_requires_current_method_and_capability_after_read(session, setup, monkeypatch, kind, method, tool, change):
    actor, _, saved = setup
    connection = await session.get(AtlassianSystemConnection, saved["id"])
    connection.connection_method = "unknown" if change == "unsupported_method" else method
    connection.schemas = {} if change == "missing_capability" else {tool: {}}
    await session.commit()

    async def adapter_read(*_):
        if change == "changed_revision":
            connection.revision = "changed-revision"
        elif change == "changed_site":
            connection.site_id = "87654321-1234-1234-1234-123456789abc"
        elif change == "changed_method":
            connection.connection_method = "forge_app" if method == "service_account" else "service_account"
        elif change == "changed_schema":
            connection.schemas = {tool: {"changed": True}}
        elif change == "revoked":
            connection.status = "disconnected"
        if change in {"changed_revision", "changed_site", "changed_method", "changed_schema", "revoked"}:
            await session.commit()
        result = {"data": {"values": []}, "upstream_tool": "jira:issues" if change == "wrong_tool" else tool}
        if change == "missing_tool":
            del result["upstream_tool"]
        return result

    adapter = AsyncMock(side_effect=adapter_read)
    monkeypatch.setattr(context, "adapter_read", adapter)
    if change is None:
        assert await context.discover_resources("product-a", "project-a", saved["id"], kind, "APP", 0, actor, session) == {
            "data": {"values": []},
            "upstream_tool": tool,
        }
        adapter.assert_awaited_once()
        assert adapter.await_args.args[1:] == (kind, {"maxResults": 50, "startAt": 0, "projectKeyOrId" if kind == "boards" else "query": "APP"})
    else:
        with pytest.raises(HTTPException) as error:
            await context.discover_resources("product-a", "project-a", saved["id"], kind, "APP", 0, actor, session)
        assert error.value.status_code == (404 if change == "revoked" else 409)
        expected_error = (
            "jira_system_connection_unavailable"
            if change == "revoked"
            else "jira_connection_changed"
            if change in {"changed_revision", "changed_site", "changed_method", "changed_schema"}
            else "jira_discovery_unavailable"
        )
        assert error.value.detail == {"error": expected_error}
        if change in {"missing_capability", "unsupported_method"}:
            adapter.assert_not_awaited()
        else:
            adapter.assert_awaited_once()


async def test_scoped_jql_cursor_and_deadline_survive_the_roundtrip(session, setup, monkeypatch):
    query = await bind(session, monkeypatch, setup)
    reply = {
        "data": {"issues": [], "nextPageToken": "upstream-secret-cursor", "isLast": False},
        "upstream_tool": "searchJiraIssuesUsingJql",
        "retrieved_at_ms": 1,
    }
    monkeypatch.setattr(context, "adapter_read", AsyncMock(return_value=reply))
    page = await context.read_context(session, caller(), query, deadline_at_ms=12345)
    await session.commit()
    assert "upstream-secret-cursor" not in repr(page)
    assert page["coverage"] == "page" and page["next_cursor"]
    call = context.adapter_read.call_args
    assert call.args[2]["jql"] == "project IN (100) ORDER BY Rank ASC"
    assert call.kwargs["deadline_at_ms"] == 12345
    continuation = query.model_copy(update={"cursor": page["next_cursor"]})
    await context.read_context(session, caller(), continuation)
    assert context.adapter_read.call_args.args[2]["nextPageToken"] == "upstream-secret-cursor"
    with pytest.raises(HTTPException) as error:
        await context.read_context(session, caller(), continuation.model_copy(update={"text": "something else"}))
    assert error.value.status_code == 409
    _, connection = await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")
    connection.revision = "rotated"
    await session.commit()
    with pytest.raises(HTTPException):
        await context.read_context(session, caller(), continuation)


async def test_unlink_and_revoke_take_effect_without_provider_calls(session, setup, monkeypatch):
    query = await bind(session, monkeypatch, setup)
    await context.unlink_source("product-a", "project-a", query.source_id, 1, caller(), session)
    assert await context.sources(session, caller(), "product-a", "project-a") == []
    await admin.disconnect_system_connection(setup[2]["id"], setup[0], session)
    with pytest.raises(HTTPException):
        await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")


async def test_kanban_backlog_is_read_from_provider_but_sprints_are_unavailable(session, setup, monkeypatch):
    query = await bind(session, monkeypatch, setup)
    binding = await session.scalar(select(ProductSourceBinding))
    binding.desired = {**binding.desired, "board_id": 5, "board_type": "kanban"}
    await session.commit()
    result = {"data": {"issues": [{"key": "APP-1"}], "isLast": True}, "retrieved_at_ms": 1}
    monkeypatch.setattr(context, "adapter_read", AsyncMock(return_value=result))
    page = await context.read_context(session, caller(), query.model_copy(update={"view": "backlog"}))
    assert page["data"]["issues"] == [{"key": "APP-1"}]
    assert context.adapter_read.call_args.args[2]["dataset"] == "backlog"
    context.adapter_read.reset_mock()
    with pytest.raises(HTTPException) as error:
        await context.read_context(session, caller(), query.model_copy(update={"view": "sprints"}))
    assert error.value.status_code == 422
    context.adapter_read.assert_not_awaited()


async def test_non_admin_and_invalid_inputs_never_echo_token(session, setup):
    app = FastAPI()
    app.include_router(admin.router)

    async def db():
        yield session

    app.dependency_overrides[get_db] = db
    app.dependency_overrides[get_current_user] = lambda: caller()
    client = TestClient(app)
    payload = {**setup[1].model_dump(mode="json"), "api_key": "do-not-echo", "site_id": "invalid"}
    assert client.post("/auth/connections/atlassian-mcp/system", json=payload).status_code == 403
    app.dependency_overrides[get_current_user] = lambda: setup[0]
    response = client.post("/auth/connections/atlassian-mcp/system", json=payload)
    assert response.status_code == 422 and "do-not-echo" not in response.text


async def test_expired_or_revoked_connections_remain_visible_for_source_removal(session, setup, monkeypatch):
    query = await bind(session, monkeypatch, setup)
    await admin.disconnect_system_connection(setup[2]["id"], setup[0], session)
    listing = await context.list_sources("product-a", "project-a", caller(), session)
    assert listing["sources"][0]["id"] == query.source_id
    assert listing["sources"][0]["available"] is False
    with pytest.raises(HTTPException):
        await context.read_context(session, caller(), query)
    await context.unlink_source("product-a", "project-a", query.source_id, 1, caller(), session)
    assert (await context.list_sources("product-a", "project-a", caller(), session))["sources"] == []


async def test_failed_cleanup_is_journaled_and_can_be_retried(session, setup, monkeypatch):
    saved = setup[2]
    monkeypatch.setattr(admin, "remove_key", AsyncMock(side_effect=RuntimeError("temporarily unavailable")))
    response = await admin.disconnect_system_connection(saved["id"], setup[0], session)
    assert response["provider_cleanup_pending"] is True
    assert await session.scalar(select(AtlassianSystemKey.provider_name))
    with pytest.raises(HTTPException):
        await admin.current_system(session, saved["id"], "org-acme", "product-a")
    monkeypatch.setattr(admin, "remove_key", AsyncMock())
    assert (await admin.disconnect_system_connection(saved["id"], setup[0], session))["provider_cleanup_pending"] is False


async def test_shared_key_does_not_create_an_extra_generic_credential_choice(session, setup):
    from src.auth.vault_service import list_credentials

    assert await list_credentials(session, setup[0]) == []


async def test_admin_can_reverify_changed_schemas_without_resubmitting_key(session, setup, monkeypatch):
    old_revision = setup[2]["revision"]
    admin.provision_key.reset_mock()
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(return_value={"account_id": "service-account", "schemas": {"new": {}}}))
    result = await admin.verify_system_connection(setup[2]["id"], setup[0], session)
    assert result["revision"] != old_revision and result["capabilities"] == ["new"]
    admin.provision_key.assert_not_awaited()


@pytest.fixture
async def pending_setup(session, setup, monkeypatch):
    actor, body, _ = setup
    admin.provision_key.reset_mock()
    admin.remove_key.reset_mock()
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(side_effect=RuntimeError("secret-value provider failure")))
    with pytest.raises(HTTPException) as failure:
        await admin.save_connection(body, actor, session)
    assert failure.value.status_code == 503
    assert failure.value.detail["retry_verification"] is True
    assert "secret-value" not in repr(failure.value.detail)
    return failure.value.detail["connection_id"]


async def test_failed_setup_retains_reference_without_product_access(session, setup, pending_setup):
    credential = await session.get(UserCredential, pending_setup)
    connection = await session.get(AtlassianSystemConnection, pending_setup)
    assert connection.status == "verification_failed" and connection.verified_at is None
    assert connection.provider_account_id is None and connection.schemas == {}
    assert credential.agent_consent is False and credential.strict is True
    assert credential.secret_arn == "agentcore-identity:api-key:" + connection.provider_name
    assert "secret-value" not in repr(credential.__dict__)
    admin.remove_key.assert_not_awaited()
    with pytest.raises(HTTPException) as failure:
        await admin.current_system(session, pending_setup, "org-acme", "product-a")
    assert failure.value.status_code == 404
    listing = await context.product_connections("product-a", "project-a", caller(), session)
    assert pending_setup not in [item["id"] for item in listing["connections"]]
    listing = await admin.list_system_connections(setup[0], session)
    assert next(item for item in listing["connections"] if item["id"] == pending_setup)["status"] == "verification_failed"


async def test_pending_retry_reuses_key_and_grants_access_only_on_success(session, setup, pending_setup, monkeypatch):
    credential = await session.get(UserCredential, pending_setup)
    reference = credential.secret_arn
    admin.provision_key.reset_mock()
    # Another failed verification does not delete or replace the key.
    with pytest.raises(RuntimeError):
        await admin.verify_system_connection(pending_setup, setup[0], session)
    assert credential.agent_consent is False
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(return_value={"account_id": "confirmed-account", "schemas": {"listJiraProjects": {}}}))
    result = await admin.verify_system_connection(pending_setup, setup[0], session)
    assert result["status"] == "ready" and result["account_id"] == "confirmed-account"
    assert result["verified_at"] is not None
    credential, _ = await admin.current_system(session, pending_setup, "org-acme", "product-a")
    assert credential.agent_consent is True and credential.secret_arn == reference
    admin.provision_key.assert_not_awaited()
    admin.remove_key.assert_not_awaited()


@pytest.mark.parametrize("blocker", ["nonadmin", "agent", "tenant", "expired", "revoked", "forge", "reference", "consent"])
async def test_pending_retry_preserves_authority_checks(session, setup, pending_setup, blocker):
    actor = setup[0]
    credential = await session.get(UserCredential, pending_setup)
    connection = await session.get(AtlassianSystemConnection, pending_setup)
    if blocker == "nonadmin":
        actor = actor.model_copy(update={"is_admin": False})
    elif blocker == "agent":
        actor = actor.model_copy(update={"account_type": "agent"})
    elif blocker == "tenant":
        actor = actor.model_copy(update={"org_id": "other-tenant"})
    elif blocker == "expired":
        credential.expires_at = utcnow() - timedelta(seconds=1)
    elif blocker == "revoked":
        connection.status = "revoked"
    elif blocker == "forge":
        connection.connection_method = "forge_app"
    elif blocker == "reference":
        credential.secret_arn = "agentcore-identity:api-key:other"
    elif blocker == "consent":
        credential.agent_consent = True
    await session.commit()
    admin.adapter_read.reset_mock()
    with pytest.raises(HTTPException) as failure:
        await admin.verify_system_connection(pending_setup, actor, session)
    assert failure.value.status_code == (403 if blocker in {"nonadmin", "agent"} else 404)
    admin.adapter_read.assert_not_awaited()


async def test_provision_failure_requires_token_entry_and_legacy_setup_can_be_repaired(session, setup, monkeypatch):
    actor, body, _ = setup
    monkeypatch.setattr(admin, "provision_key", AsyncMock(side_effect=RuntimeError("secret-value")))
    admin.adapter_read.reset_mock()
    with pytest.raises(HTTPException) as failure:
        await admin.save_connection(body, actor, session)
    assert failure.value.detail["retry_verification"] is False
    assert "secret-value" not in repr(failure.value.detail)
    connection_id = failure.value.detail["connection_id"]
    connection = await session.get(AtlassianSystemConnection, connection_id)
    assert connection.status == "unverified"
    admin.adapter_read.assert_not_awaited()
    admin.remove_key.assert_awaited_once_with(connection.provider_name)
    replacement = body.model_copy(update={"expected_revision": connection.revision})
    monkeypatch.setattr(admin, "provision_key", AsyncMock())
    monkeypatch.setattr(admin, "adapter_read", AsyncMock(side_effect=HTTPException(503, detail={"error": "jira_system_verification_incomplete"})))
    with pytest.raises(HTTPException) as failure:
        await admin.save_connection(replacement, actor, session, connection_id)
    assert failure.value.detail == {"error": "jira_system_verification_incomplete", "connection_id": connection_id, "retry_verification": True}
    await session.refresh(connection)
    assert connection.status == "verification_failed" and connection.revision != replacement.expected_revision


async def test_replacing_pending_key_cleans_old_key_and_revoke_cleans_all(session, setup, pending_setup):
    connection = await session.get(AtlassianSystemConnection, pending_setup)
    old_provider = connection.provider_name
    replacement = setup[1].model_copy(update={"expected_revision": connection.revision})
    with pytest.raises(HTTPException) as failure:
        await admin.save_connection(replacement, setup[0], session, pending_setup)
    assert failure.value.detail["retry_verification"] is True
    await session.refresh(connection)
    assert connection.provider_name != old_provider
    admin.remove_key.assert_awaited_once_with(old_provider)
    new_provider = connection.provider_name
    await admin.disconnect_system_connection(pending_setup, setup[0], session)
    assert new_provider in [call.args[0] for call in admin.remove_key.await_args_list]
    assert connection.status == "revoked"


@pytest.mark.parametrize("winner", ["revoke", "ready", "pending"])
async def test_failed_setup_does_not_replace_concurrent_winner(session, setup, monkeypatch, winner):
    async def fail_after_change(candidate, operation):
        current = await session.get(AtlassianSystemConnection, candidate.credential_id)
        if winner == "revoke":
            await admin.disconnect_system_connection(candidate.credential_id, setup[0], session)
        else:
            current.revision = "winning-revision"
            current.provider_name = "winning-provider"
            current.status = "ready" if winner == "ready" else "verification_failed"
            await session.commit()
        raise RuntimeError("verification failed after concurrent change")

    monkeypatch.setattr(admin, "adapter_read", AsyncMock(side_effect=fail_after_change))
    with pytest.raises(HTTPException) as failure:
        await admin.save_connection(setup[1], setup[0], session)
    assert failure.value.detail["retry_verification"] is False
    connection = await session.get(AtlassianSystemConnection, failure.value.detail["connection_id"])
    if winner == "revoke":
        assert connection.status == "revoked"
    else:
        assert connection.revision == "winning-revision" and connection.provider_name == "winning-provider"
    deleted = [call.args[0] for call in admin.remove_key.await_args_list]
    assert admin.provision_key.call_args.args[1] in deleted and "winning-provider" not in deleted


@pytest.mark.parametrize(
    "status,provider_error,expected_status,expected_error",
    [
        (401, "provider_unauthorized", 422, "jira_system_token_rejected"),
        (403, "provider_forbidden", 403, "jira_system_access_denied"),
        (503, "jira_context_unavailable", 503, "jira_system_verification_incomplete"),
        (503, "secret-provider-error", 503, "jira_system_read_failed"),
    ],
)
async def test_adapter_errors_are_safe_and_do_not_end_adp_session(monkeypatch, status, provider_error, expected_status, expected_error):
    monkeypatch.setattr(admin, "observation_settings", lambda: ("https://adapter.test", "key", "role", "release"))
    monkeypatch.setattr(admin, "signed_observation_request", lambda **_: SimpleNamespace(body=b"{}", headers={}))
    client = AsyncMock()
    client.__aenter__.return_value = client
    client.post.return_value = httpx.Response(status, json={"detail": {"error": provider_error, "message": "secret-provider-error"}})
    monkeypatch.setattr(admin.httpx, "AsyncClient", lambda **_: client)
    with pytest.raises(HTTPException) as failure:
        await admin.adapter_read(AtlassianSystemConnection(), "verify")
    assert failure.value.status_code == expected_status
    assert failure.value.detail == {"error": expected_error}


@pytest.mark.asyncio
async def test_shared_jira_source_is_visible_only_with_current_product_connection_and_pinned_selection(session, setup, monkeypatch):
    from src.products import source_routes

    query = await bind(session, monkeypatch, setup)
    binding = await session.scalar(select(ProductSourceBinding))
    _, connection = await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")
    revision = binding.observed["source_revision"]
    assert len(revision) == 64 and binding.observed["connection_revision"] == connection.revision
    grant = SimpleNamespace(
        tenant_id="org-acme",
        product_id="product-a",
        project_id="project-a",
        execution_scope={},
        operations=["source:read"],
        credential_id=setup[2]["id"],
        installation_id=None,
        sources=[
            {
                "tenant_id": "org-acme",
                "project_id": "project-a",
                "source_connection_id": setup[2]["id"],
                "record_type": "tracker",
                "record_id": binding.native_id,
                "record_revision": revision,
            }
        ],
    )
    assert [item.id for item in await source_routes.service_visible_bindings(session, grant)] == [query.source_id]
    grant.credential_id = "other-credential"
    assert await source_routes.service_visible_bindings(session, grant) == []
    grant.credential_id = setup[2]["id"]
    binding.desired = {**binding.desired, "share_with_product": False}
    await session.commit()
    assert await source_routes.service_visible_bindings(session, grant) == []
    binding.desired = {**binding.desired, "share_with_product": True}
    connection.revision = "rotated"
    await session.commit()
    assert await source_routes.service_visible_bindings(session, grant) == []
    connection.revision = binding.observed["connection_revision"]
    binding.namespace = "another-site"
    await session.commit()
    assert await source_routes.service_visible_bindings(session, grant) == []
    binding.namespace = connection.site_id
    binding.observed = {**binding.observed, "stale_after": "2020-01-01T00:00:00+00:00"}
    await session.commit()
    assert await source_routes.service_visible_bindings(session, grant) == []


@pytest.mark.asyncio
async def test_shared_jira_selection_revision_changes_revoke_old_source_grants(session, setup, monkeypatch):
    from src.products.source_routes import allowed_source_ref

    query = await bind(session, monkeypatch, setup)
    binding = await session.scalar(select(ProductSourceBinding))
    previous, generation = binding.observed["source_revision"], binding.generation
    grant = SimpleNamespace(
        tenant_id="org-acme",
        project_id="project-a",
        execution_scope={},
        sources=[
            {
                "tenant_id": "org-acme",
                "project_id": "project-a",
                "source_connection_id": setup[2]["id"],
                "record_type": "tracker",
                "record_id": binding.native_id,
                "record_revision": previous,
            }
        ],
    )
    assert allowed_source_ref(grant, binding) == grant.sources[0]
    monkeypatch.setattr(
        context, "adapter_read", AsyncMock(return_value={"data": {"values": [{"id": "100", "key": "APP", "name": "Changed project"}]}})
    )
    await context.select_source(
        "product-a",
        "project-a",
        context.JiraSourceInput(
            connection_id=setup[2]["id"],
            jira_project_id="100",
            jira_project_key="APP",
            share_with_product=True,
        ),
        setup[0],
        session,
    )
    await session.refresh(binding)
    assert binding.observed["source_revision"] != previous
    assert binding.generation == generation + 1
    assert allowed_source_ref(grant, binding) is None
    assert query.source_id == binding.id


@pytest.mark.asyncio
async def test_shared_jira_source_refuses_rotation_during_provider_observation(session, setup, monkeypatch):
    _, connection = await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")

    async def changed_connection(*args, **kwargs):
        connection.revision = "rotated-during-observation"
        await session.commit()
        return {"data": {"values": [{"id": "100", "key": "APP", "name": "App"}]}}

    monkeypatch.setattr(context, "adapter_read", changed_connection)
    with pytest.raises(HTTPException) as error:
        await context.select_source(
            "product-a",
            "project-a",
            context.JiraSourceInput(
                connection_id=setup[2]["id"],
                jira_project_id="100",
                jira_project_key="APP",
                share_with_product=True,
            ),
            setup[0],
            session,
        )
    assert error.value.status_code == 409
    assert await session.scalar(select(ProductSourceBinding)) is None


@pytest.mark.asyncio
async def test_shared_jira_collection_grant_requires_current_product_and_connection_pins(session, setup, monkeypatch):
    from fastapi import Response

    from src.products.connector_grants import CollectionGrantInput, create_collection_grant
    from src.products.models import ConnectorCell, ConnectorCollectionGrant, ConnectorPolicyRealm

    query = await bind(session, monkeypatch, setup)
    binding = await session.get(ProductSourceBinding, ("org-acme", query.source_id))
    session.add(
        ConnectorPolicyRealm(
            tenant_id="org-acme",
            project_id="project-a",
            id="shared-realm",
            revision=1,
            descriptor_digest="a" * 64,
            descriptor={},
            source_policy_ref="source-private",
            evidence_policy_ref="evidence-private",
        )
    )
    session.add(
        ConnectorCell(
            tenant_id="org-acme",
            project_id="project-a",
            id="shared-cell",
            realm_id="shared-realm",
            realm_revision=1,
            database_ref="controlled-db",
            role_ref="controlled-role",
            object_prefix="controlled/",
            workload_id="registered-worker",
            audience="private",
        )
    )
    await session.commit()
    selection = CollectionGrantInput(
        binding_id=binding.id,
        binding_generation=binding.generation,
        binding_revision=binding.revision,
        cell_id="shared-cell",
        consumer="registered-worker",
        purpose="collection",
    )

    async def grant(key):
        return await create_collection_grant(
            "product-a",
            "project-a",
            selection,
            Response(),
            idempotency_key=key,
            expected_revision=1,
            db=session,
            actor=setup[0],
        )

    issued = await grant("shared-selection-key-123456")
    stored = await session.get(ConnectorCollectionGrant, ("org-acme", issued["id"]))
    assert stored.source_selections[0]["source_connection_id"] == setup[2]["id"]
    assert stored.source_selections[0]["record_revision"] == binding.observed["source_revision"]

    _, connection = await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")
    changes = [
        (connection, "revision", "rotated-connection"),
        (binding, "desired", {**binding.desired, "share_with_product": False}),
        (binding, "namespace", "another-site"),
        (binding, "observed", {**binding.observed, "stale_after": "2020-01-01T00:00:00+00:00"}),
    ]
    for index, (record, field, value) in enumerate(changes):
        original = getattr(record, field)
        setattr(record, field, value)
        await session.commit()
        with pytest.raises(HTTPException) as error:
            await grant(f"changed-selection-key-{index}-123456")
        assert error.value.status_code == 404
        assert len((await session.scalars(select(ConnectorCollectionGrant))).all()) == 1
        setattr(record, field, original)
        await session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "connection_method,location,accepted",
    [
        # Jira board details and the configuration schema/example use distinct
        # location fields. Forge returns the current board-detail location.
        ("forge_app", {"projectId": 100, "projectKey": "APP"}, True),
        ("forge_app", {"projectId": 200, "projectKey": "APP"}, False),
        ("forge_app", None, False),
        ("service_account", {"projectId": 100, "projectKey": "APP"}, True),
        ("service_account", {"type": "project", "projectKeyOrId": "100"}, True),
        ("service_account", {"type": "project", "projectKeyOrId": "APP"}, True),
        ("service_account", {"type": "project", "id": "100", "key": "APP", "name": "App"}, True),
        ("service_account", {"type": "project", "projectKeyOrId": "200"}, False),
        ("service_account", {"type": "project", "id": "200", "key": "APP"}, False),
        ("service_account", {"type": "user", "projectKeyOrId": "100"}, False),
        ("service_account", {"projectKeyOrId": "100"}, False),
        ("service_account", {"type": "project", "id": "100"}, False),
        ("service_account", {"type": "project", "projectKeyOrId": "100", "id": "200", "key": "APP"}, False),
        ("service_account", {"projectId": 100, "projectKey": "OTHER"}, False),
        ("service_account", {"projectId": True, "projectKey": "APP"}, False),
        ("service_account", None, False),
    ],
)
async def test_explicit_board_selection_requires_matching_project_location(session, setup, monkeypatch, connection_method, location, accepted):
    _, connection = await admin.current_system(session, setup[2]["id"], "org-acme", "product-a")
    connection.connection_method = connection_method
    await session.commit()
    project = {"id": "100", "key": "APP", "name": "Selected project"}
    board = {"id": 91, "type": "scrum", "name": "Board"}
    if location is not None:
        board["location"] = location
    reader = AsyncMock(side_effect=[{"data": {"values": [project]}}, {"data": board}])
    monkeypatch.setattr(context, "adapter_read", reader)
    body = context.JiraSourceInput(
        connection_id=setup[2]["id"],
        jira_project_id="100",
        jira_project_key="APP",
        board_id=91,
        share_with_product=True,
    )
    if accepted:
        selected = await context.select_source("product-a", "project-a", body, setup[0], session)
        saved = await session.get(ProductSourceBinding, (setup[0].org_id, selected["id"]))
        assert saved.native_id == "100:91" and saved.desired["jira_project_key"] == "APP"
    else:
        with pytest.raises(HTTPException) as refused:
            await context.select_source("product-a", "project-a", body, setup[0], session)
        assert refused.value.status_code == 503
        assert await session.scalar(select(ProductSourceBinding)) is None
    assert reader.await_count == 2
    assert all(call.args[0].connection_method == connection_method for call in reader.await_args_list)
