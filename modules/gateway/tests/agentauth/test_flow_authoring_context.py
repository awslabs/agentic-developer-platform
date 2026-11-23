"""Hosted Product reads remain bound to a live, root AI-DLC launch."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from src.agentauth import flow_authoring_context as endpoint
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.routes import get_agent_runtime
from tests.agentauth.test_fan_out_dispatch import (
    child_dispatch,
    engine,
    enroll,
    fan_out_context,
    session,
    session_factory,
    store,
)

# The imported fixtures drive the real producer, bootstrap, run credential,
# workload binding and live grant store. Product projection is isolated below.
__all__ = ["child_dispatch", "engine", "fan_out_context", "session", "session_factory", "store"]
PATH = "/internal/v1/agent/self/flow-authoring-context"


@pytest.fixture
async def hosted(fan_out_context, monkeypatch):
    ctx = fan_out_context
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    ctx.store.client.update_item(
        TableName=ctx.store.table,
        Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": f"EXEC#{ctx.child.invocation}"}},
        UpdateExpression="SET persona = :persona, provider_repository_id = :repository",
        ExpressionAttributeValues={":persona": {"S": "aidlc"}, ":repository": {"N": "987"}},
    )
    await enroll(ctx)
    app = FastAPI()
    app.include_router(endpoint.router)
    app.dependency_overrides[get_agent_runtime] = lambda: ctx.runtime
    reader = AsyncMock(return_value={"schema_version": 1, "repository_context": {"status": "resolved"}, "product_profile": {"revision": 27}})
    monkeypatch.setattr(endpoint, "read_context", reader)
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://gateway.test") as client:
        yield SimpleNamespace(ctx=ctx, client=client, reader=reader)


async def test_reads_only_protected_launch_scope(hosted):
    response = await hosted.client.post(PATH, json={}, headers=hosted.ctx.headers)
    assert response.status_code == 200, response.text
    assert response.headers["cache-control"] == "no-store"
    scope = hosted.reader.call_args.args[1]
    assert scope["tenant_id"] == "tenant"
    assert scope["source"] == {"provider": "github", "instance": "https://github.com", "repository_id": 987, "repository": "org/repo", "issue": 42}
    assert scope["installation_id"] == 123
    assert scope["human_id"]
    assert response.json()["product_profile"]["revision"] == 27


@pytest.mark.parametrize("change", [{"X-Adp-Run-Credential": ""}, {"X-Adp-Run-Credential": "invented"}, {"X-Adp-Workload-Token": "child-pod-proof"}])
async def test_shared_role_and_wrong_pod_cannot_read(hosted, change):
    response = await hosted.client.post(PATH, json={}, headers={**hosted.ctx.headers, **change})
    assert response.status_code == 404
    hosted.reader.assert_not_called()


@pytest.mark.parametrize("field,value", [("persona", "developer"), ("parent_principal", "another-run#1"), ("repo", "other/repo")])
async def test_non_authoring_or_foreign_launch_cannot_read(hosted, field, value):
    ctx = hosted.ctx
    ctx.store.client.update_item(
        TableName=ctx.store.table,
        Key={"pk": {"S": "TENANT#tenant"}, "sk": {"S": f"EXEC#{ctx.child.invocation}"}},
        UpdateExpression="SET #field = :value",
        ExpressionAttributeNames={"#field": field},
        ExpressionAttributeValues={":value": {"S": value}},
    )
    response = await hosted.client.post(PATH, json={}, headers=ctx.headers)
    assert response.status_code == 404
    hosted.reader.assert_not_called()


@pytest.mark.parametrize("body", [{"tenant_id": "foreign"}, {"human_id": "admin"}, {"repository": "other/repo"}, {"product_id": "p"}])
async def test_request_cannot_supply_identity(hosted, body):
    response = await hosted.client.post(PATH, json=body, headers=hosted.ctx.headers)
    assert response.status_code == 422
    hosted.reader.assert_not_called()


async def test_revocation_during_read_discards_result(hosted, monkeypatch):
    runtime = hosted.ctx.runtime
    original = runtime.authenticate

    async def revoke(*_):
        def refused(*_):
            raise BootstrapRefusedError("revoked")

        monkeypatch.setattr(runtime, "authenticate", refused)
        return {"secret_profile": "must not be returned"}

    hosted.reader.side_effect = revoke
    response = await hosted.client.post(PATH, json={}, headers=hosted.ctx.headers)
    assert response.status_code == 404
    assert "secret_profile" not in response.text
    monkeypatch.setattr(runtime, "authenticate", original)


def context(product="p", project="j"):
    return {
        "schema_version": 1,
        "status": "resolved",
        "product": {"id": product, "name": "Product"},
        "project": {"id": project, "name": "Project"},
        "choices": [],
    }


def test_explicit_selection_must_match_current_repository_choices():
    with pytest.raises(BootstrapRefusedError):
        endpoint.selected_pair(context(), endpoint.Selection(product_id="foreign", project_id="j"))
    ambiguous = {"status": "selection_required", "choices": [context(), context("other", "second")]}
    assert endpoint.selected_pair(ambiguous, endpoint.Selection()) is None
    assert endpoint.selected_pair(ambiguous, endpoint.Selection(product_id="other", project_id="second"))["product"]["id"] == "other"


async def test_returns_shared_profile_and_current_project_budget(monkeypatch):
    resolver = AsyncMock(return_value=context())
    actor = object()
    profile = {"product_id": "p", "project_id": "j", "shared_profile": {"revision": 27, "environments": [{"name": "Development"}]}}
    reader = AsyncMock(return_value=profile)
    monkeypatch.setattr(endpoint, "resolve_source_work_context", resolver)
    monkeypatch.setattr(endpoint, "stored_product_actor", AsyncMock(return_value=actor))
    monkeypatch.setattr(endpoint, "get_profile", reader)
    monkeypatch.setattr(
        endpoint, "budget_view", AsyncMock(return_value={"available_usd": 12, "accounting_status": "current", "flows": ["unneeded-history"]})
    )
    result = await endpoint.read_context(None, {"tenant_id": "tenant", "human_id": "human"}, endpoint.Selection())
    assert result["product_profile"] == profile["shared_profile"]
    assert result["project_profile"] == profile
    assert result["project_budget"] == {"available_usd": 12, "accounting_status": "current"}
    assert reader.call_args.args[:2] == ("p", "j")
    assert reader.call_args.args[4] is actor
    assert resolver.await_count == 2


async def test_ambiguous_binding_returns_choices_without_reading_profiles(monkeypatch):
    ambiguous = {"status": "selection_required", "choices": [context(), context("other", "second")]}
    monkeypatch.setattr(endpoint, "resolve_source_work_context", AsyncMock(return_value=ambiguous))
    reader = AsyncMock()
    monkeypatch.setattr(endpoint, "get_profile", reader)
    result = await endpoint.read_context(None, {}, endpoint.Selection())
    assert result == {"schema_version": 1, "repository_context": ambiguous}
    reader.assert_not_called()


@pytest.mark.parametrize("changed", [context("other", "j"), {"status": "unbound", "choices": []}])
async def test_binding_loss_during_profile_read_is_refused(monkeypatch, changed):
    monkeypatch.setattr(endpoint, "resolve_source_work_context", AsyncMock(side_effect=[context(), changed]))
    monkeypatch.setattr(endpoint, "stored_product_actor", AsyncMock())
    monkeypatch.setattr(endpoint, "get_profile", AsyncMock(return_value={"product_id": "p", "project_id": "j", "shared_profile": {}}))
    monkeypatch.setattr(endpoint, "budget_view", AsyncMock(return_value={}))
    with pytest.raises(BootstrapRefusedError):
        await endpoint.read_context(None, {"tenant_id": "tenant", "human_id": "human"}, endpoint.Selection())


@pytest.mark.parametrize("kind", ["service_policy", "gate_decision", "replan_request", "paid_domain_operation"])
def test_other_authority_kinds_cannot_borrow_root_product_access(kind):
    grant = SimpleNamespace(tenant_id="tenant", repo_scope={"org/repo"}, authority=SimpleNamespace(kind=kind, org_id="tenant", human_id="human"))
    with pytest.raises(BootstrapRefusedError):
        endpoint.launch_scope({"repo": {"S": "org/repo"}, "persona": {"S": "aidlc"}}, grant)
