"""Exercise the deployed fixture adapter through local real Product/vault routes.

GitHub token verification and Secrets Manager storage are offline substitutes;
these checks do not claim deployed provider acceptance.
"""

import asyncio
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock
from urllib.parse import urlsplit

import pytest
from fastapi import Header

from src.auth.middleware import get_current_user_context
from src.auth.vault_routes import get_secrets_manager
from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductOperation
from src.shared.models.organization import Department, Organization, Team, User
from src.shared.models.vault import UserCredential
from tests.products.test_i01 import REQUEST


@pytest.fixture
async def connection_case(test_client, db_session, source_member, app, monkeypatch):
    import tests

    root = Path(__file__).resolve().parents[4]
    monkeypatch.setattr(tests, "__path__", [*tests.__path__, str(root / "tests")])
    monkeypatch.syspath_prepend(str(root))
    import tests.e2e

    monkeypatch.setattr(tests.e2e, "__path__", [*tests.e2e.__path__, str(root / "tests/e2e")])
    from tests.e2e.product_onboarding import product_v08_connection as driver

    admin = source_member.model_copy(update={"user_id": "handoff-admin", "team_id": "admin-team", "is_admin": True})
    db_session.add(Department(id="handoff-department", org_id=admin.org_id, name="Administration"))
    db_session.add(Team(id=admin.team_id, org_id=admin.org_id, department_id="handoff-department", name="Administrator team"))
    db_session.add(User(id=admin.user_id, org_id=admin.org_id, team_id=admin.team_id, email="admin@example.test", user_kind="human"))
    (await db_session.get(Organization, admin.org_id)).name = "eval-regression-handoff"
    await db_session.commit()

    async def caller(authorization: str = Header(default="")):
        return (admin if authorization == "Bearer admin-session" else source_member).model_copy()

    app.dependency_overrides[get_current_user_context] = caller
    sm = MagicMock()
    sm.create_secret.return_value = "arn:aws:secretsmanager:us-east-1:123456789012:secret:owned-handoff"
    sm.get_secret.return_value = "offline-installation-token"
    app.dependency_overrides[get_secrets_manager] = lambda: sm
    monkeypatch.setattr(driver, "installation_token", lambda: ("offline-installation-token", {"provider_status": 200, "repository_id": "123"}))
    run_id, case = "product-42-1", "connection_handoff"
    body = {**REQUEST, "name": f"eval-product-{run_id}-{case}"}
    create_key = "handoff_fixture_create_123"
    created = await test_client.post("/v1/products", json=body, headers={"Idempotency-Key": create_key})
    assert created.status_code == 201, created.text
    fixture = {
        "tenant_id": admin.org_id,
        "actor_id": source_member.user_id,
        "run_id": run_id,
        "source_revision": "a" * 40,
        **{key: created.json()[key] for key in ("product_id", "project_id")},
    }
    path = f"/v1/products/{fixture['product_id']}/projects/{fixture['project_id']}"
    session = await test_client.post(
        path + "/onboarding-sessions", json={}, headers={"Idempotency-Key": "handoff_fixture_session_123", "If-Profile-Revision": "1"}
    )
    assert session.status_code == 201, session.text
    saved = await test_client.put(
        path + "/onboarding-sessions/" + session.json()["id"] + "/steps/financials",
        json={"action": "later", "reason": "Keep this saved decision"},
        headers={"Idempotency-Key": "handoff_fixture_step_123", "If-Profile-Revision": "1"},
    )
    assert saved.status_code == 200, saved.text
    manifest = {**fixture, "idempotency_key": create_key}

    class State:
        def __init__(self):
            self.document = {"cases": {case: {"document": {"receipt": created.json(), "request": body}, "manifest": manifest}}}

        def save(self, document):
            self.document = deepcopy(document)

    loop = asyncio.get_running_loop()

    class Request:
        def __getattr__(self, method):
            def send(url, **kwargs):
                parsed = urlsplit(url)
                route = parsed.path.removeprefix("/api") + ("?" + parsed.query if parsed.query else "")
                response = asyncio.run_coroutine_threadsafe(
                    test_client.request(method.upper(), route, json=kwargs.get("data"), headers=kwargs.get("headers")), loop
                ).result(timeout=30)
                return SimpleNamespace(status=response.status_code, json=response.json, headers=response.headers)

            return send

    provider = SimpleNamespace(
        request=Request(),
        base_url="https://example.test",
        run_id=run_id,
        state=State(),
        binding={**fixture, "editor_team_id": created.json()["product"]["team_id"]},
        owner={"access_token": "owner-session"},
        observer={"access_token": "observer-session"},
        usage_control={"access_token": "admin-session"},
        headers=lambda token: {"Authorization": "Bearer " + token["access_token"]},
    )
    # /auth/me is tested separately by the auth suite; the Product fixture's
    # independent administrator preflight must still receive a genuine role.
    original_get = provider.request.get

    def get(url, **kwargs):
        if url.endswith("/api/auth/me"):
            assert kwargs["headers"] == provider.headers(provider.usage_control)
            return SimpleNamespace(status=200, json=lambda: {"is_admin": admin.is_admin, "org_id": admin.org_id}, headers={})
        return original_get(url, **kwargs)

    provider.request.get = get
    token = await asyncio.to_thread(driver.prepare, provider, case, fixture, saved.json())
    handoff = await test_client.post(
        path + "/onboarding-sessions/" + session.json()["id"] + "/handoffs",
        json={"target": "oauth_connection", "action": "connect", "provider": "github"},
        headers={"Idempotency-Key": "handoff_fixture_external_123", "If-Profile-Revision": str(saved.json()["revision"])},
    )
    assert handoff.status_code == 202, handoff.text
    return SimpleNamespace(
        driver=driver,
        provider=provider,
        fixture=fixture,
        case=case,
        token=token,
        operation_id=handoff.json()["id"],
        manifest=manifest,
        sm=sm,
        path=path,
    )


