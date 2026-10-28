"""Mounted Security configuration scenarios with isolated Product and L5 state."""

import json
from datetime import UTC, datetime
from pathlib import Path

import httpx
import pytest
from jsonschema import Draft202012Validator
from sqlalchemy import func, select

from l5_services.models.base import Base as L5Base
from l5_services.models.configuration import Configuration, ConfigurationReceipt, ConfigurationVersion
from src.auth.dependencies import get_current_user
from src.products.models import ProductChange, Project
from src.shared.models.organization import Organization, User
from tests.products.membership import add_team_member
from tests.products.test_i05 import REQUEST

@pytest.fixture
async def configuration_scenario(app, test_client, test_engine, db_session, db_session_factory, valid_token_context, monkeypatch):
    from src import l5_integration
    from src.products import source_routes
    from src.shared.models import base as models_base

    monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "true")
    fixed_time = datetime.now(UTC).replace(microsecond=0)

    class FrozenDateTime(datetime):
        @classmethod
        def now(cls, tz=None):
            return fixed_time if tz is None else fixed_time.astimezone(tz)

    monkeypatch.setattr(models_base, "datetime", FrozenDateTime)
    monkeypatch.setattr("src.products.routes.utcnow", lambda: fixed_time)
    monkeypatch.setattr("src.product_onboarding.handoffs.utcnow", lambda: fixed_time)
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)

    other_actor = valid_token_context.model_copy(update={
        "org_id": "scenario-other-tenant", "user_id": "scenario-other-user", "team_id": "scenario-other-team",
    })
    db_session.add_all([
        Organization(id=valid_token_context.org_id, name="Scenario first workspace"),
        User(id=valid_token_context.user_id, org_id=valid_token_context.org_id, team_id=valid_token_context.team_id,
             email="scenario-first@example.test", user_kind="human"),
        Organization(id=other_actor.org_id, name="Scenario second workspace"),
        User(id=other_actor.user_id, org_id=other_actor.org_id, team_id=other_actor.team_id,
             email="scenario-second@example.test", user_kind="human"),
    ])
    await add_team_member(db_session, valid_token_context)
    await add_team_member(db_session, other_actor)
    await db_session.commit()
    current_actor = {"value": valid_token_context}
    app.dependency_overrides[get_current_user] = lambda: current_actor["value"]
    permissions = {}
    connection_reads = []
    typed_connections = {"enabled": False}
    source_reads = []
    provider_attempts = []
    product_attempts = []
    faults = {"profile": None, "sources": None, "handoff": None}

    async def forbidden_outbound_request(transport, request):
        provider_attempts.append(request.url.scheme)
        raise AssertionError("configuration must not call an external HTTP provider")

    monkeypatch.setattr(httpx.AsyncHTTPTransport, "handle_async_request", forbidden_outbound_request)

    async def authorized_connections(db, actor):
        connection_reads.append(actor.org_id)
        return [({"connection_ref": {"kind": "credential", "id": f"{actor.org_id}-connection-{suffix}"},
                  **({"record_ref": {"tenant_id": actor.org_id, "project_id": typed_connections["project_id"],
                                     "source_connection_id": f"{actor.org_id}-connection-{suffix}",
                                     "record_type": "connection", "record_id": f"{actor.org_id}-connection-{suffix}",
                                     "record_revision": "revision-1"}} if typed_connections["enabled"] else {})}, None)
                for suffix in ("one", "two")]

    async def permitted_source_refs(db, actor, project_id):
        source_reads.append((actor.org_id, project_id))
        if faults["sources"] is not None:
            raise faults["sources"]
        return permissions.get((actor.org_id, project_id), set()).copy()

    product_get_profile = l5_integration.product_routes.get_profile
    product_link = l5_integration.link_l5_configuration

    async def get_profile(*args, **kwargs):
        if faults["profile"] is not None:
            raise faults["profile"]
        return await product_get_profile(*args, **kwargs)

    async def link_profile(*args, **kwargs):
        product_attempts.append("conditional-link")
        if faults["handoff"] is not None:
            raise faults["handoff"]
        return await product_link(*args, **kwargs)

    monkeypatch.setattr(l5_integration.product_routes, "get_profile", get_profile)
    monkeypatch.setattr(l5_integration, "link_l5_configuration", link_profile)
    monkeypatch.setattr(l5_integration, "authorized_connections", authorized_connections)
    monkeypatch.setattr(l5_integration, "permitted_source_refs", permitted_source_refs)
    monkeypatch.setattr(source_routes, "permitted_source_refs", permitted_source_refs)

    def switch(actor):
        current_actor["value"] = actor

    async def prepare(actor, label, classification, capabilities):
        switch(actor)
        product = await test_client.post("/v1/products", json={**REQUEST, "name": f"Security {label}"},
                                         headers={"Idempotency-Key": f"scenario_product_{label}_create_0001"})
        assert product.status_code == 201, product.text
        product_id, project_id = product.json()["product_id"], product.json()["project_id"]
        profile_path = f"/v1/products/{product_id}/projects/{project_id}"
        references = [
            {"tenant_id": actor.org_id, "project_id": project_id,
             "source_connection_id": f"{actor.org_id}-connection-{suffix}",
             "record_type": record_type, "record_id": f"{label}-{record_type}", "record_revision": revision}
            for suffix, record_type, revision in (("one", "repository_commit", "commit-1"),
                                                  ("two", "document", "document-1"))
        ]
        permissions[(actor.org_id, project_id)] = {
            (reference["source_connection_id"], reference["record_id"]) for reference in references
        }
        selected = [{"capability": capability, "ownership_mode": "managed"} for capability in capabilities]
        selected.append({"capability": "Delivery", "ownership_mode": "integrated"})
        profile = await test_client.patch(f"{profile_path}/configuration", json={"configuration": {
            "basic": {"repositories": [references[0]], "documents": [references[1]]},
            "governance": {"data_classification": classification},
            "selected_capabilities": selected,
        }}, headers={"Idempotency-Key": f"scenario_product_{label}_profile_0001", "If-Profile-Revision": "1"})
        assert profile.status_code == 200, profile.text
        return {"actor": actor, "product_id": product_id, "project_id": project_id,
                "path": f"{profile_path}/services/security/configuration", "profile_path": profile_path,
                "profile_revision": profile.json()["revision"], "references": references,
                "classification": classification, "capabilities": capabilities}

    async def revise_profile(product, classification):
        switch(product["actor"])
        current = await test_client.get(product["profile_path"])
        assert current.status_code == 200, current.text
        configuration = current.json()["configuration"]
        revision = current.json()["revision"]
        updated = await test_client.patch(f'{product["profile_path"]}/configuration', json={"configuration": {
            **configuration,
            "governance": {**(configuration.get("governance") or {}), "data_classification": classification},
        }}, headers={"Idempotency-Key": f'scenario_profile_refresh_{product["product_id"]}',
                    "If-Profile-Revision": str(revision)})
        assert updated.status_code == 200, updated.text
        assert updated.json()["revision"] == revision + 1
        return updated.json()

    try:
        yield {"client": test_client, "sessions": db_session_factory, "fixed_time": fixed_time,
               "actors": (valid_token_context, other_actor), "switch": switch, "prepare": prepare, "revise_profile": revise_profile,
               "source_reads": source_reads, "connection_reads": connection_reads,
               "provider_attempts": provider_attempts, "product_attempts": product_attempts,
               "permissions": permissions, "faults": faults, "typed_connections": typed_connections}
    finally:
        app.dependency_overrides.pop(get_current_user, None)
        permissions.clear()
        faults.clear()


