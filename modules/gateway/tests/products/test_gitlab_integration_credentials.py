"""Dedicated provider bot intent, coexistence, revocation and secret boundary."""

import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import delete

from src.gitlab.admin_client import GitlabAdmin, ProvisioningError
from src.gitlab.automation_credentials import CredentialStore
from src.gitlab.automation_worker import RepositoryAutomation
from src.gitlab.home_models import ProductGitlabIntegrationCredential
from src.gitlab.home_worker import reconcile_product
from src.gitlab.integration_credentials import PURPOSE, SCOPES
from src.shared.models.organization import TeamMembership
from tests.products.test_gitlab_automation import MemoryCredentials, RetainedBotGitlab
from tests.products.test_gitlab_automation import automation_env as automation_env_fixture
from tests.products.test_gitlab_homes import URL
from tests.products.test_gitlab_homes import home_setup as home_setup_fixture

automation_env = automation_env_fixture
home_setup = home_setup_fixture


class ProviderCredentials(MemoryCredentials):
    async def container(self, project_id, product, *, integration=False):
        return (await super().container(project_id, product)) + ("-aws-devops-code-review" if integration else "")


async def project_fixture(db, admin, product, fixture):
    home = await reconcile_product(db, admin, product, URL)
    fixture.projects[900] = {
        "id": 900,
        "path_with_namespace": home.full_path + "/demo",
        "namespace": {"id": home.group_id},
        "visibility": "private",
        "container_registry_image_prefix": "registry.example/" + home.full_path + "/demo",
    }
    fixture.acl[900] = {}
    await db.commit()
    return home


async def test_intent_requires_product_write_and_revision(home_setup, test_client, db_session, source_member):
    product, _, _ = home_setup
    path = f"/v1/products/{product.id}/gitlab/devops-code-review"
    first = await test_client.put(path, json={"native_project_id": 900})
    assert first.status_code == 202, first.text
    assert first.json()["status"] == "preparing"
    assert "token" not in first.text and "secret" not in first.text
    assert (await test_client.put(path, json={"native_project_id": 900})).status_code == 412
    assert (await test_client.put(path, json={"native_project_id": 900, "expected_revision": 1})).status_code == 200
    assert (await test_client.put(path, json={"native_project_id": True})).status_code == 422
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    assert (await test_client.put(path, json={"native_project_id": 901})).status_code == 404


@pytest.mark.parametrize("aws_rotated", [False, True])
async def test_native_bot_is_separate_retained_and_revoked_without_developer_change(
    home_setup,
    automation_env,
    test_client,
    db_session,
    monkeypatch,
    aws_rotated,
):
    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), ProviderCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    monkeypatch.setattr("src.gitlab.integration_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    path = f"/v1/products/{product.id}/gitlab/devops-code-review"
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        await project_fixture(db_session, admin, product, fixture)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        await db_session.commit()
        developer_secret = dict(store.values)
        developer_id = fixture.tokens[0]["user_id"]
        assert (await test_client.put(path, json={"native_project_id": 900})).status_code == 202
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        await db_session.commit()
        row = await db_session.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, 900, PURPOSE), populate_existing=True)
        assert row.status == "ready", row.error_code
        assert row.agent_user_id != developer_id
        provider_id = row.agent_user_id
        assert fixture.acl[900] == {developer_id: 30, provider_id: 40}
        assert len(fixture.tokens) == 2
        assert set(fixture.tokens[1]["scopes"]) == set(SCOPES)
        assert all(store.values[k] == value for k, value in developer_secret.items())
        before = dict(store.values)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        await db_session.commit()
        assert fixture.acl[900] == {developer_id: 30, provider_id: 40}
        assert store.values == before and len(fixture.tokens) == 2
        if aws_rotated:
            # AWS replaces its original PAT on the same scoped bot. ADP no
            # longer holds an exportable token, but must retain the connection.
            original = fixture.tokens[1]
            original.update(revoked=True, active=False)
            fixture.tokens.append({**original, "id": 99, "revoked": False, "active": True})
            await reconcile_product(db_session, admin, product, URL, automation=worker)
            await db_session.commit()
            row = await db_session.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, 900, PURPOSE), populate_existing=True)
            assert row.status == "expired" and row.error_code == "integration_credential_expired"
            assert fixture.users[provider_id]["state"] == "active"
            assert fixture.acl[900] == {developer_id: 30, provider_id: 40}
            assert len(fixture.tokens) == 3 and store.values == before
        public = await test_client.get(path)
        assert "token" not in public.text and "secret" not in public.text
        assert (await test_client.put(path, json={"native_project_id": 900, "expected_revision": 1, "enabled": False})).status_code == 202
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        await db_session.commit()
        assert fixture.users[provider_id]["state"] == "blocked"
        assert fixture.users[developer_id]["state"] == "active"
        assert all(t["user_id"] == developer_id or t.get("revoked") for t in fixture.tokens)
        assert sum(t["user_id"] == developer_id for t in fixture.tokens) == 1
        assert all(store.values[k] == value for k, value in developer_secret.items())


