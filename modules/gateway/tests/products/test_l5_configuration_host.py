"""Exercise the mounted L5 router and Product-owned conditional handoff."""

import pytest
from sqlalchemy import func, select

pytest.importorskip("l5_services")

from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration, ConfigurationReceipt, ConfigurationVersion

from src.auth.dependencies import get_current_user
from src.products.models import ProductChange, Project
from src.shared.models.organization import Organization, User
from tests.products.test_i05 import REQUEST


@pytest.fixture
async def l5_owner(app, db_session, valid_token_context):
    db_session.add(Organization(id=valid_token_context.org_id, name="Fixture workspace"))
    db_session.add(
        User(
            id=valid_token_context.user_id,
            org_id=valid_token_context.org_id,
            team_id=valid_token_context.team_id,
            email="l5-owner@example.test",
            user_kind="human",
        )
    )
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: valid_token_context
    return valid_token_context


@pytest.mark.asyncio
async def test_mounted_configuration_and_profile_handoff(test_client, test_engine, db_session, l5_owner):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "create_l5_host_00001"})
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    product_path = f"/v1/products/{product_id}/projects/{project_id}"
    patched = await test_client.patch(
        f"{product_path}/configuration",
        json={
            "configuration": {
                "selected_capabilities": [
                    {"capability": "threat_model", "ownership_mode": "managed"},
                    {"capability": "Delivery", "ownership_mode": "integrated"},
                ]
            }
        },
        headers={"Idempotency-Key": "select_l5_capability_00001", "If-Profile-Revision": "1"},
    )
    assert patched.status_code == 200, patched.text
    path = f"{product_path}/services/security/configuration"
    result = await test_client.put(
        path,
        json={"capabilities": ["threat_model"]},
        headers={
            "Idempotency-Key": "create_l5_configuration_00001",
            "If-None-Match": "*",
        },
    )
    assert result.status_code == 201, result.text
    assert result.json()["state"] == "disabled"
    assert result.json()["handoff_state"] == "linked"
    assert result.json()["settings"]["purpose"] == REQUEST["purpose"]
    assert (await test_client.get(path)).json() == result.json()
    checked = await test_client.post(f"{path}/check")
    assert checked.status_code == 200
    assert checked.json()["ready"] is False and checked.json()["provider_contacted"] is False
    db_session.expire_all()
    configuration = await db_session.scalar(select(Configuration))
    version = await db_session.scalar(select(ConfigurationVersion))
    project = await db_session.get(Project, (l5_owner.org_id, project_id))
    changes = (await db_session.scalars(select(ProductChange).where(ProductChange.product_id == product_id))).all()
    assert version.settings == result.json()["settings"]
    assert configuration.current_revision == 1
    assert project.configuration["selected_capabilities"][0]["configuration_ref"]["record_id"] == configuration.configuration_id
    assert project.configuration["selected_capabilities"][1] == {"capability": "Delivery", "ownership_mode": "integrated"}
    assert len(changes) == 3