@pytest.mark.asyncio
async def test_profile_population(configuration_scenario):
    scenario = configuration_scenario
    client = scenario["client"]
    first_actor, second_actor = scenario["actors"]
    first_product = await scenario["prepare"](first_actor, "first", "confidential", ["threat_model", "code_review"])
    second_product = await scenario["prepare"](second_actor, "second", "internal", ["threat_model"])
    responses = []
    for product in (first_product, second_product):
        scenario["switch"](product["actor"])
        result = await client.put(product["path"], json={"capabilities": product["capabilities"]},
                                  headers={"Idempotency-Key": "scenario_config_create_00001", "If-None-Match": "*"})
        assert result.status_code == 201, result.text
        saved = result.json()
        assert saved["revision"] == 1 and saved["scope"]["tenant_id"] == product["actor"].org_id
        assert saved["state"] == "disabled" and saved["handoff_state"] == "linked"
        assert saved["settings"]["purpose"] == REQUEST["purpose"]
        assert saved["settings"]["classification"] == product["classification"]
        assert saved["settings"]["source_refs"] == product["references"]
        assert saved["inherited_fields"] == ["purpose", "classification", "source_refs"]
        assert saved["settings"]["profile_ref"] == {
            "tenant_id": product["actor"].org_id, "project_id": product["project_id"],
            "source_connection_id": "adp.profile", "record_type": "product",
            "record_id": product["product_id"], "record_revision": str(product["profile_revision"]),
        }
        assert "connection_ref" not in saved["settings"]
        assert {"connection_ref", "region", "limits", "execution_delegation"} <= set(saved["gaps"])
        assert result.headers["etag"] == f'"{saved["hash"]}"'
        assert (await client.get(product["path"])).json() == saved
        check = await client.post(f"{product['path']}/check")
        assert check.status_code == 200
        assert check.json() == {"ready": False, "gaps": saved["gaps"], "provider_contacted": False}
        profile = await client.get(product["profile_path"])
        assert profile.status_code == 200 and profile.json()["revision"] == product["profile_revision"] + 1
        selections = profile.json()["configuration"]["selected_capabilities"]
        for selection in selections[:-1]:
            assert selection["configuration_ref"]["record_id"] == saved["configuration_id"]
            assert selection["configuration_ref"]["record_revision"] == "1"
        assert selections[-1] == {"capability": "Delivery", "ownership_mode": "integrated"}
        responses.append(saved)

    assert responses[0]["configuration_id"] != responses[1]["configuration_id"]
    scenario["switch"](first_actor)
    assert (await client.get(second_product["path"])).status_code == 404
    assert len(scenario["connection_reads"]) >= 2 and len(scenario["source_reads"]) >= 2
    assert scenario["provider_attempts"] == []

    async with scenario["sessions"]() as reader:
        assert await reader.scalar(select(func.count()).select_from(Configuration)) == 2
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 2
        assert await reader.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 2
        for product, saved in zip((first_product, second_product), responses, strict=True):
            configuration = await reader.get(Configuration, (product["actor"].org_id, saved["configuration_id"]))
            version = await reader.get(ConfigurationVersion, (product["actor"].org_id, saved["configuration_id"], 1))
            project = await reader.get(Project, (product["actor"].org_id, product["project_id"]))
            changes = (await reader.scalars(select(ProductChange).where(
                ProductChange.tenant_id == product["actor"].org_id,
                ProductChange.product_id == product["product_id"],
            ))).all()
            assert configuration.current_revision == version.revision == 1
            assert configuration.handoff_state == "linked"
            assert version.settings == saved["settings"] and version.hash == saved["hash"]
            assert project.configuration["selected_capabilities"][-1] == {
                "capability": "Delivery", "ownership_mode": "integrated",
            }
            assert len(changes) == 3
            assert all(change.recorded_at.replace(tzinfo=UTC) == scenario["fixed_time"] for change in changes)

