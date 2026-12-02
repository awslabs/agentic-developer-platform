"""Provider evidence remains bounded by current Product and source authority."""

import json
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace

import httpx
import pytest
from sqlalchemy import update

from src.catalog import native_work
from src.catalog.initiative_routes import NativeWorkRef
from src.products.models import ProductSourceBinding, Project
from src.shared.models.vault import ChannelTenantMap
from tests.products.test_catalog_initiatives import initiative_actor as initiative_actor_fixture
from tests.products.test_catalog_initiatives import product, ref

initiative_actor = initiative_actor_fixture

SOURCE = native_work.Source("binding", 1, 1, 123, 456, "example", 789)
REVISION = "2026-11-14T20:00:00Z"


def reference(**changes):
    return NativeWorkRef.model_validate(
        {
            "tenant_id": "tenant",
            "project_id": "project",
            "source_connection_id": "connection",
            "record_type": "story",
            "record_id": "I_example",
            "record_revision": REVISION,
            **changes,
        }
    )


@pytest.fixture
def provider(monkeypatch):
    state = {
        "status": 200,
        "payload": {
            "data": {
                "node": {
                    "__typename": "Issue",
                    "id": "I_example",
                    "updatedAt": REVISION,
                    "issueType": {"name": "Task"},
                    "repository": {"databaseId": 123, "owner": {"databaseId": 456, "login": "example"}},
                }
            }
        },
        "tokens": [],
    }

    def credentials():
        return "example-app", "fictional-private-key"

    async def mint(app, key, installation, **kwargs):
        state["tokens"].append((installation, kwargs["repository_ids"], kwargs["permissions"]))
        return "fictional-token", None

    def send(request):
        assert request.url == "https://api.github.com/graphql" and request.method == "POST"
        assert request.headers["Authorization"] == "Bearer fictional-token"
        assert json.loads(request.content)["variables"] == {"id": "I_example"}
        return httpx.Response(state["status"], json=state["payload"])

    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", credentials)
    monkeypatch.setattr("src.knowledge.github_app_service.mint_installation_token_with_expiry", mint)
    state["transport"] = httpx.MockTransport(send)
    return state


async def read(provider, **changes):
    async with httpx.AsyncClient(transport=provider["transport"]) as client:
        return await native_work.read_github(SimpleNamespace(org_id="tenant"), reference(**changes), (SOURCE,), client=client)


async def test_live_node_identity_revision_and_read_only_token_scope(provider):
    assert await read(provider) is True
    assert provider["tokens"] == [(789, [123], {"issues": "read", "contents": "read", "metadata": "read"})]


@pytest.mark.parametrize("fault", ["revision", "node", "repository", "owner", "kind"])
async def test_foreign_or_changed_provider_evidence_is_not_verified(provider, fault):
    node = provider["payload"]["data"]["node"]
    if fault == "revision":
        node["updatedAt"] = "2026-11-14T20:01:00Z"
    elif fault == "node":
        node["id"] = "I_other"
    elif fault == "repository":
        node["repository"]["databaseId"] = 321
    elif fault == "owner":
        node["repository"]["owner"]["databaseId"] = 654
    else:
        node["__typename"] = "PullRequest"
    assert await read(provider) is False


async def test_epic_and_release_require_the_provider_type(provider):
    assert await read(provider, record_type="epic") is False
    provider["payload"]["data"]["node"]["issueType"] = {"name": "Epic"}
    assert await read(provider, record_type="epic") is True
    assert await read(provider) is False
    assert await read(provider, record_type="release") is False
    provider["payload"]["data"]["node"]["__typename"] = "Release"
    assert await read(provider, record_type="release") is True


@pytest.mark.parametrize("status,expected", [(403, False), (404, False), (429, None), (503, None), (302, None)])
async def test_provider_denial_and_unavailability_are_distinct(provider, status, expected):
    provider["status"] = status
    assert await read(provider) is expected


async def test_graphql_errors_and_oversized_results_are_not_proof(provider):
    provider["payload"]["errors"] = [{"message": "provider unavailable"}]
    assert await read(provider) is None
    provider["payload"] = {"data": "x" * (native_work.MAX_RESPONSE + 1)}
    assert await read(provider) is None


@pytest.mark.parametrize("change", ["unlink", "revision", "membership"])
async def test_source_authority_is_rechecked_after_provider_read(monkeypatch, change):
    reads = []
    session = SimpleNamespace(expire_all=lambda: reads.append("expired"))

    @asynccontextmanager
    async def factory():
        yield session

    async def sources(db, actor, ref):
        reads.append("sources")
        if reads.count("sources") == 1:
            return (SOURCE,)
        return (replace(SOURCE, revision=2),) if change == "revision" else ()

    async def observed(*args):
        reads.append("provider")
        return True

    monkeypatch.setattr(native_work, "get_session_factory", lambda: factory)
    monkeypatch.setattr(native_work, "sources", sources)
    monkeypatch.setattr(native_work, "read_github", observed)
    assert await native_work.verify(SimpleNamespace(org_id="tenant"), reference()) is False
    assert reads == ["sources", "provider", "expired", "sources"]


