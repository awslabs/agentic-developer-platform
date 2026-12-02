"""Original catalog events through the mounted API and real HTTP provenance client."""

import importlib.util
import io
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from functools import partial
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from anyio import from_thread, to_thread
from httpx import ASGITransport, AsyncClient
from sqlalchemy import update

from src.auth.dependencies import get_current_user
from src.catalog import initiative_routes, native_work, provenance_routes
from src.catalog.models import CatalogChange, ContributionVersion, InitiativeVersion, MembershipVersion, PortfolioVersion
from src.products.models import ProductProjectBinding, ProductSourceBinding, Project
from src.shared.models.onboarding import TenantMembership
from src.shared.models.vault import ChannelTenantMap
from tests.products.test_catalog_initiatives import contribution_data, product, ref
from tests.products.test_catalog_native_work import REVISION
from tests.products.test_catalog_native_work import provider as provider_fixture
from tests.products.test_catalog_portfolios import add_product, create_portfolio, create_product

pytest_plugins = ["tests.products.test_catalog_portfolios", "tests.products.test_catalog_initiatives"]
provider = provider_fixture


@pytest.fixture(autouse=True)
def product_profile_enabled(monkeypatch):
    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")


ADAPTER = Path(__file__).resolve().parents[2] / ".." / "insights" / "emitter" / "registry_adapter.py"
spec = importlib.util.spec_from_file_location("catalog_provenance_adapter", ADAPTER.resolve())
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


def http_catalog(client, product_id):
    def opener(request, timeout):
        path = urlsplit(request.full_url)
        response = from_thread.run(client.get, path.path + "?" + path.query)
        if response.status_code >= 400:
            raise HTTPError(request.full_url, response.status_code, response.text, response.headers, None)
        return io.BytesIO(response.content)

    return adapter.CatalogAPI("https://example.test/v1/catalog", lambda: {}, opener=opener, product_id=product_id)


async def old_readback(client, product_id, subject, change_id):
    return await to_thread.run_sync(partial(http_catalog(client, product_id).readback, subject, change_id=change_id))


@pytest.mark.asyncio
async def test_portfolio_and_membership_original_bytes_after_new_heads(test_client, db_session, catalog_editor):
    actor = catalog_editor
    created = await create_product(test_client, "historical-product")
    portfolio = await create_portfolio(test_client, "Before", actor)
    membership = await add_product(test_client, actor, portfolio, created, "historical-membership")
    original = await db_session.get(PortfolioVersion, (actor.org_id, "adp.catalog", portfolio["id"], 1))
    edge = await db_session.get(MembershipVersion, (actor.org_id, membership["id"], 1))
    project_id, product_id = created["project_id"], created["product_id"]
    changed = await test_client.patch(
        f"/v1/catalog/portfolios/{portfolio['id']}",
        json={"name": "After", "owner_ref": {"kind": "user", "id": actor.user_id}, "lifecycle_status": "active"},
        headers={"Idempotency-Key": "historical-portfolio-edit", "If-Match": "1"},
    )
    assert changed.status_code == 200, changed.text
    closed = await test_client.patch(
        f"/v1/catalog/portfolios/{portfolio['id']}/memberships/{membership['id']}",
        json={"valid_to": "2026-10-21T00:00:00Z"},
        headers={"Idempotency-Key": "historical-close", "If-Match": "1"},
    )
    assert closed.status_code == 200, closed.text
    for result, row, kind in ((portfolio, original, "portfolio"), (membership, edge, "portfolio_product")):
        subject = ref(actor, project_id, "adp.catalog", kind, result["id"])
        body = await old_readback(test_client, product_id, subject, result["change_id"])
        assert body["subject_ref"] == subject
        assert body["source_event_id"] == result["change_id"]
        assert body["source_event_time"] == row.recorded_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
        assert body["mapping_version"] == "catalog-1"
        if kind == "portfolio":
            assert body["source_snapshot"]["data"] == row.data
        else:
            assert body["source_snapshot"]["product_ref"]["record_revision"] == str(row.product_revision)
        if kind == "portfolio_product":
            assert body["relationship_version"]["relationship_revision"] == "1"
            assert body["relationship_version"]["from_ref"] == body["source_snapshot"]["portfolio_ref"]
            assert body["relationship_version"]["to_ref"] == body["source_snapshot"]["product_ref"]
            assert "valid_to" not in body["source_snapshot"]
    assert (await db_session.get(PortfolioVersion, (actor.org_id, "adp.catalog", portfolio["id"], 2))).data["name"] == "After"
    assert (await db_session.get(MembershipVersion, (actor.org_id, membership["id"], 2))).valid_to is not None
    with pytest.raises(adapter.AdmissionError, match="different revision"):
        await old_readback(test_client, product_id, ref(actor, project_id, "adp.catalog", "portfolio", portfolio["id"], "2"), portfolio["change_id"])
    await db_session.execute(update(TenantMembership).where(TenantMembership.user_id == actor.user_id).values(role="member"))
    await db_session.commit()
    denied = await test_client.get(
        f"/v1/catalog/changes/{portfolio['change_id']}/revision", params={"product_id": product_id, "project_id": project_id}
    )
    assert denied.status_code == 404 and "Before" not in denied.text