@pytest.mark.asyncio
async def test_refresh_and_revision_race(configuration_scenario):
    import asyncio

    scenario = configuration_scenario
    client = scenario["client"]
    first_actor, second_actor = scenario["actors"]
    first_product = await scenario["prepare"](first_actor, "refresh-first", "confidential", ["threat_model"])
    second_product = await scenario["prepare"](second_actor, "refresh-second", "internal", ["threat_model"])
    created = {}
    for product in (first_product, second_product):
        scenario["switch"](product["actor"])
        result = await client.put(product["path"], json={"capabilities": product["capabilities"],
                                                        "exclusions": ["generated/"]},
                                  headers={"Idempotency-Key": "scenario_refresh_create_0001", "If-None-Match": "*"})
        assert result.status_code == 201, result.text
        created[product["product_id"]] = result

    first = created[first_product["product_id"]]
    other = created[second_product["product_id"]]
    updated_profile = await scenario["revise_profile"](first_product, "restricted")
    scenario["switch"](first_actor)
    unchanged = await client.get(first_product["path"])
    assert unchanged.status_code == 200
    assert unchanged.json()["settings"]["classification"] == "confidential"
    assert unchanged.json()["settings"]["exclusions"] == ["generated/"]
    next_ref = {**first.json()["settings"]["profile_ref"], "record_revision": str(updated_profile["revision"])}
    refreshed = await client.post(f'{first_product["path"]}/refresh', json={"profile_ref": next_ref},
                                  headers={"Idempotency-Key": "scenario_refresh_profile_0001",
                                           "If-Match": first.headers["etag"]})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["revision"] == 2 and refreshed.json()["handoff_state"] == "linked"
    assert refreshed.json()["settings"]["classification"] == "restricted"
    assert refreshed.json()["settings"]["source_refs"] == first.json()["settings"]["source_refs"]
    assert refreshed.json()["settings"]["exclusions"] == ["generated/"]
    assert refreshed.json()["settings"]["profile_ref"] == next_ref
    assert refreshed.headers["etag"] != first.headers["etag"]
    assert (await client.get(f'{first_product["path"]}/versions/1')).json()["settings"] == first.json()["settings"]

    current_read = await client.get(first_product["path"])
    assert current_read.status_code == 200, current_read.text
    pinned_read = await client.get(f'{first_product["profile_path"]}/revisions/{next_ref["record_revision"]}')
    assert pinned_read.status_code == 200, pinned_read.text
    assert pinned_read.json()["configuration"]["governance"]["data_classification"] == "restricted"

    both_read = asyncio.Event()
    start_edits = asyncio.Event()
    first_done = asyncio.Event()
    observed_etags = []

    async def edit(exclusions, key, wait_for_first):
        observed = await client.get(first_product["path"])
        observed_etags.append(observed.headers.get("etag"))
        if len(observed_etags) == 2:
            both_read.set()
        await start_edits.wait()
        if wait_for_first:
            await first_done.wait()
        try:
            return await client.put(first_product["path"], json={"exclusions": exclusions}, headers={
                "Idempotency-Key": key, "If-Match": refreshed.headers["etag"],
            })
        finally:
            if not wait_for_first:
                first_done.set()

    writers = (
        asyncio.create_task(edit(["winner/"], "scenario_racing_writer_one_0001", False)),
        asyncio.create_task(edit(["loser/"], "scenario_racing_writer_two_0001", True)),
    )
    await asyncio.wait_for(both_read.wait(), timeout=30)
    assert observed_etags == [refreshed.headers["etag"]] * 2
    start_edits.set()
    results = await asyncio.gather(*writers)
    assert sorted(result.status_code for result in results) == [200, 412], [result.text for result in results]
    accepted = next(result for result in results if result.status_code == 200)
    rejected = next(result for result in results if result.status_code == 412)
    assert rejected.json()["detail"]["code"] == "stale_revision"
    assert accepted.json()["revision"] == 3
    assert accepted.json()["settings"]["exclusions"] in (["winner/"], ["loser/"])
    assert accepted.json()["settings"]["classification"] == "restricted"
    assert accepted.json()["settings"]["profile_ref"] == next_ref
    assert (await client.get(first_product["path"])).json() == accepted.json()
    assert (await client.get(f'{first_product["path"]}/versions/2')).json()["settings"] == refreshed.json()["settings"]

    scenario["switch"](second_actor)
    assert (await client.get(second_product["path"])).json() == other.json()
    assert scenario["provider_attempts"] == []
    async with scenario["sessions"]() as reader:
        identifier = first.json()["configuration_id"]
        config = await reader.get(Configuration, (first_actor.org_id, identifier))
        other_config = await reader.get(Configuration, (second_actor.org_id, other.json()["configuration_id"]))
        assert config.current_revision == 3 and other_config.current_revision == 1
        old, proposed, current = [await reader.get(ConfigurationVersion, (first_actor.org_id, identifier, revision))
                                  for revision in (1, 2, 3)]
        assert old.settings == first.json()["settings"] and old.hash == first.json()["hash"]
        assert proposed.settings == refreshed.json()["settings"] and proposed.hash == refreshed.json()["hash"]
        assert current.settings == accepted.json()["settings"] and current.hash == accepted.json()["hash"]
        assert old.settings["exclusions"] == proposed.settings["exclusions"] == ["generated/"]
        assert old.settings["classification"] == "confidential"
        assert proposed.settings["classification"] == current.settings["classification"] == "restricted"
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 4
        assert await reader.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 2
        changes = (await reader.scalars(select(ProductChange).where(
            ProductChange.tenant_id == first_actor.org_id, ProductChange.product_id == first_product["product_id"],
        ).order_by(ProductChange.revision))).all()
        assert len(changes) == 6
        assert all(change.recorded_at.replace(tzinfo=UTC) == scenario["fixed_time"] for change in changes)