@pytest.mark.asyncio
async def test_profile_conflict_retains_saved_configuration_and_retries_only_handoff(
    test_client,
    test_engine,
    db_session,
    l5_owner,
    monkeypatch,
):
    from fastapi import HTTPException

    from src import l5_integration

    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "create_l5_retry_00001"})
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    profile_path = f"/v1/products/{product_id}/projects/{project_id}"
    updated = await test_client.patch(
        f"{profile_path}/configuration",
        json={"configuration": {"selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}]}},
        headers={"Idempotency-Key": "select_retry_capability_00001", "If-Profile-Revision": "1"},
    )
    assert updated.status_code == 200
    path = f"{profile_path}/services/security/configuration"
    actual_link = l5_integration.link_l5_configuration
    attempts = []

    async def conflicting_link(*args):
        attempts.append("conditional-patch")
        raise HTTPException(412, detail={"code": "stale_revision"})

    monkeypatch.setattr(l5_integration, "link_l5_configuration", conflicting_link)
    saved = await test_client.put(
        path,
        json={"capabilities": ["threat_model"]},
        headers={
            "Idempotency-Key": "create_l5_retry_config_00001",
            "If-None-Match": "*",
        },
    )
    assert saved.status_code == 201, saved.text
    assert saved.json()["handoff_state"] == "conflict"
    assert (await test_client.get(path)).json()["configuration_id"] == saved.json()["configuration_id"]
    assert (
        await test_client.post(
            f"{path}/handoff",
            headers={
                "Idempotency-Key": "retry_link_00000001",
                "If-Match": '"stale"',
            },
        )
    ).status_code == 412
    monkeypatch.setattr(l5_integration, "link_l5_configuration", actual_link)
    retried = await test_client.post(
        f"{path}/handoff",
        headers={
            "Idempotency-Key": "retry_link_00000001",
            "If-Match": saved.headers["etag"],
        },
    )
    assert retried.status_code == 200, retried.text
    assert retried.json()["handoff_state"] == "linked"
    assert retried.json()["revision"] == saved.json()["revision"] == 1
    db_session.expire_all()
    stored = await db_session.scalar(select(Configuration))
    assert stored.current_revision == 1 and stored.handoff_state == "linked"
    assert attempts == ["conditional-patch"]


@pytest.mark.asyncio
async def test_mounted_profile_refresh_preserves_initial_version(test_client, test_engine, db_session, l5_owner):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "create_l5_refresh_00001"})
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    profile_path = f"/v1/products/{product_id}/projects/{project_id}"
    selected = await test_client.patch(
        f"{profile_path}/configuration",
        json={
            "configuration": {
                "selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}],
            }
        },
        headers={"Idempotency-Key": "select_refresh_capability_00001", "If-Profile-Revision": "1"},
    )
    assert selected.status_code == 200, selected.text
    path = f"{profile_path}/services/security/configuration"
    first = await test_client.put(
        path,
        json={"capabilities": ["threat_model"], "exclusions": ["legacy/"]},
        headers={
            "Idempotency-Key": "create_refresh_config_00001",
            "If-None-Match": "*",
        },
    )
    assert first.status_code == 201, first.text
    before = (await test_client.get(profile_path)).json()
    changed = await test_client.patch(
        f"{profile_path}/configuration",
        json={
            "configuration": {
                **before["configuration"],
                "governance": {"data_classification": "restricted"},
            }
        },
        headers={"Idempotency-Key": "change_profile_class_00001", "If-Profile-Revision": str(before["revision"])},
    )
    assert changed.status_code == 200, changed.text
    new_ref = {**first.json()["settings"]["profile_ref"], "record_revision": str(changed.json()["revision"])}
    refreshed = await test_client.post(
        f"{path}/refresh",
        json={"profile_ref": new_ref},
        headers={
            "Idempotency-Key": "refresh_l5_config_00001",
            "If-Match": first.headers["etag"],
        },
    )
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["revision"] == 2
    assert refreshed.json()["settings"]["classification"] == "restricted"
    assert refreshed.json()["settings"]["exclusions"] == ["legacy/"]
    assert refreshed.json()["handoff_state"] == "linked"
    assert (await test_client.get(path)).json() == refreshed.json()
    old_read = await test_client.get(f"{path}/versions/1")
    assert old_read.status_code == 200
    assert old_read.json()["settings"].get("classification") is None
    assert old_read.headers["etag"] == first.headers["etag"]
    db_session.expire_all()
    old = await db_session.get(ConfigurationVersion, (l5_owner.org_id, first.json()["configuration_id"], 1))
    current = await db_session.get(ConfigurationVersion, (l5_owner.org_id, first.json()["configuration_id"], 2))
    assert old.settings.get("classification") is None
    assert old.settings["exclusions"] == current.settings["exclusions"]
    assert old.hash == first.json()["hash"]


