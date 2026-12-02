"""Product create -> native OAuth/provider -> verified, durable shared Profile."""

import json
from urllib.parse import unquote
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from src.gitlab import repository_routes
from src.products.models import ProductOperation, ProductSourceBinding
from src.shared.database_agent_context import get_agent_context_db
from src.shared.models.organization import TeamMembership
from tests.migrations.conftest_postgres import pg_server, pg_url, to_async_url  # noqa: F401
from tests.products.test_i08_api import mutation
from tests.products.test_managed_gitlab_source import managed_source_setup  # noqa: F401
from tests.products.test_shared_profile import knowledge_store  # noqa: F401


@pytest.fixture
async def creation(managed_source_setup, monkeypatch):  # noqa: F811
    source = managed_source_setup
    source["url"] = f"/v1/products/{source['product'].id}/gitlab/repositories"
    state = source["state"]
    state.update(repositories={}, creates=0, create_payloads=[], lose_response=False, readback_overrides={}, readback_omit=[])
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "false")

    async def provider(request):
        path = unquote(request.url.path.removeprefix("/gitlab/api/v4/"))
        if request.method == "POST":
            assert path == "projects"
            body = json.loads(request.content)
            assert body["namespace_id"] == source["home"].group_id
            assert body["visibility"] == "private" and body["initialize_with_readme"] is True
            state["create_payloads"].append(body)
            full_path = source["home"].full_path + "/" + body["path"]
            if full_path in state["repositories"]:
                return httpx.Response(400, json={"message": "already exists"})
            state["creates"] += 1
            row = {
                **source["repository"],
                "id": 10,
                "creator_id": 11,
                "archived": False,
                "name": body["name"],
                "description": body["description"],
                "path_with_namespace": full_path,
                # Model instance/group defaults as enabled unless explicitly
                # overridden by the request, rather than echoing safe values.
                "auto_devops_enabled": body.get("auto_devops_enabled", True),
                "shared_runners_enabled": body.get("shared_runners_enabled", True),
                "group_runners_enabled": body.get("group_runners_enabled", True),
            }
            state["repositories"][full_path] = row
            if state["lose_response"]:
                state["lose_response"] = False
                raise httpx.ReadTimeout("Provider accepted creation; response lost")
            return httpx.Response(201, json=row)
        assert request.method == "GET"
        row = state["repositories"].get(path.removeprefix("projects/"))
        if row:
            row = {**row, **state["readback_overrides"]}
            for field in state["readback_omit"]:
                row.pop(field, None)
        return httpx.Response(200, json=row) if row else httpx.Response(404, json={"message": "missing"})

    state["provider_request"] = provider
    return source


async def test_create_is_visible_in_shared_profile_without_manual_binding(creation, test_client, db_session, knowledge_store):  # noqa: F811
    source = creation
    headers = mutation(1, "create_gitlab_123456")
    result = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert result.status_code == 201, result.text
    assert result.json()["status"] == "healthy"
    profile = (await test_client.get(f"/v1/products/{source['product'].id}/profile")).json()
    assert len(profile["resources"]) == 1
    resource = profile["resources"][0]
    assert resource["label"] == source["home"].full_path + "/checkout"
    assert resource["bindings"][0]["project_id"] == profile["base_project_id"]
    assert resource["bindings"][0]["status"] == "healthy"
    assert next(item for item in profile["completion"]["sections"] if item["id"] == "repositories")["status"] == "complete"
    replay = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert replay.status_code == 200 and replay.json()["id"] == result.json()["id"]
    assert source["state"]["creates"] == 1
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 1
    assert "ephemeral-fixture-token" not in result.text


async def test_creation_selects_hosting_defaults_and_keeps_explicit_group_ci_available(creation, test_client):
    source = creation
    result = await test_client.post(source["url"], json={"name": "checkout"}, headers=mutation(1, "ci_defaults_gitlab_1234"))
    assert result.status_code == 201, result.text
    body = source["state"]["create_payloads"][0]
    assert body["auto_devops_enabled"] is False
    assert body["shared_runners_enabled"] is False
    assert body["group_runners_enabled"] is True
    # CI/CD remains available for a later explicit .gitlab-ci.yml and group
    # runner. Do not disable jobs or install an external/automatic CI config.
    assert not {"jobs_enabled", "builds_enabled", "builds_access_level", "ci_config_path", "import_url"} & body.keys()
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1