@pytest.mark.asyncio
async def test_scope_replay_outage(configuration_scenario):
    import httpx

    scenario = configuration_scenario
    client = scenario["client"]
    first_actor, second_actor = scenario["actors"]
    first_product = await scenario["prepare"](first_actor, "recovery-first", "confidential", ["threat_model"])
    second_product = await scenario["prepare"](second_actor, "recovery-second", "internal", ["threat_model"])
    create_key = "scenario_recovery_create_0001"
    create_headers = {"Idempotency-Key": create_key, "If-None-Match": "*"}
    body = {"capabilities": ["threat_model"]}

    scenario["switch"](first_actor)
    scenario["faults"]["handoff"] = httpx.ConnectError("product-transport-down")
    saved = await client.put(first_product["path"], json=body, headers=create_headers)
    scenario["faults"]["handoff"] = None
    assert saved.status_code == 201, saved.text
    assert saved.json()["handoff_state"] == "unavailable"
    assert saved.json()["revision"] == 1
    async with scenario["sessions"]() as reader:
        original = await reader.get(ConfigurationVersion, (first_actor.org_id, saved.json()["configuration_id"], 1))
        assert original.settings == saved.json()["settings"]
        assert (await reader.get(Configuration, (first_actor.org_id, saved.json()["configuration_id"]))).handoff_state == "unavailable"
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1
        assert await reader.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 1
        first_changes = (await reader.scalars(select(ProductChange).where(
            ProductChange.tenant_id == first_actor.org_id, ProductChange.product_id == first_product["product_id"],
        ))).all()
        assert len(first_changes) == 2

    scenario["switch"](second_actor)
    other = await client.put(second_product["path"], json=body, headers=create_headers)
    assert other.status_code == 201, other.text
    assert other.json()["configuration_id"] != saved.json()["configuration_id"]
    assert other.json()["scope"]["tenant_id"] == second_actor.org_id
    assert other.json()["handoff_state"] == "linked"
    assert (await client.get(second_product["path"])).json() == other.json()
    attempts_before_replay = len(scenario["product_attempts"])
    scenario["switch"](first_actor)
    replay = await client.put(first_product["path"], json=body, headers=create_headers)
    assert replay.status_code == 201 and replay.json() == saved.json()
    assert len(scenario["product_attempts"]) == attempts_before_replay
    changed = await client.put(first_product["path"], json={**body, "exclusions": ["not-saved/"]},
                               headers=create_headers)
    assert changed.status_code == 409 and changed.json()["detail"]["code"] == "idempotency_conflict"
    new_key = await client.put(first_product["path"], json=body, headers={
        **create_headers, "Idempotency-Key": "scenario_recovery_other_0001",
    })
    assert new_key.status_code == 412

    scenario["switch"](second_actor)
    for method, path, kwargs in (
        (client.get, first_product["path"], {}),
        (client.get, f'{first_product["path"]}/versions/1', {}),
        (client.post, f'{first_product["path"]}/check', {}),
        (client.put, first_product["path"], {"json": body, "headers": create_headers}),
        (client.put, first_product["path"], {"json": {"exclusions": ["foreign/"]}, "headers": {
            "Idempotency-Key": "scenario_foreign_edit_00001", "If-Match": saved.headers["etag"],
        }}),
        (client.post, f'{first_product["path"]}/refresh', {
            "json": {"profile_ref": saved.json()["settings"]["profile_ref"]},
            "headers": {"Idempotency-Key": "scenario_foreign_refresh_0001", "If-Match": saved.headers["etag"]},
        }),
    ):
        denied = await method(path, **kwargs)
        assert denied.status_code == 404, denied.text
        assert saved.json()["configuration_id"] not in denied.text
    assert (await client.get(second_product["path"])).json() == other.json()

    scenario["switch"](first_actor)
    scenario["faults"]["profile"] = httpx.ConnectError("product-transport-down")
    for method, path, kwargs in (
        (client.get, first_product["path"], {}),
        (client.post, f'{first_product["path"]}/check', {}),
        (client.put, first_product["path"], {"json": body, "headers": create_headers}),
        (client.put, first_product["path"], {"json": {"exclusions": ["outage/"]}, "headers": {
            "Idempotency-Key": "scenario_outage_edit_00001", "If-Match": saved.headers["etag"],
        }}),
        (client.post, f'{first_product["path"]}/refresh', {
            "json": {"profile_ref": saved.json()["settings"]["profile_ref"]},
            "headers": {"Idempotency-Key": "scenario_outage_refresh_0001", "If-Match": saved.headers["etag"]},
        }),
    ):
        unavailable = await method(path, **kwargs)
        assert unavailable.status_code == 503, unavailable.text
        assert unavailable.json()["detail"] == {"code": "dependency_unavailable", "retryable": True}
        assert "product-transport-down" not in unavailable.text
    scenario["faults"]["profile"] = None
    scenario["faults"]["sources"] = httpx.ConnectError("product-sources-down")
    unavailable = await client.get(first_product["path"])
    assert unavailable.status_code == 503
    assert unavailable.json()["detail"]["code"] == "dependency_unavailable"
    scenario["faults"]["sources"] = None

    assert len(scenario["product_attempts"]) == attempts_before_replay
    assert scenario["provider_attempts"] == []
    async with scenario["sessions"]() as reader:
        original = await reader.get(ConfigurationVersion, (first_actor.org_id, saved.json()["configuration_id"], 1))
        assert original.settings == saved.json()["settings"] and original.hash == saved.json()["hash"]
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 2
        assert await reader.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 2

    recovered = await client.post(f'{first_product["path"]}/handoff', headers={
        "Idempotency-Key": "scenario_recovery_handoff_0001", "If-Match": saved.headers["etag"],
    })
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["handoff_state"] == "linked"
    assert recovered.json()["settings"] == saved.json()["settings"]
    assert recovered.json()["revision"] == 1
    assert (await client.get(first_product["path"])).json() == recovered.json()
    check = await client.post(f'{first_product["path"]}/check')
    assert check.status_code == 200 and check.json()["ready"] is False
    assert check.json()["provider_contacted"] is False
    assert len(scenario["product_attempts"]) == attempts_before_replay + 1
    assert scenario["provider_attempts"] == []
    async with scenario["sessions"]() as reader:
        configuration = await reader.get(Configuration, (first_actor.org_id, saved.json()["configuration_id"]))
        version = await reader.get(ConfigurationVersion, (first_actor.org_id, saved.json()["configuration_id"], 1))
        assert configuration.current_revision == 1 and configuration.handoff_state == "linked"
        assert version.settings == saved.json()["settings"]
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 2
        assert await reader.scalar(select(func.count()).select_from(ConfigurationReceipt)) == 2
        changes = (await reader.scalars(select(ProductChange).where(
            ProductChange.tenant_id == first_actor.org_id, ProductChange.product_id == first_product["product_id"],
        ))).all()
        assert len(changes) == 3
        assert all(change.recorded_at.replace(tzinfo=UTC) == scenario["fixed_time"] for change in changes)


