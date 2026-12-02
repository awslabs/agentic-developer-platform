"""Registry repairs exercised against mounted Gateway routes and source storage."""

import asyncio
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlsplit

import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

sys.path.insert(0, str(Path(__file__).parent))
from test_registry_runtime import SharedS3, S3Admission, runtime
from tests.products.test_catalog_initiatives import product, ref

pytest_plugins = ("tests.conftest", "tests.catalog.test_provenance")


@pytest.fixture(autouse=True)
def gateway_identity(app, valid_token_context):
    from src.auth.routes import get_current_user_context

    app.dependency_overrides[get_current_user_context] = lambda: valid_token_context


class MountedRegistry:
    def __init__(self, gateway, directory):
        self.gateway = gateway
        self.directory = directory
        self.loop = asyncio.get_running_loop()
        self.calls = []
        self.restart()

    def open(self, request, timeout=30):
        parsed = urlsplit(request.full_url)
        path = parsed.path + ("?" + parsed.query if parsed.query else "")
        self.calls.append(path)
        response = asyncio.run_coroutine_threadsafe(
            self.gateway.get(path, headers=dict(request.header_items())), self.loop
        ).result(timeout)
        if response.status_code != 200:
            raise HTTPError(request.full_url, response.status_code, response.text, response.headers, None)
        return io.BytesIO(response.content)

    def restart(self):
        self.sink = S3Admission(SharedS3(self.directory), "example-bucket", "example-key")
        self.app = FastAPI()
        self.app.include_router(runtime.registry_router(
            runtime.GatewayAuthority("https://gateway.example", opener=self.open), self.sink,
            profile_url="https://gateway.example", catalog_url="https://gateway.example/v1/catalog"))

    async def request(self, method, path, **kwargs):
        async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://registry.test") as client:
            return await client.request(method, path, headers={"Authorization": "Bearer fixture-session"}, **kwargs)

    def facts(self):
        return {path.name: json.loads(path.read_text()) for path in self.directory.glob("**/facts/**/*.json")}


@pytest.fixture
async def profile_history(test_client, initiative_actor, monkeypatch, tmp_path):
    clock = [datetime(2026, 11, 20, tzinfo=UTC)]
    monkeypatch.setattr("src.products.routes.utcnow", lambda: clock[0])
    owned = await product(test_client, "Registry pagination")
    root = f"/v1/products/{owned['product_id']}/projects/{owned['project_id']}"
    for revision in range(2, 52):
        response = await test_client.patch(root, json={"name": f"Profile revision {revision}"}, headers={
            "Idempotency-Key": f"registry-revision-{revision}", "If-Profile-Revision": str(revision - 1)})
        assert response.status_code == 200, response.text
    registry = MountedRegistry(test_client, tmp_path)
    base = f"/engineering-insights/v1/projects/{owned['project_id']}/registry/products/{owned['product_id']}"
    return registry, initiative_actor, owned, root, base, clock


async def ingest(registry, base):
    response = await registry.request("POST", base + "/ingest", json={})
    assert response.status_code == 200, response.text
    return response.json()


async def test_profile_client_api_root_matches_mounted_paths(test_client, initiative_actor, tmp_path):
    owned = await product(test_client, "Profile client root")
    registry = MountedRegistry(test_client, tmp_path)
    client = runtime.ProfileAPI("https://gateway.example", lambda: {}, opener=registry.open)
    page = await asyncio.to_thread(client.list_changes, owned["product_id"], owned["project_id"])
    snapshot = await asyncio.to_thread(client.get_revision, owned["product_id"], owned["project_id"], 1)
    assert page["items"][0]["revision"] == snapshot["revision"] == 1
    root = f"/v1/products/{owned['product_id']}/projects/{owned['project_id']}"
    assert registry.calls == [root + "/changes", root + "/revisions/1"]
    wrong_root = runtime.ProfileAPI("https://gateway.example/v1/products", lambda: {}, opener=registry.open)
    with pytest.raises(HTTPError) as error:
        await asyncio.to_thread(wrong_root.list_changes, owned["product_id"], owned["project_id"])
    assert error.value.code == 404


async def test_profile_terminal_page_restart_and_later_revision(profile_history, test_client):
    registry, actor, owned, root, base, _ = profile_history
    first = await ingest(registry, base)
    assert first["next_cursor"] is not None
    initial_facts = registry.facts()
    original_advance = registry.sink.advance

    def crash(*args):
        raise RuntimeError("crash after terminal manifest")

    registry.sink.advance = crash
    with pytest.raises(RuntimeError, match="terminal manifest"):
        await ingest(registry, base)
    registry.sink.advance = original_advance
    committed = registry.facts()
    registry.restart()
    final = await ingest(registry, base)
    assert final["next_cursor"] is None
    assert registry.sink.checkpoint(actor.org_id, owned["project_id"], "adp.profile", owned["product_id"])[0] == {"cursor": None}
    assert registry.facts() == committed
    assert all(committed[key] == value for key, value in initial_facts.items())

    response = await test_client.patch(root, json={"name": "New revision after completed scan"}, headers={
        "Idempotency-Key": "registry-later-revision", "If-Profile-Revision": "51"})
    assert response.status_code == 200, response.text
    fresh = await ingest(registry, base)
    assert fresh["facts"] == first["facts"]
    assert (await ingest(registry, base))["next_cursor"] is None
    source_page = (await test_client.get(root + "/changes", params={"limit": 100})).json()
    assert {fact["source_event_id"] for fact in registry.facts().values()} == {item["event_id"] for item in source_page["items"]}
    assert len(registry.facts()) == len(committed) + 2
    assert root + "/changes" in registry.calls
    assert root + "/revisions/1" in registry.calls
    assert not any("/v1/products/v1/products/" in path for path in registry.calls)


