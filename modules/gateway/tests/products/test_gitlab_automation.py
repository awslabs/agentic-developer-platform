"""Automatic Product registration and settings through real route/worker code."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete, select

from src.agentauth.root_bindings import RootBinding, root_bindings
from src.gitlab import automation_registry as registry
from src.gitlab.admin_client import GitlabAdmin, ProvisioningError
from src.gitlab.automation_credentials import CredentialStore, renew_admin
from src.gitlab.automation_routes import DEFAULT_PERSONAS
from src.gitlab.automation_worker import RepositoryAutomation
from src.gitlab.home_models import ProductGitlabAutomation
from src.gitlab.home_worker import reconcile_product
from src.products.models import ProductProjectBinding
from src.shared.models.organization import TeamMembership
from tests.products.test_gitlab_homes import URL, GitlabFixture
from tests.products.test_gitlab_homes import home_setup as home_setup_fixture

home_setup = home_setup_fixture


class MemoryRegistry:
    def __init__(self):
        self.items = {}

    def scan(self, **kwargs):
        return {"Items": list(self.items.values())}

    def get_item(self, **kwargs):
        key = kwargs["Key"]
        return {"Item": self.items[key["id"]]} if key["id"] in self.items else {}

    def put_item(self, **kwargs):
        item = kwargs["Item"]
        self.items[item["id"]] = dict(item)

    def update_item(self, **kwargs):
        self.items[kwargs["Key"]["id"]].update(active=False, lease_until=0)


class MemoryCredentials:
    def __init__(self):
        self.values = {}
        self.fail = False

    async def container(self, project_id, product):
        return f"arn:aws:secretsmanager:us-east-1:123456789012:secret:project-{project_id}"

    async def read(self, secret_id):
        return self.values.get(secret_id)

    async def write(self, secret_id, value):
        if self.fail:
            raise ProvisioningError("credential_storage_unavailable")
        self.values[secret_id] = value


def test_cached_registration_rereads_at_lease_boundary(monkeypatch):
    clock = Mock(return_value=100)
    monkeypatch.setattr(registry.time, "time", clock)
    monkeypatch.setattr(registry.time, "monotonic", clock)
    monkeypatch.setattr(registry, "_cache", None)
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_TABLE", "fixture-registry")
    scan = Mock(return_value={"Items": [{"active": True, "lease_until": 102}]})
    monkeypatch.setattr(registry, "table", lambda: SimpleNamespace(scan=scan))
    assert registry.read_rows()[0]["lease_until"] == 102
    scan.return_value = {"Items": [{"active": True, "lease_until": 280}]}
    clock.return_value = 101
    assert registry.read_rows()[0]["lease_until"] == 102
    clock.return_value = 102
    assert registry.read_rows()[0]["lease_until"] == 280
    assert scan.call_count == 2
    scan.return_value = {"Items": [{"active": False, "lease_until": 0}]}
    clock.return_value = 118
    assert registry.read_rows() == [{"active": False, "lease_until": 0}]


class AutomationGitlab(GitlabFixture):
    def __init__(self):
        super().__init__()
        self.tokens = []
        self.token_sequence = 0
        self.hooks = {}
        self.reject_hook = False

    def handle(self, request):
        path = request.url.path.removeprefix("/gitlab/api/v4/")
        body = json.loads(request.content) if request.content else {}
        parts = path.split("/")
        if path == "personal_access_tokens":
            return httpx.Response(200, json=[token for token in self.tokens if token["user_id"] == int(request.url.params["user_id"])])
        if path.startswith("personal_access_tokens/") and request.method == "DELETE":
            self.tokens = [token for token in self.tokens if token["id"] != int(parts[1])]
            return httpx.Response(204)
        if path.startswith("personal_access_tokens/") and request.method == "GET":
            token = next((token for token in self.tokens if token["id"] == int(parts[1])), None)
            return httpx.Response(200 if token else 404, json=token)
        if path.endswith("/personal_access_tokens") or path.endswith("/access_tokens"):
            if request.method == "GET":
                return httpx.Response(200, json=[token for token in self.tokens if token["_project_id"] == int(parts[1])])
            self.token_sequence += 1
            uid = int(parts[1]) if parts[0] == "users" else 100 + self.token_sequence
            self.users[uid] = {"id": uid, "is_admin": False, "bot": True, "state": "active"}
            if parts[0] == "projects":
                self.acl[int(parts[1])][uid] = 30
            pid = int(parts[1]) if parts[0] == "projects" else next(pid for pid in self.projects if uid in self.acl[pid])
            token = {**body, "id": self.token_sequence, "user_id": uid, "_project_id": pid, "token": f"fixture-token-{self.token_sequence}"}
            self.tokens.append(token)
            return httpx.Response(201, json=token)
        if "/hooks" in path:
            pid = int(parts[1])
            if self.reject_hook:
                return httpx.Response(503)
            if request.method == "GET":
                return httpx.Response(200, json=list(self.hooks.get(pid, {}).values()))
            self.hooks.setdefault(pid, {})[1] = {**body, "id": 1}
            return httpx.Response(201, json=self.hooks[pid][1])
        return super().handle(request)


class RetainedBotGitlab(AutomationGitlab):
    """GitLab refuses resource-bot membership removal even after token revocation."""

    def handle(self, request):
        parts = request.url.path.removeprefix("/gitlab/api/v4/").split("/")
        if len(parts) == 4 and parts[0] == "projects" and parts[2] == "members" and request.method == "DELETE":
            if self.users.get(int(parts[3]), {}).get("bot"):
                return httpx.Response(403)
        if len(parts) == 3 and parts[0] == "users":
            uid = int(parts[1])
            if parts[2] == "memberships":
                return httpx.Response(200, json=[{"source_type": "Project", "source_id": pid} for pid in self.projects if uid in self.acl[pid]])
            if parts[2] in {"block", "unblock"} and request.method == "POST":
                self.users[uid]["state"] = "blocked" if parts[2] == "block" else "active"
                return httpx.Response(201)
        return super().handle(request)


@pytest.fixture
def automation_env(monkeypatch):
    memory = MemoryRegistry()
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_TABLE", "fixture-registry")
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_WEBHOOK_URL", "https://hooks.example.test/gitlab")
    monkeypatch.setenv("ADP_GITLAB_AUTOMATION_PRODUCER_ROLE", "arn:aws:iam::123456789012:role/webhook")
    monkeypatch.setattr(registry, "table", lambda: memory)
    monkeypatch.setattr(registry, "_cache", None)
    return memory


async def test_settings_are_idempotent_persona_scoped_and_attributed(home_setup, automation_env, test_client, db_session, source_member):
    product, _, _ = home_setup
    path = f"/v1/products/{product.id}/gitlab/automation"
    initial = (await test_client.get(path)).json()
    assert initial["available"] and initial["enabled"] and initial["status"] == "preparing"
    assert initial["revision"] == 0
    assert await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id)) is None
    response = await test_client.put(path, json={})
    assert response.status_code == 202, response.text
    assert response.json()["enabled"] and set(response.json()["personas"]) == DEFAULT_PERSONAS
    base = response.json()["default_project_id"]
    assert await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
    assert (await test_client.put(path, json={})).json()["revision"] == 1
    assert (await test_client.put(path, json={"personas": ["agent-codex-operations"], "expected_revision": 1})).status_code == 422
    assert (await test_client.put(path, json={"personas": ["agent-codex-reviewer"]})).status_code == 412
    changed = await test_client.put(path, json={"personas": ["agent-codex-reviewer"], "expected_revision": 1})
    assert changed.status_code == 202 and changed.json()["default_project_id"] == base
    row = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id), populate_existing=True)
    assert row.updated_by == source_member.user_id and row.revision == 2
    assert "token" not in response.text and "secret" not in response.text


async def test_removed_member_cannot_configure(home_setup, automation_env, test_client, db_session, source_member):
    product, _, _ = home_setup
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    assert (await test_client.put(f"/v1/products/{product.id}/gitlab/automation", json={})).status_code == 404


async def test_settings_require_active_base_project(home_setup, automation_env, test_client, db_session):
    product, _, _ = home_setup
    await db_session.execute(delete(ProductProjectBinding).where(ProductProjectBinding.product_id == product.id))
    await db_session.commit()
    assert (await test_client.put(f"/v1/products/{product.id}/gitlab/automation", json={})).status_code == 409


@pytest.mark.parametrize("fixture_type", [AutomationGitlab, RetainedBotGitlab])
async def test_discovery_retry_rotation_and_disable(home_setup, automation_env, test_client, db_session, monkeypatch, fixture_type):
    product, _, _ = home_setup
    fixture, store = fixture_type(), MemoryCredentials()
    verify = AsyncMock()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", verify)
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        # No API enablement or Product page visit: the same worker creates the
        # space and settings, then discovers repositories on subsequent passes.
        home = await reconcile_product(db_session, admin, product, URL, automation=worker)
        config = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        base = await db_session.scalar(
            select(ProductProjectBinding.project_id).where(ProductProjectBinding.product_id == product.id, ProductProjectBinding.is_base.is_(True))
        )
        assert config.enabled and config.status == "ready" and config.revision == 1
        assert config.default_project_id == base and config.updated_by == "system:gitlab-home-reconciler"
        assert config.repositories == []
        repo = {"id": 900, "path_with_namespace": home.full_path + "/api", "namespace": {"id": home.group_id}, "visibility": "private"}
        fixture.projects[900], fixture.acl[900] = repo, {}
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(fixture.tokens) == 1 and len(fixture.hooks[900]) == 1
        registered = registry.bindings(refresh=True)[0]
        first = json.loads(store.values[registered.credential_secret_arn])
        assert registered.personas == DEFAULT_PERSONAS and fixture.acl[900] == {first["user_id"]: 30}
        assert registered.managed and registered.product_id == product.id and registered.adp_project_id == base
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(fixture.tokens) == 1 and len(fixture.hooks[900]) == 1
        assert config.revision == 1
        first["expires_at"] = (datetime.now(UTC) + timedelta(days=2)).isoformat()
        store.values[registered.credential_secret_arn] = json.dumps(first)
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        renewed = json.loads(store.values[registered.credential_secret_arn])
        assert renewed["user_id"] == first["user_id"] and renewed["token"] != first["token"]
        assert renewed["webhook_token"] == first["webhook_token"]
        assert len(fixture.tokens) == 2 and registry.bindings(refresh=True) == [registered]
        fixture.projects[901] = {**repo, "id": 901, "path_with_namespace": home.full_path + "/ui"}
        fixture.acl[901] = {}
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(registry.bindings(refresh=True)) == 2 and len(fixture.tokens) == 3
        config = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        assert len(config.repositories) == 2
        config.enabled = False
        await db_session.flush()
        adopted_static = registered.model_copy(update={"managed": False, "credential_secret_arn": "original-manual-secret"})
        await reconcile_product(db_session, admin, product, URL, developer_bindings=[adopted_static], automation=worker)
        assert registry.bindings(refresh=True) == []
        if fixture_type is RetainedBotGitlab:
            assert fixture.users[first["user_id"]]["state"] == "blocked"
            assert fixture.tokens == []
            # Reactivation keeps the recorded bot and hook but must replace its
            # revoked token, even though the saved expiry is still in the future.
            config.enabled = True
            await db_session.flush()
            await reconcile_product(db_session, admin, product, URL, automation=worker)
            reactivated = json.loads(store.values[registered.credential_secret_arn])
            assert reactivated["user_id"] == first["user_id"]
            assert reactivated["token"] != renewed["token"]
            assert reactivated["webhook_token"] == first["webhook_token"]
            assert fixture.users[first["user_id"]]["state"] == "active"
            assert len(registry.bindings(refresh=True)) == 2
        else:
            assert fixture.acl[900] == {} and fixture.acl[901] == {}


async def test_pause_before_first_pass_and_persona_edits_are_preserved(home_setup, automation_env, test_client, db_session):
    product, _, _ = home_setup
    path = f"/v1/products/{product.id}/gitlab/automation"
    response = await test_client.put(path, json={"enabled": False, "personas": ["agent-codex-reviewer"]})
    assert response.status_code == 202
    fixture, store = AutomationGitlab(), MemoryCredentials()
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        home = await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert home.status == "ready"
        config = await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id))
        assert not config.enabled and config.status == "disabled" and config.revision == 1
        assert config.personas == ["agent-codex-reviewer"]
        assert not fixture.tokens and not store.values and not registry.bindings(refresh=True)
        response = await test_client.put(path, json={"enabled": True, "personas": config.personas, "expected_revision": 1})
        assert response.status_code == 202
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert config.enabled and config.revision == 2 and config.personas == ["agent-codex-reviewer"]


@pytest.mark.parametrize("inactive", ["archived", "retired"])
async def test_inactive_products_are_not_automatically_enabled(home_setup, automation_env, db_session, inactive):
    product, _, _ = home_setup
    if inactive == "archived":
        product.archived_at = datetime.now(UTC)
    else:
        product.lifecycle_status = "retired"
    await db_session.flush()
    fixture, store = AutomationGitlab(), MemoryCredentials()
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        home = await reconcile_product(db_session, admin, product, URL, automation=RepositoryAutomation([], store))
    assert home.status == "archived"
    assert await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id)) is None
    assert not fixture.tokens and not store.values


async def test_automatic_setup_waits_for_active_base_project(home_setup, automation_env, db_session):
    product, _, _ = home_setup
    await db_session.execute(delete(ProductProjectBinding).where(ProductProjectBinding.product_id == product.id))
    await db_session.commit()
    fixture, store = AutomationGitlab(), MemoryCredentials()
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        with pytest.raises(ProvisioningError, match="active_base_project_required"):
            await reconcile_product(db_session, admin, product, URL, automation=RepositoryAutomation([], store))
    assert await db_session.get(ProductGitlabAutomation, (product.tenant_id, product.id)) is None
    assert not fixture.tokens and not store.values and not registry.bindings(refresh=True)


async def test_retirement_refuses_bot_with_access_outside_owned_project():
    fixture = RetainedBotGitlab()
    fixture.users[101] = {"id": 101, "bot": True, "is_admin": False, "state": "active"}
    fixture.projects = {900: {}, 901: {}}
    fixture.acl = {900: {101: 30}, 901: {101: 30}}
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        with pytest.raises(ProvisioningError, match="developer_bot_scope_not_verified"):
            await admin.memberships("projects", 900, {})
    assert fixture.users[101]["state"] == "active" and fixture.acl == {900: {101: 30}, 901: {101: 30}}


async def test_admin_renewal_keeps_working_token_until_replacement_is_stored():
    admin = SimpleNamespace(
        owner_id=7,
        request=AsyncMock(
            side_effect=[
                {"expires_at": (datetime.now(UTC) + timedelta(days=2)).date().isoformat()},
                {"token": "fixture-renewed-token"},
            ]
        ),
    )
    store = MemoryCredentials()
    from unittest.mock import patch

    with patch("src.gitlab.automation_credentials.verify_token", new=AsyncMock()):
        await renew_admin(admin, store, "admin-secret")
    assert store.values["admin-secret"] == "fixture-renewed-token"
    assert all(call.args[0] != "DELETE" for call in admin.request.call_args_list)


async def test_partial_setup_never_admits_and_retry_reuses_saved_bot(home_setup, automation_env, test_client, db_session, monkeypatch):
    product, _, _ = home_setup
    await test_client.put(f"/v1/products/{product.id}/gitlab/automation", json={})
    fixture, store = AutomationGitlab(), MemoryCredentials()
    monkeypatch.setattr("src.gitlab.automation_credentials.verify_token", AsyncMock())
    worker = RepositoryAutomation([], store)
    async with GitlabAdmin(URL, "fixture-admin-token", transport=httpx.MockTransport(fixture.handle)) as admin:
        home = await reconcile_product(db_session, admin, product, URL, automation=worker)
        fixture.projects[900] = {
            "id": 900,
            "path_with_namespace": home.full_path + "/api",
            "namespace": {"id": home.group_id},
            "visibility": "private",
        }
        fixture.acl[900] = {}
        fixture.reject_hook = True
        with pytest.raises(ProvisioningError):
            await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert registry.bindings(refresh=True) == []
        assert len(fixture.tokens) == 1 and len(store.values) == 1
        fixture.reject_hook = False
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(registry.bindings(refresh=True)) == 1 and len(fixture.tokens) == 1
        binding = registry.bindings()[0]
        original = json.loads(store.values[binding.credential_secret_arn])
        original["expires_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
        store.values[binding.credential_secret_arn] = json.dumps(original)
        store.fail = True
        with pytest.raises(ProvisioningError):
            await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert json.loads(store.values[binding.credential_secret_arn])["token"] == original["token"]
        store.fail = False
        await reconcile_product(db_session, admin, product, URL, automation=worker)
        assert len(fixture.tokens) == 2  # working old + saved new; failed candidate removed
        assert json.loads(store.values[binding.credential_secret_arn])["user_id"] == original["user_id"]


async def test_ambiguous_secret_write_requires_real_readback():
    class Client:
        def __init__(self):
            self.value = "old"

        def put_secret_value(self, **kwargs):
            self.value = kwargs["SecretString"]
            raise OSError("response lost")

        def get_secret_value(self, **kwargs):
            return {"SecretString": self.value}

    client = Client()
    await CredentialStore(client).write("fixture-secret", "replacement")
    assert client.value == "replacement"


@pytest.mark.parametrize("returned_user,accepted", [(17, True), (18, False)])
async def test_replacement_token_verified_with_its_own_identity(monkeypatch, returned_user, accepted):
    from src.gitlab import automation_credentials as credentials

    seen = []

    def provider(request):
        assert request.headers["PRIVATE-TOKEN"] == "fixture-candidate"
        seen.append(request.url.path)
        return httpx.Response(200, json={"id": returned_user, "is_admin": False} if request.url.path.endswith("/user") else {"id": 9})

    monkeypatch.setattr(credentials, "GitlabAdmin", lambda url, token: GitlabAdmin(url, token, transport=httpx.MockTransport(provider)))
    admin = SimpleNamespace(http=SimpleNamespace(base_url=URL + "/api/v4/"))
    if accepted:
        await credentials.verify_token(admin, "fixture-candidate", 17, 9)
        assert seen == ["/gitlab/api/v4/user", "/gitlab/api/v4/projects/9"]
    else:
        with pytest.raises(ProvisioningError, match="credential_identity_not_verified"):
            await credentials.verify_token(admin, "fixture-candidate", 17, 9)
        assert seen == ["/gitlab/api/v4/user"]


def test_inactive_adoption_cannot_fall_back_to_static_root(automation_env, monkeypatch):
    binding = RootBinding(
        source="gitlab",
        producer_role="arn:aws:iam::123456789012:role/webhook",
        tenant_id="tenant",
        instance=URL,
        project_id=5,
        repo="tenant/product/repo",
        product_id="product",
        adp_project_id="base",
        agent_user_id=77,
        credential_secret_arn="old",
        personas=DEFAULT_PERSONAS,
    )
    monkeypatch.setenv("ADP_MODEL_ROOT_BINDINGS", json.dumps([binding.model_dump(mode="json")]))
    monkeypatch.delenv("ADP_MODEL_ROOT_BINDINGS_PARAMETER", raising=False)
    automatic = binding.model_copy(update={"managed": True, "credential_secret_arn": "new"})
    registry.publish(automatic, "fixture-webhook-token", active=False)
    assert root_bindings() == []
    registry.publish(automatic, "fixture-webhook-token", active=True)
    registry.read_rows(refresh=True)
    assert root_bindings() == [automatic]
    registry.deactivate(automatic)
    registry.read_rows(refresh=True)
    assert root_bindings() == []
    foreign = automatic.model_copy(update={"tenant_id": "another-tenant"})
    registry.publish(foreign, "fixture-webhook-token", active=True)
    registry.read_rows(refresh=True)
    with pytest.raises(HTTPException):
        root_bindings()