async def test_source_query_requires_bound_repository_and_current_connection(test_client, db_session, initiative_actor, monkeypatch):
    actor = initiative_actor
    owned = await product(test_client, "Native work", db_session, actor)
    connection = ChannelTenantMap(
        id="example.native-tracker",
        org_id=actor.org_id,
        provider="github",
        provider_scope_id="example",
        installation_id="789",
        ownership_disputed=False,
    )
    db_session.add(connection)
    await db_session.flush()
    binding = ProductSourceBinding(
        id="binding",
        tenant_id=actor.org_id,
        project_id=owned["project_id"],
        installation_id=connection.id,
        provider="github",
        kind="repository",
        namespace="456",
        native_id="123",
        desired={},
        status="healthy",
        generation=1,
        revision=1,
    )
    db_session.add(binding)
    await db_session.commit()
    selected = NativeWorkRef.model_validate(ref(actor, owned["project_id"], connection.id, "story", "I_example", REVISION))
    assert await native_work.sources(db_session, actor, selected) == (SOURCE,)
    assert await native_work.sources(db_session, actor, selected.model_copy(update={"tenant_id": "foreign"})) == ()
    connection.ownership_disputed = True
    await db_session.commit()
    assert await native_work.sources(db_session, actor, selected) == ()
    connection.ownership_disputed = False
    await db_session.commit()
    await db_session.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == binding.id).values(status="revoked"))
    await db_session.commit()
    assert await native_work.sources(db_session, actor, selected) == ()
    await db_session.execute(update(ProductSourceBinding).where(ProductSourceBinding.id == binding.id).values(status="healthy"))
    await db_session.commit()
    connection.provider = "gitlab"
    await db_session.commit()
    assert await native_work.sources(db_session, actor, selected) is None
    connection.provider = "github"
    await db_session.commit()
    await db_session.execute(update(Project).where(Project.id == owned["project_id"]).values(configuration={}))
    await db_session.commit()
    assert await native_work.sources(db_session, actor, selected) == ()


async def test_provider_mints_real_scoped_token_using_absolute_github_base(monkeypatch):
    from src.knowledge import github_app_service

    calls = []
    real_client = httpx.AsyncClient

    def credentials():
        return "example-app", "fictional-key"

    def send(request):
        calls.append(str(request.url))
        if request.url.path == "/app/installations/789/access_tokens":
            assert json.loads(request.content) == {
                "repository_ids": [123],
                "permissions": {"issues": "read", "contents": "read", "metadata": "read"},
            }
            return httpx.Response(201, json={"token": "fictional-token", "expires_at": "2026-11-15T00:00:00Z"})
        assert str(request.url) == "https://api.github.com/graphql"
        assert request.headers["Authorization"] == "Bearer fictional-token"
        return httpx.Response(200, json={"data": {"node": None}})

    monkeypatch.setattr("src.admin.connections.service._get_github_app_credentials", credentials)
    monkeypatch.setattr(github_app_service, "_mint_app_jwt", lambda *args: "fictional-jwt")
    monkeypatch.setattr(native_work.httpx, "AsyncClient", lambda **kwargs: real_client(transport=httpx.MockTransport(send), **kwargs))
    assert await native_work.read_github(SimpleNamespace(org_id="tenant"), reference(), (SOURCE,)) is False
    assert calls == ["https://api.github.com/app/installations/789/access_tokens", "https://api.github.com/graphql"]


async def test_cancellation_propagates_without_turning_into_absence(monkeypatch):
    import asyncio

    @asynccontextmanager
    async def factory():
        yield SimpleNamespace()

    async def cancelled(*args):
        raise asyncio.CancelledError()

    monkeypatch.setattr(native_work, "get_session_factory", lambda: factory)
    monkeypatch.setattr(native_work, "sources", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await native_work.verify(SimpleNamespace(org_id="tenant"), reference())


@pytest.mark.parametrize("observed,status", [(True, 201), (False, 404), (None, 503)])
async def test_contribution_route_requires_actual_verifier_result(test_client, db_session, initiative_actor, monkeypatch, observed, status):
    from src.catalog import initiative_routes
    from tests.products.test_catalog_initiatives import contribution_data, initiative

    actor = initiative_actor
    owned = await product(test_client, "Verified contribution", db_session, actor)
    selected_initiative = await initiative(test_client, actor)
    connection = ChannelTenantMap(
        id="example.native-tracker",
        org_id=actor.org_id,
        provider="github",
        provider_scope_id="example",
        installation_id="789",
        ownership_disputed=False,
    )
    db_session.add(connection)
    db_session.add(
        ProductSourceBinding(
            id="binding",
            tenant_id=actor.org_id,
            project_id=owned["project_id"],
            installation_id=connection.id,
            provider="github",
            kind="repository",
            namespace="456",
            native_id="123",
            desired={},
            status="healthy",
            generation=1,
            revision=1,
        )
    )
    await db_session.commit()

    @asynccontextmanager
    async def factory():
        yield db_session

    async def provider_read(caller, ref, sources):
        assert caller == actor and ref.record_id == "I_example" and sources == (SOURCE,)
        return observed

    monkeypatch.setattr(native_work, "get_session_factory", lambda: factory)
    monkeypatch.setattr(native_work, "read_github", provider_read)
    monkeypatch.setattr(initiative_routes, "native_work_verified", native_work.verify)
    payload = contribution_data(actor, selected_initiative["id"], owned)
    payload["work_links"] = [
        {
            "work_ref": ref(actor, owned["project_id"], connection.id, "story", "I_example", REVISION),
            "valid_from": "2026-10-19T00:00:00Z",
        }
    ]
    response = await test_client.post(
        f"/v1/catalog/projects/{owned['project_id']}/contributions",
        json=payload,
        headers={"Idempotency-Key": "native-contribution"},
    )
    assert response.status_code == status, response.text


@pytest.mark.parametrize("payload", [{}, {"data": None}, {"data": {}}, {"data": []}])
async def test_malformed_graphql_response_is_unavailable(provider, payload):
    provider["payload"] = payload
    assert await read(provider) is None