async def test_real_routes_complete_and_retire_the_owned_connection(connection_case, db_session):
    c = connection_case
    await asyncio.to_thread(c.driver.complete, c.provider, c.case, c.fixture, c.operation_id, c.token)
    journal = c.provider.state.document["cases"][c.case]["connection_handoff"]
    operation = await db_session.get(ProductOperation, (c.fixture["tenant_id"], c.operation_id))
    assert operation.state == "succeeded" and operation.callback_sequence == 1
    assert operation.receipt["peer_receipt"]["provider_operation_id"] == journal["credential_id"]
    assert c.sm.create_secret.call_args.kwargs["team_id"] == c.provider.binding["editor_team_id"]
    assert "offline-installation-token" not in str(c.provider.state.document)
    await asyncio.to_thread(c.driver.cleanup, c.provider, c.case)
    db_session.expire_all()
    assert await db_session.get(UserCredential, journal["credential_id"]) is None
    c.sm.delete_secret.assert_called_once_with(c.sm.create_secret.return_value, force=False)
    retired = await retire_run_product(db_session, c.manifest)
    assert retired["fixture_removed"] is True
    await db_session.commit()
    assert await asyncio.to_thread(c.driver.cleanup, c.provider, c.case) == {
        "credential_id": journal["credential_id"],
        "owned_absent": True,
        "shared_unchanged": True,
    }


async def test_lost_registration_reply_recovers_the_committed_effect(connection_case, db_session):
    c = connection_case
    put = c.provider.request.put

    def lost_reply(*args, **kwargs):
        assert put(*args, **kwargs).status == 201
        raise TimeoutError("lost registration response")

    c.provider.request.put = lost_reply
    with pytest.raises(TimeoutError):
        await asyncio.to_thread(c.driver.complete, c.provider, c.case, c.fixture, c.operation_id, c.token)
    await asyncio.to_thread(c.driver.cleanup, c.provider, c.case)
    retired = await retire_run_product(db_session, c.manifest)
    assert retired["fixture_removed"] is True
    assert (await db_session.get(ProductOperation, (c.fixture["tenant_id"], c.operation_id))).state == "succeeded"


async def test_uncertain_secret_creation_never_claims_cleanup(connection_case):
    c = connection_case

    def unavailable(*_args, **_kwargs):
        raise TimeoutError("unknown provider result")

    c.provider.request.put = unavailable
    with pytest.raises(TimeoutError):
        await asyncio.to_thread(c.driver.complete, c.provider, c.case, c.fixture, c.operation_id, c.token)
    with pytest.raises(RuntimeError, match="absence of metadata"):
        await asyncio.to_thread(c.driver.cleanup, c.provider, c.case)
    assert c.provider.state.document["cases"][c.case]["connection_handoff"]["cleanup_pending"] is True


async def test_retirement_refuses_unrelated_handoff(connection_case, db_session):
    c = connection_case
    await asyncio.to_thread(c.driver.complete, c.provider, c.case, c.fixture, c.operation_id, c.token)
    await asyncio.to_thread(c.driver.cleanup, c.provider, c.case)
    operation = await db_session.get(ProductOperation, (c.fixture["tenant_id"], c.operation_id))
    operation.request = {**operation.request, "request": {"target": "administrator", "action": "assign_team"}}
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError):
        await retire_run_product(db_session, c.manifest)
    assert (await db_session.get(Product, (c.fixture["tenant_id"], c.fixture["product_id"]))).archived_at is None