@pytest.mark.asyncio
async def test_two_conditional_edits_have_one_winner_and_no_partial_version(test_client, test_engine, db_session, l5_owner):
    from sqlalchemy import func

    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "create_l5_race_0000001"})
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    profile_path = f"/v1/products/{product_id}/projects/{project_id}"
    patched = await test_client.patch(
        f"{profile_path}/configuration",
        json={
            "configuration": {
                "selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}],
            }
        },
        headers={"Idempotency-Key": "select_l5_race_0000001", "If-Profile-Revision": "1"},
    )
    assert patched.status_code == 200, patched.text
    path = f"{profile_path}/services/security/configuration"
    first = await test_client.put(
        path,
        json={"capabilities": ["threat_model"]},
        headers={
            "Idempotency-Key": "create_l5_race_config_00001",
            "If-None-Match": "*",
        },
    )
    assert first.status_code == 201, first.text
    observed_etag = first.headers["etag"]
    winner = await test_client.put(
        path,
        json={"exclusions": ["winner/"]},
        headers={
            "Idempotency-Key": "edit_l5_race_winner_00001",
            "If-Match": observed_etag,
        },
    )
    assert winner.status_code == 200, winner.text
    stale = await test_client.put(
        path,
        json={"exclusions": ["loser/"]},
        headers={
            "Idempotency-Key": "edit_l5_race_loser_000001",
            "If-Match": observed_etag,
        },
    )
    assert stale.status_code == 412, stale.text
    assert (await test_client.get(path)).json()["settings"]["exclusions"] == ["winner/"]
    assert (await test_client.get(f"{path}/versions/1")).json()["settings"]["exclusions"] == []
    async with db_session.begin():
        assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 2


