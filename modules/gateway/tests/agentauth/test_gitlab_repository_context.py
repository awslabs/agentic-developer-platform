"""Optional context survives real GitLab Product admission and protected replay."""

import asyncio
import copy
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import async_sessionmaker

from src.agentauth import external_roots, repository_context_routes
from src.agentauth.bootstrap import envelope_digest
from src.products.models import ProjectRun
from tests.agentauth.test_external_roots import post
from tests.agentauth.test_gitlab_product_execution import product_root as product_root_fixture
from tests.agentauth.test_gitlab_product_execution import root_client as root_client_fixture
from tests.agentauth.test_gitlab_product_execution import store as store_fixture
from tests.agentauth.test_gitlab_product_execution import sts as sts_fixture

product_root = product_root_fixture
root_client = root_client_fixture
store = store_fixture
sts = sts_fixture
SOURCE = {"provider": "gitlab", "instance": "https://gitlab.example", "repository_id": 7, "repository": "group/repo", "issue": 12}


def context(status="resolved"):
    value = {"schema_version": 1, "status": status, "source": SOURCE, "choices": []}
    if status == "resolved":
        value.update(
            product={"id": "product", "name": "Product"},
            project={"id": "project", "name": "Project"},
            superplane={"status": "resolved", "selected_workspace_id": "workspace", "workspaces": [{"id": "workspace", "name": "Workspace"}]},
        )
    return value


@pytest.mark.parametrize("mode", ["success", "delayed", "sql_failure", "timeout"])
async def test_real_admission_uses_isolated_optional_session(product_root, root_client, store, db_session, monkeypatch, mode):
    document, _ = product_root
    factory = async_sessionmaker(db_session.bind, expire_on_commit=False)
    monkeypatch.setattr(repository_context_routes, "get_session_factory", lambda: factory)
    real = repository_context_routes.resolve_source_work_context
    sessions = []

    async def resolve(db, **kwargs):
        sessions.append(db)
        assert db is not db_session
        if mode == "delayed":
            await asyncio.sleep(0.8)
        if mode == "sql_failure":
            await db.execute(text("SELECT * FROM intentionally_missing_context_table"))
        if mode == "timeout":
            raise TimeoutError("private dependency endpoint")
        return await real(db, **kwargs)

    monkeypatch.setattr(repository_context_routes, "resolve_source_work_context", resolve)
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    final = response.json()["envelope"]
    value = final["repository_context"]
    assert value["source"] == SOURCE
    assert value["status"] == ("resolved" if mode in {"success", "delayed"} else "unavailable")
    if value["status"] == "resolved":
        assert value["product"] == {"id": "product", "name": "Product"}
        assert value["project"] == {"id": "project", "name": "Project"}
    assert len(sessions) == 1
    record = store._read("TENANT#tenant", "EXEC#root-a")
    assert json.loads(record["repository_context"]["S"]) == value
    assert record["envelope_digest"]["S"] == envelope_digest(final)
    attribution = await db_session.get(ProjectRun, ("tenant", "root-a"))
    assert attribution.product_id == "product"
    # Read failure/cancellation did not poison the required admission session.
    assert (await db_session.execute(text("SELECT 1"))).scalar() == 1
    monkeypatch.setattr(repository_context_routes, "planning_context", AsyncMock(side_effect=AssertionError("replay must not query")))
    assert (await post(root_client, document)).json()["envelope"] == final


async def test_lookup_timeout_is_optional(product_root, root_client, store, monkeypatch):
    document, _ = product_root
    cancelled = []

    async def stalled(**kwargs):
        try:
            await asyncio.sleep(30)
        finally:
            cancelled.append(True)

    monkeypatch.setattr(repository_context_routes, "planning_context", stalled)
    response = await post(root_client, document)
    assert response.status_code == 200, response.text
    assert response.json()["envelope"]["repository_context"] == context("unavailable")
    assert cancelled == [True]


@pytest.mark.parametrize("winner_status", ["resolved", "unavailable"])
@pytest.mark.parametrize("changed_payload", [False, True])
async def test_real_root_write_race_only_adopts_context(product_root, root_client, store, monkeypatch, winner_status, changed_payload):
    document, _ = product_root
    monkeypatch.setattr(
        repository_context_routes, "planning_context", AsyncMock(return_value=context("unavailable" if winner_status == "resolved" else "resolved"))
    )
    original = store.provision_pending
    winners = []

    def competing_write(**kwargs):
        monkeypatch.setattr(store, "provision_pending", original)
        winner = copy.deepcopy(kwargs["envelope"])
        winner["repository_context"] = context(winner_status)
        if changed_payload:
            winner["message"] = "different work"
        gitlab = json.loads(kwargs["execution_metadata"]["gitlab_binding"]["S"])
        external_roots.provision_root(store, winner, source="gitlab", human_id="human", team_id="team", now=kwargs["now"], gitlab_context=gitlab)
        winners.append(winner)
        return original(**kwargs)

    monkeypatch.setattr(store, "provision_pending", competing_write)
    response = await post(root_client, document)
    if changed_payload:
        assert response.status_code == 403, response.text
    else:
        assert response.status_code == 200, response.text
        assert response.json()["envelope"] == winners[0]
        assert response.json()["envelope"]["repository_context"] == context(winner_status)
    assert len(winners) == 1


async def test_legacy_gitlab_root_keeps_absence(product_root, root_client, store, monkeypatch):
    document, _ = product_root

    async def legacy(envelope, context, store):
        envelope.pop("repository_context", None)

    original = external_roots.enrich_gitlab_context
    monkeypatch.setattr(external_roots, "enrich_gitlab_context", legacy)
    first = await post(root_client, document)
    assert first.status_code == 200, first.text
    monkeypatch.setattr(external_roots, "enrich_gitlab_context", original)
    lookup = AsyncMock(side_effect=AssertionError("legacy context must remain absent"))
    monkeypatch.setattr(repository_context_routes, "planning_context", lookup)
    second = await post(root_client, document)
    assert second.status_code == 200, second.text
    assert second.json()["envelope"] == first.json()["envelope"]
    assert "repository_context" not in second.json()["envelope"]
    lookup.assert_not_awaited()


async def test_context_does_not_enable_gitlab_superplane_persona(product_root, root_client, monkeypatch):
    document, _ = product_root
    document["envelope"]["persona"] = "superplane-operator"
    lookup = AsyncMock(return_value=context())
    monkeypatch.setattr(repository_context_routes, "planning_context", lookup)
    assert (await post(root_client, document)).status_code == 403
    lookup.assert_not_awaited()