@pytest.mark.parametrize("failure", ["expired", "invalid"])
async def test_profile_page_token_failure_restarts_without_skipping(profile_history, test_client, failure):
    registry, actor, owned, root, base, clock = profile_history
    first = await ingest(registry, base)
    before = registry.facts()
    scope = (actor.org_id, owned["project_id"], "adp.profile", owned["product_id"])
    token = first["next_cursor"]
    if failure == "expired":
        clock[0] += timedelta(minutes=16)
        expected_status, expected_code = 410, "revision_expired"
    else:
        _, etag = registry.sink.checkpoint(*scope)
        token = "invalid-page-token"
        assert registry.sink.advance(*scope, token, etag)
        expected_status, expected_code = 400, "invalid_cursor"
    upstream = await test_client.get(root + "/changes", params={"cursor": token})
    assert upstream.status_code == expected_status
    assert upstream.json()["detail"]["code"] == expected_code
    registry.restart()
    response = await registry.request("POST", base + "/ingest", json={})
    assert response.status_code == 409 and response.json()["detail"] == "source_quarantined"
    assert registry.facts() == before
    assert registry.sink.checkpoint(*scope)[0] == {"cursor": None}
    reasons = registry.sink.list_quarantine(actor.org_id, owned["project_id"])
    assert len(reasons) == 1 and reasons[0]["reason"] == "page_cursor_" + failure
    assert token not in json.dumps(reasons)
    registry.restart()
    assert (await ingest(registry, base))["facts"] == first["facts"]
    assert (await ingest(registry, base))["next_cursor"] is None
    assert len(registry.facts()) == len(before) + 2


@pytest.mark.parametrize("revocation", ["binding", "connection", "repository", "owner", "project"])
async def test_catalog_native_work_uses_owning_repository(
        test_client, db_session, native_history, provider, tmp_path, revocation):
    actor, owned, created, data, connection, binding = native_history
    binding.desired = {"connection_ref": {"id": connection.id}, "native_id": binding.native_id}
    await db_session.commit()
    registry = MountedRegistry(test_client, tmp_path)
    base = f"/engineering-insights/v1/projects/{owned['project_id']}/registry/products/{owned['product_id']}"
    body = {"reference": ref(actor, owned["project_id"], "adp.catalog", "contribution", created["id"]),
            "change_id": created["change_id"]}
    response = await registry.request("POST", base + "/catalog", json=body)
    assert response.status_code == 200, response.text
    path = base + "/facts/adp.catalog/catalog-1/" + response.json()["fact"]
    read = await registry.request("GET", path)
    assert read.status_code == 200, read.text
    work_ref = data["work_links"][0]["work_ref"]
    assert work_ref["record_id"] != "123"
    assert read.json()["source_snapshot"]["data"]["work_links"][0]["work_ref"] == work_ref
    before = registry.facts()
    if revocation == "binding":
        binding.status = "unlinked"
        binding.unlinked_at = datetime.now(UTC)
    elif revocation == "connection":
        connection.ownership_disputed = True
    elif revocation == "repository":
        provider["payload"]["data"]["node"]["repository"]["databaseId"] = 321
    elif revocation == "owner":
        provider["payload"]["data"]["node"]["repository"]["owner"]["databaseId"] = 654
    else:
        body["reference"]["project_id"] = "foreign-project"
    await db_session.commit()
    if revocation != "project":
        denied = await registry.request("GET", path)
        assert denied.status_code == 403, denied.text
        assert "I_example" not in denied.text and "source_snapshot" not in denied.text
    denied = await registry.request("POST", base + "/catalog", json=body)
    assert denied.status_code in (403, 409), denied.text
    assert "I_example" not in denied.text
    assert registry.facts() == before


async def test_native_owner_revoked_after_staging_prevents_write(
        test_client, db_session, native_history, provider, tmp_path):
    actor, owned, created, _, connection, binding = native_history
    binding.desired = {"connection_ref": {"id": connection.id}, "native_id": binding.native_id}
    await db_session.commit()
    registry = MountedRegistry(test_client, tmp_path)
    original = registry.sink.existing_fact

    def revoke_owner(fact):
        existing = original(fact)
        provider["payload"]["data"]["node"]["repository"]["owner"]["databaseId"] = 654
        return existing

    registry.sink.existing_fact = revoke_owner
    base = f"/engineering-insights/v1/projects/{owned['project_id']}/registry/products/{owned['product_id']}"
    response = await registry.request("POST", base + "/catalog", json={
        "reference": ref(actor, owned["project_id"], "adp.catalog", "contribution", created["id"]),
        "change_id": created["change_id"]})
    assert response.status_code == 409 and response.json()["detail"] == "source_quarantined"
    assert registry.facts() == {}