@pytest.mark.asyncio
async def test_configuration_options(configuration_scenario, monkeypatch):
    from src import l5_integration

    scenario = configuration_scenario
    client = scenario["client"]
    first_actor, second_actor = scenario["actors"]
    first = await scenario["prepare"](first_actor, "options-first", "internal", ["threat_model", "code_review"])
    second = await scenario["prepare"](second_actor, "options-second", "confidential", ["threat_model"])
    scenario["switch"](first_actor)
    path = f'{first["path"]}/options'
    missing = await client.get(path)
    assert missing.status_code == 200, missing.text
    assert missing.headers["cache-control"] == "no-store"
    assert missing.json()["connections"] == []
    assert missing.json()["sources"] == first["references"]
    assert "connection_revision_unavailable" in missing.json()["unavailable_reasons"]
    assert missing.json()["regions"] == []
    assert missing.json()["capabilities"] == first["capabilities"]
    original_inputs = l5_integration.GatewayConfigurationBackend.profile_inputs

    async def incomplete_inputs(backend, profile, product_id, project_id, service_id):
        relationship, profile_ref, available = await original_inputs(backend, profile, product_id, project_id, service_id)
        return relationship, profile_ref, {**available, "next_cursor": "more"}

    with monkeypatch.context() as partial:
        partial.setattr(l5_integration.GatewayConfigurationBackend, "profile_inputs", incomplete_inputs)
        incomplete = await client.get(path)
    assert incomplete.status_code == 200
    assert incomplete.json()["sources"] == incomplete.json()["connections"] == []
    assert "source_coverage_incomplete" in incomplete.json()["unavailable_reasons"]
    invented = {"tenant_id": first_actor.org_id, "project_id": first["project_id"],
                "source_connection_id": f"{first_actor.org_id}-connection-one", "record_type": "connection",
                "record_id": f"{first_actor.org_id}-connection-one", "record_revision": "invented"}
    body = {"capabilities": first["capabilities"], "connection_ref": invented,
            "overrides": [{"field": "connection_ref", "value": invented, "reason": "Choose provider"}]}
    headers = {"Idempotency-Key": "options_create_configuration_001", "If-None-Match": "*"}
    rejected = await client.put(first["path"], json=body, headers=headers)
    assert rejected.status_code == 422, rejected.text
    scenario["typed_connections"].update(enabled=True, project_id=first["project_id"])
    options = await client.get(path)
    assert options.status_code == 200, options.text
    refs = options.json()["connections"]
    assert len(refs) == 2 and refs[0] != refs[1]
    assert {ref["record_id"] for ref in refs} == {
        f"{first_actor.org_id}-connection-one", f"{first_actor.org_id}-connection-two"}
    assert "connection_revision_unavailable" not in options.json()["unavailable_reasons"]
    assert options.json()["sources"] == first["references"]
    body["connection_ref"] = refs[0]
    body["overrides"][0]["value"] = refs[0]
    created = await client.put(first["path"], json=body, headers=headers)
    assert created.status_code == 201, created.text
    assert created.json()["settings"]["connection_ref"] == refs[0]
    assert (await client.get(first["path"])).json()["settings"]["connection_ref"] == refs[0]
    scenario["typed_connections"].update(enabled=False)
    assert (await client.get(first["path"])).status_code == 404
    scenario["switch"](second_actor)
    assert (await client.get(path)).status_code == 404
    second_options = await client.get(f'{second["path"]}/options')
    assert second_options.status_code == 200
    assert second_options.json()["connections"] == []
    scenario["faults"]["sources"] = httpx.ConnectError("product-options-down")
    outage = await client.get(f'{second["path"]}/options')
    assert outage.status_code == 503 and outage.json()["detail"]["retryable"] is True
    scenario["faults"]["sources"] = None
    assert scenario["provider_attempts"] == []
    async with scenario["sessions"]() as reader:
        assert await reader.scalar(select(func.count()).select_from(ConfigurationVersion)) == 1