@pytest.mark.parametrize("stage", ["create", "interrupted_retry"])
@pytest.mark.parametrize("field", ["auto_devops_enabled", "shared_runners_enabled", "group_runners_enabled"])
@pytest.mark.parametrize("invalid", ["opposite", "missing", "null", "string", "integer"])
async def test_creation_requires_independent_exact_ci_defaults(creation, test_client, db_session, stage, field, invalid):
    source = creation
    state = source["state"]
    headers = mutation(1, "unverified_ci_gitlab_1234")
    if stage == "interrupted_retry":
        state["lose_response"] = True
        first = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
        assert first.status_code == 404, first.text
        assert state["creates"] == 1
    desired = field == "group_runners_enabled"
    if invalid == "missing":
        state["readback_omit"] = [field]
    else:
        state["readback_overrides"] = {
            field: {"opposite": not desired, "null": None, "string": str(desired).lower(), "integer": int(desired)}[invalid]
        }
    result = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "gitlab_repository_ci_defaults_unverified"
    assert state["creates"] == len(state["create_payloads"]) == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 0
    await db_session.refresh(source["product"])
    assert source["product"].revision == 1
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "createGitlabRepository"))
    assert operation.state == "pending"
    assert state["exchanges"] == state["revocations"] == (2 if stage == "interrupted_retry" else 1)


async def test_completed_creation_replay_preserves_later_ci_configuration(creation, test_client, db_session):
    source = creation
    state = source["state"]
    headers = mutation(1, "completed_ci_gitlab_1234")
    created = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert created.status_code == 201, created.text
    row = next(iter(state["repositories"].values()))
    row.update(auto_devops_enabled=True, shared_runners_enabled=True, group_runners_enabled=False, ci_config_path=".gitlab-ci.yml")
    expected = dict(row)
    replay = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert replay.status_code == 200 and replay.json()["id"] == created.json()["id"]
    assert row == expected
    assert state["exchanges"] == state["revocations"] == state["creates"] == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 1


@pytest.mark.parametrize("knowledge_backend", ["missing_database", "missing_registry"])
async def test_created_repository_profile_survives_uninstalled_knowledge(creation, test_client, db_session, app, pg_url, knowledge_backend):  # noqa: F811
    source = creation
    created = await test_client.post(source["url"], json={"name": "checkout"}, headers=mutation(1, "knowledge_gitlab_1234"))
    assert created.status_code == 201, created.text
    profile_url = f"/v1/products/{source['product'].id}/profile"
    project = (await test_client.get(source["root"])).json()
    rid = project["shared_profile"]["resources"][0]["id"]
    saved = await test_client.patch(
        profile_url,
        json={
            "profile_configuration": {
                "repositories": {rid: {"purpose": "product_code", "label": "Checkout service"}},
                "default_repository": rid,
            }
        },
        headers=mutation(2, "knowledge_profile_1234"),
    )
    assert saved.status_code == 200, saved.text

    # Use a real asyncpg connection: a missing database raises a raw driver error,
    # whereas an absent registry table is wrapped by SQLAlchemy after connection.
    url = make_url(to_async_url(pg_url))
    if knowledge_backend == "missing_database":
        url = url.set(database=f"absent_knowledge_{uuid4().hex}")
    engine = create_async_engine(url)
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    async def knowledge_session():
        async with sessions() as session:
            yield session

    app.dependency_overrides[get_agent_context_db] = knowledge_session
    try:
        response = await test_client.get(profile_url)
        assert response.status_code == 200, response.text
        assert response.headers["cache-control"] == "no-store"
        profile = response.json()
        assert profile["base_project_id"] == source["root"].rsplit("/", 1)[1]
        assert profile["revision"] == saved.json()["revision"]
        assert profile["resources"] == saved.json()["shared_profile"]["resources"]
        assert profile["resources"][0]["label"] == "Checkout service"
        assert profile["resources"][0]["default"] is True
        assert profile["knowledge_count"] is None
        sections = {section["id"]: section["status"] for section in profile["completion"]["sections"]}
        assert sections["knowledge"] == "unavailable"
        assert sections["repositories"] == "complete"
        assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 1
        assert source["state"]["creates"] == 1
    finally:
        app.dependency_overrides.pop(get_agent_context_db)
        await engine.dispose()