@pytest.mark.asyncio
async def test_initiative_contribution_paging_and_missing_versions(test_client, db_session, app, initiative_actor, monkeypatch):
    monkeypatch.setattr(native_work, "authorize", initiative_routes.native_work_verified)
    actor = initiative_actor
    created = await product(test_client, "History", db_session, actor)
    project_id, product_id = created["project_id"], created["product_id"]
    selected = await test_client.post(
        "/v1/catalog/initiatives", json={"name": "Before", "status": "planned"}, headers={"Idempotency-Key": "history-initiative"}
    )
    assert selected.status_code == 201, selected.text
    selected = selected.json()
    contribution = await test_client.post(
        f"/v1/catalog/projects/{project_id}/contributions",
        json=contribution_data(actor, selected["id"], created),
        headers={"Idempotency-Key": "history-contribution"},
    )
    assert contribution.status_code == 201, contribution.text
    contribution = contribution.json()
    earlier = await db_session.get(ContributionVersion, (actor.org_id, "adp.catalog", contribution["id"], 1))
    initiative_row = await db_session.get(InitiativeVersion, (actor.org_id, "adp.catalog", selected["id"], 1))
    revised = await test_client.patch(
        f"/v1/catalog/initiatives/{selected['id']}",
        json={"name": "After", "status": "done"},
        headers={"Idempotency-Key": "history-initiative-edit", "If-Match": "1"},
    )
    assert revised.status_code == 200, revised.text
    next_data = contribution_data(actor, selected["id"], created)
    next_data["initiative_ref"]["record_revision"] = "2"
    next_data["objective"] = "Revised contribution"
    revised_contribution = await test_client.patch(
        f"/v1/catalog/projects/{project_id}/contributions/{contribution['id']}",
        json=next_data,
        headers={"Idempotency-Key": "history-contribution-edit", "If-Match": "1"},
    )
    assert revised_contribution.status_code == 200, revised_contribution.text
    for result, row, kind in ((selected, initiative_row, "initiative"), (contribution, earlier, "contribution")):
        subject = ref(actor, project_id, "adp.catalog", kind, result["id"])
        body = await old_readback(test_client, product_id, subject, result["change_id"])
        assert body["source_event_id"] == result["change_id"]
        assert body["recorded_at"] == row.recorded_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
        if kind == "initiative":
            assert body["source_snapshot"]["data"] == row.data
        else:
            assert body["source_snapshot"]["data"]["work_links"] == row.work_links
            assert body["source_snapshot"]["data"]["objective"] == row.data["objective"]
            assert body["relationship_version"]["from_ref"] == row.data["initiative_ref"]
            assert body["relationship_version"]["to_ref"] == subject
    assert (await db_session.get(ContributionVersion, (actor.org_id, "adp.catalog", contribution["id"], 2))).data[
        "objective"
    ] == "Revised contribution"
    params = {"project_id": project_id, "product_id": product_id, "limit": 1}
    collected = []
    cursor = None
    restarted = None
    first_cursor = None
    for _ in range(10):
        if cursor and restarted is None:
            from src.app import create_app

            another_app = create_app()
            another_app.dependency_overrides.update(app.dependency_overrides)
            restarted = AsyncClient(transport=ASGITransport(app=another_app), base_url="http://test")
        client = restarted or test_client
        page = await client.get("/v1/catalog/changes", params={**params, **({"cursor": cursor} if cursor else {})})
        assert page.status_code == 200, page.text
        assert len(page.json()["items"]) == 1
        collected.extend(page.json()["items"])
        cursor = page.json()["next_cursor"]
        if first_cursor is None:
            first_cursor = cursor
        if cursor is None:
            assert page.json()["complete"] is True
            break
    assert {selected["change_id"], contribution["change_id"]} <= {item["change_id"] for item in collected}
    assert len({item["change_id"] for item in collected}) == len(collected)
    if restarted:
        await restarted.aclose()
    project_row = await db_session.get(Project, (actor.org_id, project_id))
    project_row.configuration = {"basic": {"trackers": []}}
    await db_session.commit()
    invalidated = await test_client.get("/v1/catalog/changes", params={**params, "cursor": first_cursor})
    assert invalidated.status_code == 409 and invalidated.json()["detail"]["code"] == "snapshot_invalidated"
    missing = await test_client.get("/v1/catalog/changes/missing/revision", params=params)
    assert missing.status_code == 404 and missing.json()["detail"]["code"] == "not_found"
    await db_session.execute(
        update(CatalogChange)
        .where(CatalogChange.tenant_id == actor.org_id, CatalogChange.id == contribution["change_id"])
        .values(native_record_revision="99")
    )
    await db_session.commit()
    with pytest.raises(adapter.CatalogRevisionUnavailable, match="revision_unresolvable"):
        await old_readback(
            test_client, product_id, ref(actor, project_id, "adp.catalog", "contribution", contribution["id"]), contribution["change_id"]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize(("final_grant", "status"), [(False, 404), (None, 503)])
async def test_nested_source_revocation_at_release(test_client, db_session, initiative_actor, monkeypatch, final_grant, status):
    actor = initiative_actor
    created = await product(test_client, "Source Revocation", db_session, actor)
    selected = await test_client.post(
        "/v1/catalog/initiatives", json={"name": "Private", "status": "planned"}, headers={"Idempotency-Key": "source-revocation-initiative"}
    )
    assert selected.status_code == 201, selected.text
    linked = await test_client.post(
        f"/v1/catalog/projects/{created['project_id']}/contributions",
        json=contribution_data(actor, selected.json()["id"], created),
        headers={"Idempotency-Key": "source-revocation-contribution"},
    )
    assert linked.status_code == 201, linked.text
    calls = 0

    async def grant_then_revoke(caller, reference):
        nonlocal calls
        calls += 1
        return True if calls <= 2 else final_grant

    monkeypatch.setattr(native_work, "authorize", grant_then_revoke)
    denied = await test_client.get(
        f"/v1/catalog/changes/{linked.json()['change_id']}/revision",
        params={"product_id": created["product_id"], "project_id": created["project_id"]},
    )
    assert denied.status_code == status and "Private" not in denied.text
    assert calls > 2


@pytest.mark.asyncio
async def test_current_scope_revocation_and_cursor_replay(test_client, db_session, app, catalog_editor):
    actor = catalog_editor
    created = await create_product(test_client, "revoked_product_key")
    portfolio = await create_portfolio(test_client, "Private", actor)
    membership = await add_product(test_client, actor, portfolio, created, "revoked-member")
    params = {"product_id": created["product_id"], "project_id": created["project_id"]}
    path = f"/v1/catalog/changes/{membership['change_id']}/revision"
    page = await test_client.get("/v1/catalog/changes", params={**params, "limit": 1})
    assert page.status_code == 200 and page.json()["next_cursor"]
    for altered in ({**params, "project_id": "foreign-project"}, {**params, "product_id": "foreign-product"}):
        denied = await test_client.get(path, params=altered)
        assert denied.status_code == 404 and "Private" not in denied.text
    forged = await test_client.get("/v1/catalog/changes/forged/revision", params=params)
    assert forged.status_code == 404 and membership["id"] not in forged.text
    app.dependency_overrides[get_current_user] = lambda: actor.model_copy(update={"org_id": "other-tenant", "user_id": "other-user"})
    foreign = await test_client.get(path, params=params)
    assert foreign.status_code == 404 and membership["id"] not in foreign.text
    app.dependency_overrides[get_current_user] = lambda: actor
    await db_session.execute(
        update(ProductProjectBinding).where(ProductProjectBinding.project_id == created["project_id"]).values(valid_to=datetime.now(UTC))
    )
    await db_session.commit()
    revoked = await test_client.get(path, params=params)
    assert revoked.status_code == 404 and membership["id"] not in revoked.text
    replay = await test_client.get("/v1/catalog/changes", params={**params, "limit": 1, "cursor": page.json()["next_cursor"]})
    assert replay.status_code == 404 and membership["id"] not in replay.text


@pytest.mark.asyncio
async def test_registry_admits_exact_event_and_quarantines_missing(test_client, db_session, catalog_editor):
    actor = catalog_editor
    created = await create_product(test_client, "registry-product")
    portfolio = await create_portfolio(test_client, "First", actor)
    await add_product(test_client, actor, portfolio, created, "registry-member")
    subject = ref(actor, created["project_id"], "adp.catalog", "portfolio", portfolio["id"])
    catalog = http_catalog(test_client, created["product_id"])

    class Sink:
        def __init__(self):
            self.facts = []
            self.reasons = []

        def admit(self, key, fact):
            self.facts.append(fact)
            return None

        def quarantine(self, reason):
            self.reasons.append(reason)

    sink = Sink()
    registry = adapter.RegistryAdapter(None, catalog, lambda *args: True, sink, "catalog-1")
    fact = await to_thread.run_sync(partial(registry.ingest_catalog, subject, actor.user_id, change_id=portfolio["change_id"]))
    persisted = await db_session.get(CatalogChange, (actor.org_id, portfolio["change_id"]))
    assert fact["source_event_id"] == persisted.id
    assert fact["source_snapshot"]["data"]["name"] == "First"
    assert fact["source_event_time"] == persisted.recorded_at.replace(tzinfo=UTC).isoformat().replace("+00:00", "Z")
    assert await to_thread.run_sync(partial(registry.ingest_catalog, subject, actor.user_id, change_id="missing")) is None
    assert sink.reasons[-1]["reason"] == "revision_unresolvable"


@pytest.fixture
async def native_history(test_client, db_session, initiative_actor, monkeypatch, provider):
    actor = initiative_actor
    owned = await product(test_client, "Native history", db_session, actor)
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

    @asynccontextmanager
    async def factory():
        yield db_session

    original_read = native_work.read_github

    async def provider_read(caller, reference, selected, **kwargs):
        async with AsyncClient(transport=provider["transport"]) as client:
            return await original_read(caller, reference, selected, client=client, **kwargs)

    monkeypatch.setattr(native_work, "get_session_factory", lambda: factory)
    monkeypatch.setattr(native_work, "read_github", provider_read)
    monkeypatch.setattr(initiative_routes, "native_work_verified", native_work.verify)
    selected = await test_client.post(
        "/v1/catalog/initiatives", json={"name": "Native initiative", "status": "planned"}, headers={"Idempotency-Key": "native-initiative"}
    )
    assert selected.status_code == 201, selected.text
    data = contribution_data(actor, selected.json()["id"], owned)
    data["work_links"] = [
        {
            "work_ref": ref(actor, owned["project_id"], connection.id, "story", "I_example", REVISION),
            "valid_from": "2026-10-19T00:00:00Z",
        }
    ]
    linked = await test_client.post(
        f"/v1/catalog/projects/{owned['project_id']}/contributions", json=data, headers={"Idempotency-Key": "native-contribution"}
    )
    assert linked.status_code == 201, linked.text
    return actor, owned, linked.json(), data, connection, binding


@pytest.mark.asyncio
async def test_native_history_survives_head_change_but_stale_writes_fail(test_client, db_session, native_history, provider):
    actor, owned, created, data, _, _ = native_history
    params = {"product_id": owned["product_id"], "project_id": owned["project_id"]}
    path = f"/v1/catalog/changes/{created['change_id']}/revision"
    before = await test_client.get(path, params=params)
    assert before.status_code == 200, before.text
    page = await test_client.get("/v1/catalog/changes", params=params)
    assert page.status_code == 200, page.text
    provider["payload"]["data"]["node"]["updatedAt"] = "2026-11-14T20:01:00Z"
    after = await test_client.get(path, params=params)
    assert after.status_code == 200, after.text
    assert after.json() == before.json()
    retained = await db_session.get(ContributionVersion, (actor.org_id, "adp.catalog", created["id"], 1))
    assert after.json()["source_snapshot"]["data"]["work_links"] == retained.work_links
    assert retained.work_links[0]["work_ref"]["record_revision"] == REVISION
    replay = await test_client.get("/v1/catalog/changes", params=params)
    assert replay.status_code == 200, replay.text
    assert replay.json()["items"] == page.json()["items"]
    subject = ref(actor, owned["project_id"], "adp.catalog", "contribution", created["id"])
    assert await old_readback(test_client, owned["product_id"], subject, created["change_id"]) == before.json()
    stale = await test_client.post(
        f"/v1/catalog/projects/{owned['project_id']}/contributions", json=data, headers={"Idempotency-Key": "stale-native-write"}
    )
    assert stale.status_code == 404, stale.text


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["binding", "membership", "connection", "repository", "owner", "kind"])
async def test_native_history_still_checks_current_access(test_client, db_session, native_history, provider, revocation):
    actor, owned, created, _, connection, binding = native_history
    params = {"product_id": owned["product_id"], "project_id": owned["project_id"]}
    path = f"/v1/catalog/changes/{created['change_id']}/revision"
    assert (await test_client.get(path, params=params)).status_code == 200
    node = provider["payload"]["data"]["node"]
    node["updatedAt"] = "2026-11-14T20:01:00Z"
    if revocation == "binding":
        binding.status = "unlinked"
        binding.unlinked_at = datetime.now(UTC)
    elif revocation == "membership":
        await db_session.execute(update(TenantMembership).where(TenantMembership.tenant_id == actor.org_id).values(revoked_at=datetime.now(UTC)))
    elif revocation == "connection":
        connection.ownership_disputed = True
    elif revocation == "repository":
        node["repository"]["databaseId"] = 321
    elif revocation == "owner":
        node["repository"]["owner"]["databaseId"] = 654
    else:
        node["__typename"] = "PullRequest"
    await db_session.commit()
    denied = await test_client.get(path, params=params)
    assert denied.status_code == 404, denied.text
    assert created["id"] not in denied.text and "I_example" not in denied.text
    page = await test_client.get("/v1/catalog/changes", params=params)
    assert page.status_code in (404, 409), page.text
    assert created["id"] not in page.text and "I_example" not in page.text


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["initiative", "portfolio"])
async def test_relationship_eligibility_uses_page_watermark(test_client, db_session, initiative_actor, monkeypatch, kind):
    actor = initiative_actor
    owned = await product(test_client, "Watermark history", db_session, actor)
    records = []
    for name in ("First linked", "Not yet linked", "Last linked"):
        if kind == "portfolio":
            records.append(await create_portfolio(test_client, name, actor))
        else:
            response = await test_client.post("/v1/catalog/initiatives", json={"name": name, "status": "planned"}, headers={"Idempotency-Key": name})
            assert response.status_code == 201, response.text
            records.append(response.json())

    async def link(record, key):
        if kind == "portfolio":
            return await add_product(test_client, actor, record, owned, key)
        data = contribution_data(actor, record["id"], owned)
        data["work_links"] = []
        response = await test_client.post(f"/v1/catalog/projects/{owned['project_id']}/contributions", json=data, headers={"Idempotency-Key": key})
        assert response.status_code == 201, response.text
        return response.json()

    await link(records[0], "first-link")
    await link(records[2], "last-link")
    watermark = datetime.now(UTC)
    monkeypatch.setattr(provenance_routes, "utcnow", lambda: watermark)
    params = {"product_id": owned["product_id"], "project_id": owned["project_id"], "limit": 1}
    first = await test_client.get("/v1/catalog/changes", params=params)
    assert first.status_code == 200 and first.json()["next_cursor"], first.text
    cursor_params = {**params, "cursor": first.json()["next_cursor"]}
    before = await test_client.get("/v1/catalog/changes", params=cursor_params)
    assert before.status_code == 200, before.text
    assert before.json()["items"][0]["change_id"] == records[2]["change_id"]
    await link(records[1], "later-link")
    replay = await test_client.get("/v1/catalog/changes", params=cursor_params)
    if kind == "portfolio":
        assert replay.status_code == 409 and replay.json()["detail"]["code"] == "snapshot_invalidated"
    else:
        assert replay.status_code == 200, replay.text
        assert replay.json()["items"] == before.json()["items"]
        assert replay.json()["high_watermark"] == before.json()["high_watermark"]
        assert replay.json()["complete"] == before.json()["complete"]
    fresh = await test_client.get("/v1/catalog/changes", params={**params, "limit": 500})
    assert fresh.status_code == 200, fresh.text
    assert records[1]["change_id"] not in {item["change_id"] for item in fresh.json()["items"]}