@pytest.mark.asyncio
async def test_finops_configuration_uses_authorized_connection_without_repository(configuration_scenario):
    scenario = configuration_scenario
    client = scenario["client"]
    actor = scenario["actors"][0]
    product = await scenario["prepare"](actor, "finops", "internal", ["finops"])
    path = product["path"].replace("/security/", "/finops/")
    scenario["typed_connections"].update(enabled=True, project_id=product["project_id"])
    scenario["permissions"][(actor.org_id, product["project_id"])].clear()
    original_profile = (await client.get(product["profile_path"])).json()
    updated = await client.patch(product["profile_path"] + "/configuration", json={"configuration": {
        **original_profile["configuration"], "basic": {},
    }}, headers={"Idempotency-Key": "finops_profile_remove_sources_0001",
                "If-Profile-Revision": str(original_profile["revision"])})
    assert updated.status_code == 200, updated.text
    options = await client.get(path + "/options")
    assert options.status_code == 200, options.text
    assert options.json()["sources"] == []
    connection = options.json()["connections"][0]
    selected = {"service_id": "finops", "capabilities": ["cost_inquiry"], "enabled": False,
                "connection_ref": connection, "region": "us-east-1",
                "limits": {"deadline_seconds": 3600},
                "overrides": [{"field": "connection_ref", "value": connection, "reason": "Selected"},
                              {"field": "region", "value": "us-east-1", "reason": "Selected"}],
                "finops": {"billing_scope": {"account_ids": ["123456789012"], "view_ref": "view-example"},
                           "agent_mode": "adopt", "native_agent_ref": "agent-example", "data_role_ref": "role-example"}}
    created = await client.put(path, json=selected, headers={
        "Idempotency-Key": "finops_configuration_create_0001", "If-None-Match": "*"})
    assert created.status_code == 201, created.text
    config = created.json()
    assert config["settings"]["source_refs"] == []
    assert config["settings"]["profile_ref"]["record_revision"] == str(updated.json()["revision"])
    assert config["settings"]["finops"] == selected["finops"]
    assert "source_refs" not in config["gaps"]
    assert "billing_scope_unverified" in config["gaps"]
    assert "native_unqualified" in config["gaps"]
    assert (await client.get(path)).json() == config
    check = await client.post(path + "/check")
    assert check.status_code == 200 and check.json()["provider_contacted"] is False
    assert check.json()["ready"] is False
    assert (await client.put(path, json={"region": "us-west-2"}, headers={
        "Idempotency-Key": "finops_configuration_update_0001", "If-Match": '"stale"'})).status_code == 412
    assert (await client.get(path)).json()["settings"]["finops"] == selected["finops"]
    revised = await scenario["revise_profile"](product, "restricted")
    revised_ref = {**config["settings"]["profile_ref"], "record_revision": str(revised["revision"])}
    refreshed = await client.post(path + "/refresh", json={"profile_ref": revised_ref}, headers={
        "Idempotency-Key": "finops_configuration_refresh_0001", "If-Match": created.headers["ETag"]})
    assert refreshed.status_code == 200, refreshed.text
    assert refreshed.json()["settings"]["profile_ref"] == revised_ref
    assert refreshed.json()["settings"]["finops"] == selected["finops"]
    assert refreshed.json()["settings"]["connection_ref"] == connection
    assert refreshed.json()["settings"]["source_refs"] == []
    stale = await client.post(path + "/refresh", json={"profile_ref": revised_ref}, headers={
        "Idempotency-Key": "finops_configuration_refresh_0002", "If-Match": created.headers["ETag"]})
    assert stale.status_code == 412
    assert scenario["provider_attempts"] == []
    async with scenario["sessions"]() as reader:
        version = await reader.get(ConfigurationVersion, (actor.org_id, config["configuration_id"], 1))
        assert version.settings["finops"] == selected["finops"]