@pytest.mark.parametrize("failure", ["provider_response", "before_link"])
async def test_interrupted_creation_reconciles_without_duplicate(creation, test_client, db_session, monkeypatch, failure):
    source = creation
    headers = mutation(1, "retry_gitlab_123456")
    if failure == "provider_response":
        source["state"]["lose_response"] = True
    else:
        original = repository_routes.authority
        calls = 0

        async def interrupted(*args):
            nonlocal calls
            calls += 1
            if calls == 2:
                from fastapi import HTTPException

                raise HTTPException(503, detail={"code": "temporary_failure"})
            return await original(*args)

        monkeypatch.setattr(repository_routes, "authority", interrupted)
    first = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert first.status_code in (404, 503), first.text
    assert source["state"]["creates"] == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 0
    retry = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert retry.status_code == 201, retry.text
    assert retry.json()["status"] == "healthy"
    assert source["state"]["creates"] == 1
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 2
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.operation == "createGitlabRepository"))
    assert operation.state == "succeeded" and operation.provider_operation_id == "10"


@pytest.mark.parametrize("changed", ["description", "creator_id", "namespace"])
async def test_does_not_adopt_unrelated_repository(creation, test_client, db_session, changed):
    source = creation
    source["state"]["lose_response"] = True
    headers = mutation(1, "unrelated_gitlab_1234")
    await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    row = next(iter(source["state"]["repositories"].values()))
    row[changed] = {"description": "Someone else's repository", "creator_id": 99, "namespace": {"id": 99, "kind": "group"}}[changed]
    retry = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert retry.status_code in (404, 409), retry.text
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 0
    assert source["state"]["creates"] == 1


async def test_permission_revocation_blocks_retry(creation, test_client, db_session):
    source = creation
    source["state"]["lose_response"] = True
    headers = mutation(1, "revoke_gitlab_123456")
    await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    await db_session.execute(delete(TeamMembership))
    await db_session.commit()
    denied = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert denied.status_code in (403, 404), denied.text
    assert source["state"]["exchanges"] == 1


async def test_retry_finishes_a_manually_linked_created_repository(creation, test_client, db_session):
    source = creation
    source["state"]["lose_response"] = True
    headers = mutation(1, "manual_recover_gitlab_1234")
    await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    linked = await test_client.post(
        source["root"] + "/bindings", json={**source["selection"], "native_id": "10"}, headers=mutation(1, "manual_link_gitlab_1234")
    )
    assert linked.status_code == 201, linked.text
    retry = await test_client.post(source["url"], json={"name": "checkout"}, headers=headers)
    assert retry.status_code == 201, retry.text
    assert retry.json()["id"] == linked.json()["id"] and retry.json()["status"] == "healthy"
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 1
    assert source["state"]["creates"] == 1


async def test_viewer_cannot_create_even_with_product_visibility(creation, test_client, db_session):
    from sqlalchemy import update

    await db_session.execute(update(TeamMembership).values(role="viewer"))
    await db_session.commit()
    result = await test_client.post(creation["url"], json={"name": "checkout"}, headers=mutation(1, "viewer_gitlab_123456"))
    assert result.status_code == 403, result.text
    assert creation["state"]["exchanges"] == 0


async def test_changed_request_cannot_reuse_a_creation_receipt(creation, test_client):
    headers = mutation(1, "conflict_gitlab_123456")
    result = await test_client.post(creation["url"], json={"name": "checkout"}, headers=headers)
    assert result.status_code == 201, result.text
    result = await test_client.post(creation["url"], json={"name": "other"}, headers=headers)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "idempotency_conflict"
    assert creation["state"]["creates"] == 1


@pytest.mark.parametrize(
    "body,revision,status",
    [
        ({"name": "../elsewhere"}, 1, 422),
        ({"name": "repo", "namespace_id": 99}, 1, 422),
        ({"name": "repo", "auto_devops_enabled": True}, 1, 422),
        ({"name": "repo", "shared_runners_enabled": True}, 1, 422),
        ({"name": "repo", "group_runners_enabled": False}, 1, 422),
        ({"name": "repo"}, 2, 412),
    ],
)
async def test_invalid_create_has_no_provider_effect(creation, test_client, body, revision, status):
    result = await test_client.post(creation["url"], json=body, headers=mutation(revision, "invalid_gitlab_123456"))
    assert result.status_code == status, result.text
    assert creation["state"]["creates"] == creation["state"]["exchanges"] == 0
