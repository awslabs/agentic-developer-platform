"""Owner-selected bot preparation through the real API and home worker."""

import json
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import delete

from src.agentauth.root_bindings import RootBinding
from src.gitlab import automation_registry as registry
from src.gitlab.admin_client import GitlabAdmin, ProvisioningError
from src.gitlab.automation_worker import RepositoryAutomation
from src.gitlab.home_models import ProductGitlabAutomation
from src.gitlab.home_worker import reconcile_product
from src.shared.models.organization import TeamMembership
from tests.products.test_gitlab_automation import MemoryCredentials, RetainedBotGitlab
from tests.products.test_gitlab_automation import automation_env as automation_env_fixture
from tests.products.test_gitlab_homes import URL
from tests.products.test_gitlab_homes import home_setup as home_setup_fixture

automation_env = automation_env_fixture
home_setup = home_setup_fixture


async def prepare_fixture(product, admin, fixture, db, client):
    home = await reconcile_product(db, admin, product, URL)
    fixture.projects[900] = {
        "id": 900,
        "path_with_namespace": home.full_path + "/qualification",
        "namespace": {"id": home.group_id},
        "visibility": "private",
    }
    fixture.acl[900] = {}
    await db.commit()
    path = f"/v1/products/{product.id}/gitlab/automation"
    response = await client.post(path + "/prepare-credentials", json={"native_project_id": 900})
    assert response.status_code == 202, response.text
    return home, path


async def test_inert_intent_can_precede_runtime_and_revision_fences_selection(home_setup, automation_env, test_client, db_session, monkeypatch):
    product, _, _ = home_setup
    monkeypatch.delenv("ADP_GITLAB_AUTOMATION_TABLE")
    path = f"/v1/products/{product.id}/gitlab/automation/prepare-credentials"
    response = await test_client.post(path, json={"native_project_id": 900})
    assert response.status_code == 202 and not response.json()["enabled"]
    assert response.json()["revision"] == 1
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
    assert row.credential_preparation_project_id == 900 and row.repositories == []
    assert (await test_client.post(path, json={"native_project_id": 900})).status_code == 412
    assert (await test_client.post(path, json={"native_project_id": 900, "expected_revision": 1})).status_code == 200
    assert (await test_client.post(path, json={"native_project_id": 901, "expected_revision": 1})).status_code == 409
    assert (await test_client.post(path, json={"native_project_id": True})).status_code == 422
    assert automation_env.items == {}


async def test_preparation_uses_normal_product_write_authority(home_setup, automation_env, test_client, db_session, source_member):
    product, _, _ = home_setup
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    path = f"/v1/products/{product.id}/gitlab/automation/prepare-credentials"
    assert (await test_client.post(path, json={"native_project_id": 900})).status_code == 404
    assert await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id)) is None


async def test_enabled_or_previous_enrollment_cannot_be_changed_to_preparation(home_setup, automation_env, test_client, db_session):
    product, _, _ = home_setup
    path = f"/v1/products/{product.id}/gitlab/automation"
    assert (await test_client.put(path, json={})).status_code == 202
    assert (await test_client.post(path + "/prepare-credentials", json={"native_project_id": 900, "expected_revision": 1})).status_code == 409
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
    row.enabled = False
    row.repositories = [{"project_id": 900, "status": "ready"}]
    await db_session.commit()
    assert (await test_client.post(path + "/prepare-credentials", json={"native_project_id": 900, "expected_revision": 1})).status_code == 409