@pytest.mark.asyncio
async def test_finops_configuration_isolated_by_project_and_tenant(configuration_scenario):
    scenario = configuration_scenario
    client = scenario["client"]
    first_actor, second_actor = scenario["actors"]
    products = [
        await scenario["prepare"](actor, label, "internal", ["finops"])
        for actor, label in ((first_actor, "finops-project-one"),
                             (first_actor, "finops-project-two"),
                             (second_actor, "finops-other-tenant"))
    ]
    stored = []
    for index, product in enumerate(products):
        scenario["switch"](product["actor"])
        scenario["typed_connections"].update(enabled=True, project_id=product["project_id"])
        scenario["permissions"][(product["actor"].org_id, product["project_id"])].clear()
        path = product["path"].replace("/security/", "/finops/")
        options = await client.get(path + "/options")
        assert options.status_code == 200, options.text
        connection = options.json()["connections"][0]
        scope = {"account_ids": [f"{index + 1:012d}"], "view_ref": f"view-{index + 1}"}
        created = await client.put(path, json={
            "service_id": "finops", "capabilities": ["cost_inquiry"], "enabled": False,
            "connection_ref": connection, "region": "us-east-1", "finops": {"billing_scope": scope},
            "overrides": [{"field": "connection_ref", "value": connection, "reason": "Selected"},
                          {"field": "region", "value": "us-east-1", "reason": "Selected"}],
        }, headers={"Idempotency-Key": "finops_isolated_config_0001", "If-None-Match": "*"})
        assert created.status_code == 201, created.text
        assert created.json()["settings"]["finops"]["billing_scope"] == scope
        stored.append((path, scope))
    scenario["switch"](first_actor)
    for product, (path, scope) in zip(products[:2], stored[:2]):
        scenario["typed_connections"]["project_id"] = product["project_id"]
        view = await client.get(path)
        assert view.status_code == 200, view.text
        assert view.json()["settings"]["finops"]["billing_scope"] == scope
        check = await client.post(path + "/check")
        assert check.status_code == 200 and check.json()["ready"] is False
    assert (await client.get(stored[2][0])).status_code == 404
    scenario["switch"](second_actor)
    for path, _ in stored[:2]:
        assert (await client.get(path)).status_code == 404
        assert (await client.post(path + "/check")).status_code == 404
    assert scenario["provider_attempts"] == []