async def test_lost_token_storage_never_duplicates_provider_token(home_setup, test_client, db_session, monkeypatch):
    from src.gitlab.home_models import ProductGitlabHome
    from src.gitlab.integration_credentials import prepare_integrations

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), ProviderCredentials()
    monkeypatch.setattr("src.gitlab.integration_credentials.verify_token", AsyncMock())
    path = f"/v1/products/{product.id}/gitlab/devops-code-review"
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        await project_fixture(db_session, admin, product, fixture)
        assert (await test_client.put(path, json={"native_project_id": 900})).status_code == 202
        home = await db_session.get(ProductGitlabHome, (product.tenant_id, product.id))
        store.fail = True
        assert await prepare_integrations(db_session, admin, product, home, store=store) == []
        await db_session.commit()
        assert len(fixture.tokens) == 1 and not store.values
        store.fail = False
        assert await prepare_integrations(db_session, admin, product, home, store=store) == []
        await db_session.commit()
        row = await db_session.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, 900, PURPOSE))
        assert row.status == "error" and row.error_code == "integration_credential_outcome_unknown"
        assert len(fixture.tokens) == 1 and not store.values


async def test_foreign_repository_intent_never_mints_a_token(home_setup, test_client, db_session):
    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), ProviderCredentials()
    path = f"/v1/products/{product.id}/gitlab/devops-code-review"
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        await project_fixture(db_session, admin, product, fixture)
        fixture.projects[900]["path_with_namespace"] = "foreign-product/demo"
        assert (await test_client.put(path, json={"native_project_id": 900})).status_code == 202
        # No ordinary automatic enrollment in this isolation test.
        from src.gitlab.home_models import ProductGitlabHome
        from src.gitlab.integration_credentials import prepare_integrations

        home = await db_session.get(ProductGitlabHome, (product.tenant_id, product.id))
        assert await prepare_integrations(db_session, admin, product, home, store=store) == []
        row = await db_session.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, 900, PURPOSE))
        assert row.status == "error" and row.error_code == "integration_repository_not_owned"
        assert not fixture.tokens and not store.values


@pytest.mark.parametrize("prefix", [None, "", "   "])
async def test_disabled_instance_registry_stops_before_secret_or_token_creation(home_setup, test_client, db_session, monkeypatch, prefix):
    from src.gitlab.integration_credentials import prepare_integrations

    product, _, _ = home_setup
    fixture, store = RetainedBotGitlab(), ProviderCredentials()
    store.container = AsyncMock(wraps=store.container)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        home = await project_fixture(db_session, admin, product, fixture)
        # The project toggle alone does not prove the instance service exists.
        fixture.projects[900]["container_registry_enabled"] = True
        fixture.projects[900]["container_registry_image_prefix"] = prefix
        path = f"/v1/products/{product.id}/gitlab/devops-code-review"
        assert (await test_client.put(path, json={"native_project_id": 900})).status_code == 202
        assert await prepare_integrations(db_session, admin, product, home, store=store) == []
        await db_session.commit()
        row = await db_session.get(ProductGitlabIntegrationCredential, (product.tenant_id, product.id, 900, PURPOSE))
        assert row.status == "error" and row.error_code == "gitlab_container_registry_required"
        assert row.revision == 1 and row.enabled
        store.container.assert_not_awaited()
        assert not fixture.tokens and not store.values
        # An ordinary later reconciliation can continue the SAME owner intent
        # when the canonical deployment makes the service available.
        fixture.projects[900]["container_registry_image_prefix"] = "registry.example/" + home.full_path + "/demo"
        monkeypatch.setattr("src.gitlab.integration_credentials.verify_token", AsyncMock())
        assert len(await prepare_integrations(db_session, admin, product, home, store=store)) == 1
        await db_session.commit()
        assert row.status == "ready" and row.revision == 1 and row.enabled
        assert len(fixture.tokens) == 1
        assert set(SCOPES) == {"read_repository", "read_virtual_registry", "read_registry", "api", "self_rotate"}


async def test_native_secret_excludes_automation_engine(monkeypatch):
    roles = [f"arn:aws:iam::123456789012:role/{name}" for name in ("home", "gateway", "engine")]
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_WRITER_ROLE", roles[0])
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_CREDENTIAL_READERS", json.dumps(roles))
    monkeypatch.setenv("ADP_GITLAB_NATIVE_CREDENTIAL_READERS", json.dumps(roles[:2]))
    product = SimpleNamespace(id="product", tenant_id="tenant")
    client = SimpleNamespace()
    store = CredentialStore(client)
    calls = []

    async def call(action, **kwargs):
        calls.append((action, kwargs))
        if action == "describe_secret":
            return {
                "ARN": "provider-secret",
                "Tags": [
                    {"Key": k, "Value": v}
                    for k, v in {
                        "Module": "gitlab",
                        "Purpose": "product-automation",
                        "ProductId": "product",
                        "TenantId": "tenant",
                        "Integration": "aws-devops-code-review",
                    }.items()
                ],
            }

    store.call = call
    assert await store.container(900, product, integration=True) == "provider-secret"
    policy = json.loads(next(kwargs["ResourcePolicy"] for action, kwargs in calls if action == "put_resource_policy"))
    assert policy["Statement"][0]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"] == sorted(roles[:2])
    assert all("-aws-devops-code-review" in kwargs["SecretId"] for action, kwargs in calls if action == "describe_secret")
    calls.clear()
    monkeypatch.setenv("ADP_GITLAB_NATIVE_CREDENTIAL_READERS", json.dumps([roles[0], "arn:aws:iam::123456789012:role/unrelated"]))
    with pytest.raises(ProvisioningError, match="native_credential_readers_not_configured"):
        await store.container(900, product, integration=True)
    assert not calls