async def test_prepare_once_retain_bot_with_fixture_hook_then_normal_enable_reuses_it(
    home_setup, automation_env, test_client, db_session, monkeypatch
):
    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        _, path = await prepare_fixture(product, admin, fixture, db_session, test_client)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        assert row.status == "credentials_ready" and not row.enabled
        assert worker.pending == [] and automation_env.items == {} and fixture.hooks == {}
        assert len(fixture.tokens) == 1
        bot_id = fixture.tokens[0]["user_id"]
        assert fixture.acl[900] == {bot_id: 30}
        values = dict(store.values)
        assert "token" not in json.dumps(row.repositories)
        await db_session.commit()
        public = await test_client.get(path)
        assert public.json()["repositories"] == [{"project_id": 900, "agent_user_id": bot_id, "status": "credentials_ready"}]
        assert "secret" not in public.text and "token" not in public.text

        # A separately owned cohort hook may now exist. Retention performs no
        # credential renewal, hook operation, registry publication or lease.
        fixture.hooks[900] = {42: {"id": 42, "url": "https://fixture.example.test/gitlab", "note_events": True}}
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert row.status == "credentials_ready" and len(fixture.tokens) == 1
        assert store.values == values and automation_env.items == {} and worker.pending == []
        assert list(fixture.hooks[900]) == [42]
        assert fixture.users[bot_id]["state"] == "active"
        await db_session.commit()

        fixture.hooks.clear()  # represent separately verified fixture cleanup
        response = await test_client.put(path, json={"enabled": True, "expected_revision": 1})
        assert response.status_code == 202 and "secret" not in response.text
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
        assert row.credential_preparation_project_id is None and row.repositories == []
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(fixture.tokens) == 1 and fixture.tokens[0]["user_id"] == bot_id
        assert registry.bindings(refresh=True)[0].agent_user_id == bot_id
        assert len(fixture.hooks[900]) == 1 and row.status == "ready" and row.enabled


@pytest.mark.parametrize("conflict", ["foreign_repository", "ordinary_hook", "pending_registration", "foreign_product_registration"])
async def test_conflicts_refuse_before_credential_effect(home_setup, automation_env, test_client, db_session, monkeypatch, conflict):
    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        home, _ = await prepare_fixture(product, admin, fixture, db_session, test_client)
        if conflict == "foreign_repository":
            fixture.projects[900]["path_with_namespace"] = "another-product/qualification"
        elif conflict == "ordinary_hook":
            fixture.hooks[900] = {1: {"id": 1, "url": "https://ordinary.example.test/gitlab", "note_events": True}}
        else:
            binding = RootBinding(
                source="gitlab",
                managed=True,
                producer_role="arn:aws:iam::123456789012:role/webhook",
                tenant_id=product.tenant_id,
                product_id=("another-product" if conflict == "foreign_product_registration" else product.id),
                project_id=900,
                instance=URL,
                repo=home.full_path + "/qualification",
                personas={"agent-codex-developer"},
            )
            key = registry.identity(URL, 900)
            automation_env.items[key] = {"id": key, "active": False, "lease_until": 0, "binding": binding.model_dump_json()}
        before = json.loads(json.dumps(automation_env.items))
        with pytest.raises(ProvisioningError):
            await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert store.values == {} and fixture.tokens == [] and worker.pending == []
        assert automation_env.items == before