@pytest.mark.asyncio
async def test_mcp_configuration_edit_preserves_http_etags(configuration_scenario, monkeypatch, request):
    from src.internal import tools_l5

    contract = Path(__file__).resolve().parents[4] / "docs/l5-services"
    monkeypatch.setattr(tools_l5, "files", lambda package: contract)
    tools_l5.l5_tool_catalogue.cache_clear()
    tools_l5.l5_operations.cache_clear()
    request.addfinalizer(tools_l5.l5_tool_catalogue.cache_clear)
    request.addfinalizer(tools_l5.l5_operations.cache_clear)
    scenario = configuration_scenario
    first_actor, second_actor = scenario["actors"]
    products = [await scenario["prepare"](first_actor, "mcp-first", "confidential", ["threat_model"]),
                await scenario["prepare"](second_actor, "mcp-second", "internal", ["threat_model"])]
    client = scenario["client"]
    operations = {item["name"]: item for item in tools_l5.available_l5_catalogue()["tools"]}

    async def invoke(tool, arguments):
        response = await client.post("/v1/l5/mcp/tools/call", json={"tool": tool, "arguments": arguments})
        assert response.status_code == 200, response.text
        result = response.json()
        assert json.loads(result["content"][0]["text"]) == result["structuredContent"]
        return result

    for product in products:
        scenario["switch"](product["actor"])
        scope = {"product_id": product["product_id"], "project_id": product["project_id"],
                 "service_id": "security"}
        created = await invoke("l5___save_configuration", {
            **scope, "input": {"capabilities": product["capabilities"]},
            "idempotency_key": "mcp-create-configuration-0001", "create_only": True,
        })
        assert created["structuredContent"]["http_status"] == 201
        assert created["structuredContent"]["etag"].startswith('"')
        Draft202012Validator(operations["l5.save_configuration"]["outputSchema"]).validate(created["structuredContent"])
        read = await invoke("l5___get_configuration", scope)
        etag = read["structuredContent"]["etag"]
        direct = await client.get(product["path"])
        assert etag == direct.headers["etag"] and read["structuredContent"]["data"] == direct.json()
        edited = await invoke("l5___save_configuration", {
            **scope, "input": {"exclusions": ["mcp-edited/"]},
            "idempotency_key": "mcp-edit-configuration-00001", "if_match": etag,
        })
        assert edited["structuredContent"]["http_status"] == 200
        assert edited["structuredContent"]["etag"] != etag
        assert edited["structuredContent"]["data"]["revision"] == 2
        Draft202012Validator(operations["l5.save_configuration"]["outputSchema"]).validate(edited["structuredContent"])
        stale = await invoke("l5___save_configuration", {
            **scope, "input": {"exclusions": ["stale/"]},
            "idempotency_key": "mcp-stale-configuration-0001", "if_match": etag,
        })
        assert stale["isError"] is True
        assert stale["structuredContent"]["http_status"] == 412
        assert stale["structuredContent"]["error"]["code"] == "stale_revision"
        async with scenario["sessions"]() as independent:
            configuration = (await independent.scalars(select(Configuration).where(
                Configuration.tenant_id == product["actor"].org_id,
                Configuration.product_id == product["product_id"],
            ))).one()
            versions = (await independent.scalars(select(ConfigurationVersion).where(
                ConfigurationVersion.tenant_id == product["actor"].org_id,
                ConfigurationVersion.configuration_id == configuration.configuration_id,
            ).order_by(ConfigurationVersion.revision))).all()
            assert [version.revision for version in versions] == [1, 2]
            assert edited["structuredContent"]["etag"] == f'"{versions[-1].hash}"'
    assert scenario["provider_attempts"] == []
