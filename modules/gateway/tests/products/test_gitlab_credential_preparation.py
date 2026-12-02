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


@pytest.mark.parametrize(
    "conflict",
    [
        "foreign_repository",
        "ordinary_hook",
        "pending_registration",
        "foreign_product_registration",
        "malformed_registry",
    ],
)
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
        elif conflict == "malformed_registry":
            automation_env.items["malformed"] = {"id": "malformed", "binding": "invalid-json"}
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
        with pytest.raises(ValueError if conflict == "malformed_registry" else ProvisioningError):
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


async def test_canonical_preparation_drives_startup_without_enrolling_other_products(
    home_setup, automation_env, test_client, db_session, db_session_factory, monkeypatch
):
    import importlib.util
    from pathlib import Path
    from types import SimpleNamespace

    from src.gitlab import home_worker
    from src.products.models import Product
    from tests.products.test_i01 import HEADERS, REQUEST

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), MemoryCredentials()
    for key in ("ADP_GITLAB_AUTOMATION_TABLE", "ADP_GITLAB_AUTOMATION_WEBHOOK_URL", "ADP_GITLAB_AUTOMATION_PRODUCER_ROLE"):
        monkeypatch.delenv(key)
    monkeypatch.setattr(registry, "bindings", lambda **kwargs: pytest.fail("Preparation must not query an unconfigured registry"))
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    monkeypatch.setattr("src.gitlab.automation_credentials.renew_admin", AsyncMock(side_effect=AssertionError("No admin rotation in preparation")))
    monkeypatch.setattr("src.gitlab.automation_credentials.CredentialStore", lambda: store)
    installer_path = Path(__file__).resolve().parents[3] / "source-control/gitlab/scripts/deploy-gitlab-automation.py"
    spec = importlib.util.spec_from_file_location("credential_preparation_installer", installer_path)
    installer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(installer)
    roles = {key: f"arn:aws:iam::123456789012:role/{key}" for key in installer.POLICIES.values()}
    manifest = installer.preparation_manifest(
        {"environment": "test", "role_arns": roles, "gitlab_instance": URL, "webhook_url": "https://fixture.example.test/gitlab"},
        "original-automation-lineage",
    )
    assert set(manifest["data"]) == set(installer.PREPARATION_KEYS)
    for key in manifest["data"]:
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setattr(
        home_worker.boto3,
        "client",
        lambda name, **kwargs: SimpleNamespace(
            get_parameter=lambda **kwargs: {"Parameter": {"Value": "[]"}},
            get_secret_value=lambda **kwargs: {"SecretString": "fixture-admin-token"},
        ),
    )
    monkeypatch.setattr(home_worker, "GitlabAdmin", lambda url, token: GitlabAdmin(url, token, transport=httpx.MockTransport(fixture.handle)))
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        _, path = await prepare_fixture(product, admin, fixture, db_session, test_client)
    response = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "Unrelated Product"}, headers={**HEADERS, "Idempotency-Key": "unrelated-preparation-product"}
    )
    assert response.status_code == 201, response.text
    other = await db_session.get(Product, (product.tenant_id, response.json()["product_id"]))
    await db_session.commit()
    # The default hosting startup does not create credentials or enroll anyone
    # while the explicit preparation configuration is still unselected.
    await home_worker.reconcile_once(factory=db_session_factory, url=URL)
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    assert row.status == "credentials_preparing" and not fixture.tokens
    assert await db_session.get(ProductGitlabAutomation, (other.tenant_id, other.id), populate_existing=True) is None
    for key, value in manifest["data"].items():
        monkeypatch.setenv(key, value)
    await db_session.commit()
    await home_worker.reconcile_once(factory=db_session_factory, url=URL)
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    assert row.status == "credentials_ready" and row.enabled is False
    assert await db_session.get(ProductGitlabAutomation, (other.tenant_id, other.id), populate_existing=True) is None
    assert len(fixture.tokens) == 1 and not fixture.hooks and not automation_env.items
    bot = row.repositories[0]["agent_user_id"]
    assert fixture.acl[900] == {bot: 30}
    public = (await test_client.get(path)).json()
    assert public["available"] is False and public["status"] == "credentials_ready"
    assert not any(key in json.dumps(public) for key in ("secret", "token", "producer_role"))
    values = dict(store.values)
    fixture.hooks[900] = {42: {"id": 42, "note_events": True, "url": "https://fixture.example.test/gitlab"}}
    store.read = AsyncMock(side_effect=AssertionError("Retained preparation must not read the bot token"))
    await db_session.commit()
    await home_worker.reconcile_once(factory=db_session_factory, url=URL)
    assert fixture.acl[900] == {bot: 30} and len(fixture.tokens) == 1 and store.values == values
    assert list(fixture.hooks[900]) == [42] and not automation_env.items
    assert await db_session.get(ProductGitlabAutomation, (other.tenant_id, other.id), populate_existing=True) is None
    fixture.hooks.clear()
    assert (await test_client.put(path, json={"enabled": False, "expected_revision": 1})).status_code == 202
    await home_worker.reconcile_once(factory=db_session_factory, url=URL)
    assert fixture.users[bot]["state"] == "blocked" and not fixture.tokens


@pytest.mark.parametrize(
    "readers,writer",
    [
        (None, None),
        (None, "arn:aws:iam::123456789012:role/writer"),
        ('["arn:aws:iam::123456789012:role/writer"]', None),
        ("not-json", "arn:aws:iam::123456789012:role/writer"),
        ('["*"]', "arn:aws:iam::123456789012:role/writer"),
        ('["arn:aws:iam::123456789012:role/writer","arn:aws:iam::000000000999:role/foreign"]', "arn:aws:iam::123456789012:role/writer"),
    ],
)
async def test_malformed_preparation_fails_before_startup_native_effects(monkeypatch, readers, writer):
    from src.gitlab import home_worker

    monkeypatch.setenv("FEATURE_GITLAB_ENABLED", "true")
    if readers is None and writer is None:
        monkeypatch.setenv("ADP_GITLAB_AUTOMATION_TABLE", "fixture-registry")
    else:
        monkeypatch.delenv("ADP_GITLAB_AUTOMATION_TABLE", raising=False)
    for key, value in (("ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS", readers), ("ADP_GITLAB_AUTOMATION_WRITER_ROLE", writer)):
        if value is None:
            monkeypatch.delenv(key, raising=False)
        else:
            monkeypatch.setenv(key, value)
    monkeypatch.setattr(home_worker.boto3, "client", lambda *args, **kwargs: pytest.fail("No AWS calls before config validation"))
    monkeypatch.setattr(home_worker, "GitlabAdmin", lambda *args, **kwargs: pytest.fail("No native calls before config validation"))
    with pytest.raises(ProvisioningError, match="credential_readers_not_configured"):
        await home_worker.reconcile_once(factory=lambda: None, url=URL)