async def test_hook_race_after_storage_never_labels_preparation_ready(home_setup, automation_env, test_client, db_session, monkeypatch):
    from src.gitlab import automation_worker

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    original = automation_worker.repository_credential

    async def racing(*args):
        result = await original(*args)
        fixture.hooks[900] = {1: {"id": 1, "note_events": True}}
        return result

    monkeypatch.setattr(automation_worker, "repository_credential", racing)
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        await prepare_fixture(product, admin, fixture, db_session, test_client)
        with pytest.raises(ProvisioningError, match="credential_preparation_hook_conflict"):
            await reconcile_product(db_session, admin, product, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        assert row.status == "credentials_preparing" and row.repositories == []
        assert store.values and len(fixture.tokens) == 1
        assert automation_env.items == {} and worker.pending == []


async def test_expiry_does_not_renew_and_disable_retires_only_prepared_bot(home_setup, automation_env, test_client, db_session, monkeypatch):
    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        _, path = await prepare_fixture(product, admin, fixture, db_session, test_client)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        bot_id = fixture.tokens[0]["user_id"]
        row.repositories = [{**row.repositories[0], "credential_expires_at": (datetime.now(UTC) - timedelta(seconds=1)).isoformat()}]
        values = dict(store.values)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert row.status == "credentials_expired" and len(fixture.tokens) == 1 and store.values == values
        await db_session.commit()
        assert (await test_client.put(path, json={"enabled": False})).status_code == 412
        response = await test_client.put(path, json={"enabled": False, "expected_revision": 1})
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
        assert response.status_code == 202 and row.credential_preparation_project_id is None
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert row.status == "disabled" and fixture.users[bot_id]["state"] == "blocked"
        assert store.values == values and automation_env.items == {}


async def test_inert_pre_runtime_intent_can_be_cancelled_without_enabling_ordinary_enrollment(
    home_setup, automation_env, test_client, db_session, monkeypatch
):
    product, _, _ = home_setup
    monkeypatch.delenv("ADP_GITLAB_AUTOMATION_TABLE")
    path = f"/v1/products/{product.id}/gitlab/automation"
    assert (await test_client.post(path + "/prepare-credentials", json={"native_project_id": 900})).status_code == 202
    assert (await test_client.put(path, json={"enabled": False})).status_code == 412
    assert (await test_client.put(path, json={"enabled": True, "expected_revision": 1})).status_code == 503
    response = await test_client.put(path, json={"enabled": False, "expected_revision": 1})
    assert response.status_code == 202
    assert response.json()["status"] == "disabled" and response.json()["revision"] == 2
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    assert row.credential_preparation_project_id is None and row.repositories == [] and not row.enabled
    assert automation_env.items == {}


@pytest.mark.parametrize("failure_after_storage", [False, True])
async def test_explicit_expired_repreparation_retries_through_worker_errors(
    home_setup, automation_env, test_client, db_session, db_session_factory, monkeypatch, failure_after_storage
):
    from src.gitlab import automation_worker
    from src.gitlab.home_worker import reconcile_once

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        _, path = await prepare_fixture(product, admin, fixture, db_session, test_client)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        summary = row.repositories[0]
        arn, bot_id = summary["credential_secret_arn"], summary["agent_user_id"]
        expiry = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
        row.repositories = [{**summary, "credential_expires_at": expiry}]
        row.status = "credentials_expired"
        record = json.loads(store.values[arn])
        store.values[arn] = json.dumps({**record, "expires_at": expiry}, sort_keys=True)
        await db_session.commit()
        response = await test_client.post(path + "/prepare-credentials", json={"native_project_id": 900, "expected_revision": 1})
        assert response.status_code == 202 and response.json()["repositories"] == []
        original = automation_worker.repository_credential

        async def temporary_failure(*args):
            if failure_after_storage:
                await original(*args)
            raise ProvisioningError("temporary_fixture_failure")

        monkeypatch.setattr(automation_worker, "repository_credential", temporary_failure)
        await reconcile_once(db_session_factory, admin, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
        assert row.status == "error" and row.repositories == []
        await db_session.commit()
        monkeypatch.setattr(automation_worker, "repository_credential", original)
        await reconcile_once(db_session_factory, admin, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
        assert row.status == "credentials_ready" and row.repositories[0]["agent_user_id"] == bot_id
        assert len(fixture.tokens) == 2 and not automation_env.items and worker.pending == []


async def test_initial_preparation_refuses_reused_active_bot_with_foreign_project_access(
    home_setup, automation_env, test_client, db_session, monkeypatch
):
    from src.gitlab.automation_credentials import repository_credential

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        await prepare_fixture(product, admin, fixture, db_session, test_client)
        _, credential = await repository_credential(admin, store, product, fixture.projects[900])
        fixture.groups[999] = {"id": 999, "parent_id": None, "full_path": "another-product"}
        fixture.projects[901] = {"id": 901, "namespace": {"id": 999}, "path_with_namespace": "another-product/repo"}
        fixture.acl[901] = {credential["user_id"]: 30}
        with pytest.raises(ProvisioningError, match="developer_bot_scope_not_verified"):
            await reconcile_product(db_session, admin, product, URL, automation=worker)
        row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        assert row.repositories == [] and row.status == "credentials_preparing"
        assert len(fixture.tokens) == 1 and worker.pending == [] and not automation_env.items
        assert fixture.acl[901] == {credential["user_id"]: 30}