@pytest.mark.asyncio
async def test_create_replay_returns_original_and_rejects_changed_payload(test_client, test_engine, db_session, l5_owner):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    product = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "create_replay_product_00001"})
    assert product.status_code == 201, product.text
    selected = await test_client.patch(
        f"/v1/products/{product.json()['product_id']}/projects/{product.json()['project_id']}/configuration",
        json={"configuration": {"selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}]}},
        headers={"Idempotency-Key": "select_replay_capability_0001", "If-Profile-Revision": "1"},
    )
    assert selected.status_code == 200, selected.text
    path = f"/v1/products/{product.json()['product_id']}/projects/{product.json()['project_id']}/services/security/configuration"
    headers = {"Idempotency-Key": "replayed_config_create_00001", "If-None-Match": "*"}
    settings = {"capabilities": ["threat_model"]}
    first = await test_client.put(path, json=settings, headers=headers)
    assert first.status_code == 201, first.text
    replay = await test_client.put(path, json=settings, headers=headers)
    assert replay.status_code == 201, replay.text
    assert replay.json() == first.json()
    assert (await test_client.put(path, json={"exclusions": ["different/"]}, headers=headers)).status_code == 409
    assert (await test_client.put(path, json=settings, headers={**headers, "Idempotency-Key": "second_create_key_00001"})).status_code == 412
    db_session.expire_all()
    assert await db_session.scalar(select(func.count()).select_from(Configuration)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 1
    assert (await test_client.get(path)).json() == first.json()


@pytest.mark.asyncio
async def test_foreign_scope_cannot_read_edit_refresh_or_replay(test_client, test_engine, db_session, app, l5_owner):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "foreign_config_product_0001"})
    assert created.status_code == 201
    selected = await test_client.patch(
        f"/v1/products/{created.json()['product_id']}/projects/{created.json()['project_id']}/configuration",
        json={"configuration": {"selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}]}},
        headers={"Idempotency-Key": "select_foreign_capability_0001", "If-Profile-Revision": "1"},
    )
    assert selected.status_code == 200, selected.text
    path = f"/v1/products/{created.json()['product_id']}/projects/{created.json()['project_id']}/services/security/configuration"
    headers = {"Idempotency-Key": "foreign_replay_key_00001", "If-None-Match": "*"}
    original = await test_client.put(path, json={"capabilities": ["threat_model"]}, headers=headers)
    assert original.status_code == 201, original.text
    outsider = l5_owner.model_copy(update={"org_id": "foreign-config-tenant", "user_id": "foreign-config-user"})
    db_session.add_all(
        [
            Organization(id=outsider.org_id, name="Other fixture workspace"),
            User(id=outsider.user_id, org_id=outsider.org_id, team_id=outsider.team_id, email="other-config-owner@example.test", user_kind="human"),
        ]
    )
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: outsider
    for method, url, kwargs in (
        (test_client.get, path, {}),
        (test_client.get, f"{path}/versions/1", {}),
        (test_client.post, f"{path}/check", {}),
        (test_client.put, path, {"json": {"capabilities": ["threat_model"]}, "headers": headers}),
        (test_client.put, path, {"json": {}, "headers": {"Idempotency-Key": "foreign_edit_key_00001", "If-Match": original.headers["etag"]}}),
        (
            test_client.post,
            f"{path}/refresh",
            {
                "json": {"profile_ref": original.json()["settings"]["profile_ref"]},
                "headers": {"Idempotency-Key": "foreign_refresh_key_00001", "If-Match": original.headers["etag"]},
            },
        ),
    ):
        response = await method(url, **kwargs)
        assert response.status_code == 404, response.text
        assert original.json()["configuration_id"] not in response.text
    db_session.expire_all()
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 1


@pytest.mark.asyncio
async def test_revoked_saved_source_hides_configuration(test_client, test_engine, db_session, l5_owner, monkeypatch):
    from src import l5_integration

    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "source_config_product_0001"})
    assert created.status_code == 201
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    reference = {
        "tenant_id": l5_owner.org_id,
        "project_id": project_id,
        "source_connection_id": "fixture-connection",
        "record_type": "document",
        "record_id": "fixture-document",
        "record_revision": "rev-1",
    }
    allowed = {("fixture-connection", "fixture-document")}

    async def permitted(*args):
        return allowed

    async def connections(*args):
        return [({"connection_ref": {"kind": "credential", "id": "fixture-connection"}}, None)]

    monkeypatch.setattr(l5_integration, "permitted_source_refs", permitted)
    monkeypatch.setattr(l5_integration, "authorized_connections", connections)
    patch = await test_client.patch(
        f"/v1/products/{product_id}/projects/{project_id}/configuration",
        json={
            "configuration": {
                "basic": {"documents": [reference]},
                "selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}],
            }
        },
        headers={"Idempotency-Key": "profile_with_source_00001", "If-Profile-Revision": "1"},
    )
    assert patch.status_code == 200, patch.text
    path = f"/v1/products/{product_id}/projects/{project_id}/services/security/configuration"
    headers = {"Idempotency-Key": "saved_source_create_00001", "If-None-Match": "*"}
    first = await test_client.put(path, json={"capabilities": ["threat_model"]}, headers=headers)
    assert first.status_code == 201, first.text
    assert first.json()["settings"]["source_refs"] == [reference]
    assert (await test_client.get(path)).status_code == 200
    allowed.clear()
    for response in (
        await test_client.get(path),
        await test_client.get(f"{path}/versions/1"),
        await test_client.post(f"{path}/check"),
        await test_client.put(path, json={"capabilities": ["threat_model"]}, headers=headers),
    ):
        assert response.status_code == 404, response.text
        assert "fixture-document" not in response.text
    db_session.expire_all()
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1


@pytest.mark.asyncio
async def test_product_outage_preserves_saved_version_and_recovers(
    test_client,
    test_engine,
    db_session,
    app,
    l5_owner,
    monkeypatch,
):
    import httpx
    from fastapi import HTTPException

    from src import l5_integration

    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    created = await test_client.post("/v1/products", json=REQUEST, headers={"Idempotency-Key": "outage_product_create_0001"})
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    profile_path = f"/v1/products/{product_id}/projects/{project_id}"
    selected = await test_client.patch(
        f"{profile_path}/configuration",
        json={
            "configuration": {
                "selected_capabilities": [{"capability": "threat_model", "ownership_mode": "managed"}],
            }
        },
        headers={"Idempotency-Key": "outage_select_capability_0001", "If-Profile-Revision": "1"},
    )
    assert selected.status_code == 200, selected.text
    path = f"{profile_path}/services/security/configuration"
    create_headers = {"Idempotency-Key": "outage_configuration_00001", "If-None-Match": "*"}
    calls = []

    async def failed_link(*args, **kwargs):
        calls.append("product-conditional-patch")
        raise HTTPException(503, detail={"code": "source_unavailable"})

    with monkeypatch.context() as outage:
        outage.setattr(l5_integration, "link_l5_configuration", failed_link)
        first = await test_client.put(path, json={"capabilities": ["threat_model"]}, headers=create_headers)
    assert first.status_code == 201, first.text
    assert first.json()["handoff_state"] == "unavailable"
    assert calls == ["product-conditional-patch"]
    assert (await test_client.post(f"{path}/check")).json() == {
        "ready": False,
        "gaps": first.json()["gaps"],
        "provider_contacted": False,
    }
    db_session.expire_all()
    stored = await db_session.scalar(select(Configuration))
    initial_version = await db_session.get(ConfigurationVersion, (l5_owner.org_id, first.json()["configuration_id"], 1))
    assert stored.handoff_state == "unavailable" and stored.current_revision == 1
    assert initial_version.settings == first.json()["settings"]

    async def missing_profile(*args, **kwargs):
        raise HTTPException(503, detail={"code": "private-peer-error"})

    operations = (
        (test_client.get, path, {}),
        (test_client.get, f"{path}/versions/1", {}),
        (test_client.post, f"{path}/check", {}),
        (test_client.put, path, {"json": {"capabilities": ["threat_model"]}, "headers": create_headers}),
        (
            test_client.put,
            path,
            {
                "json": {"exclusions": ["uncommitted/"]},
                "headers": {
                    "Idempotency-Key": "outage_config_edit_0001",
                    "If-Match": first.headers["etag"],
                },
            },
        ),
        (
            test_client.post,
            f"{path}/refresh",
            {
                "json": {"profile_ref": first.json()["settings"]["profile_ref"]},
                "headers": {"Idempotency-Key": "outage_config_refresh_0001", "If-Match": first.headers["etag"]},
            },
        ),
    )
    with monkeypatch.context() as outage:
        outage.setattr(l5_integration.product_routes, "get_profile", missing_profile)
        for method, url, kwargs in operations:
            response = await method(url, **kwargs)
            assert response.status_code == 503, response.text
            assert response.json()["detail"] == {"code": "dependency_unavailable", "retryable": True}
            assert "private-peer-error" not in response.text

    async def disconnected(*args, **kwargs):
        raise httpx.ConnectError("private-transport-error")

    with monkeypatch.context() as outage:
        outage.setattr(l5_integration.product_routes, "get_profile", disconnected)
        response = await test_client.get(path)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "dependency_unavailable"
        assert "private-transport-error" not in response.text

    with monkeypatch.context() as outage:
        outage.setattr(l5_integration.product_routes, "get_revision", missing_profile)
        response = await test_client.put(
            path,
            json={"exclusions": ["uncommitted/"]},
            headers={
                "Idempotency-Key": "outage_config_edit_0002",
                "If-Match": first.headers["etag"],
            },
        )
        assert response.status_code == 503, response.text

    with monkeypatch.context() as outage:
        outage.setattr(l5_integration, "permitted_source_refs", disconnected)
        response = await test_client.get(path)
        assert response.status_code == 503, response.text
        assert response.json()["detail"]["code"] == "dependency_unavailable"

    db_session.expire_all()
    unchanged = await db_session.get(Configuration, (l5_owner.org_id, first.json()["configuration_id"]))
    assert unchanged.current_revision == 1 and unchanged.handoff_state == "unavailable"
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 1
    assert calls == ["product-conditional-patch"]

    outsider = l5_owner.model_copy(update={"org_id": "outage-other-tenant", "user_id": "outage-other-owner"})
    db_session.add_all(
        [
            Organization(id=outsider.org_id, name="Other outage workspace"),
            User(id=outsider.user_id, org_id=outsider.org_id, team_id=outsider.team_id, email="outage-other@example.test", user_kind="human"),
        ]
    )
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: outsider
    denied = await test_client.get(path)
    assert denied.status_code == 404 and first.json()["configuration_id"] not in denied.text
    app.dependency_overrides[get_current_user] = lambda: l5_owner

    retry = await test_client.post(
        f"{path}/handoff",
        headers={
            "Idempotency-Key": "recover_handoff_0000001",
            "If-Match": first.headers["etag"],
        },
    )
    assert retry.status_code == 200, retry.text
    assert retry.json()["handoff_state"] == "linked"
    assert retry.json()["revision"] == 1 and retry.json()["settings"] == first.json()["settings"]
    assert (await test_client.get(path)).json() == retry.json()
    db_session.expire_all()
    assert (await db_session.get(Configuration, (l5_owner.org_id, first.json()["configuration_id"]))).current_revision == 1
    assert await db_session.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1
