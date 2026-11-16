"""Offline V10 contract: actual CLI routes, scoped state, and owned retirement.

The browser transport is replaced with the same public start/guidance requests;
this does not count as a deployed browser acceptance run.
"""

import asyncio
from copy import deepcopy

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import retire_run_product
from src.products.models import ProductChange, ProductOperation
from tests.products.test_i01 import REQUEST
from tests.products.test_i07_api import mutation_headers

pytest_plugins = ("tests.products.test_v09_live_preparation",)


@pytest.mark.asyncio
@pytest.mark.parametrize("starting_point", ("idea", "existing_assets", "running_product"))
async def test_cli_journey_uses_current_scope_and_retires_only_its_product(
    preparation,
    test_client,
    db_session,
    monkeypatch,
    starting_point,
):
    from tests.e2e.cli_uplift import product_onboarding_full as full
    from tests.e2e.new_ui import test_product_guidance as browser
    from tests.e2e.new_ui import test_product_resume as clients
    from tests.e2e.product_onboarding.product_v06_live import api_json
    from tests.e2e.product_onboarding.product_v10_live import source_inventory

    monkeypatch.setattr(full, "installed_cli", clients.installed_cli)
    monkeypatch.setattr(browser, "installed_cli", clients.installed_cli)
    key = "v10_journey_create_" + starting_point
    created = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "eval-product-product-42-1-cli_" + starting_point}, headers={"Idempotency-Key": key}
    )
    assert created.status_code == 201, created.text
    product = created.json()
    fixture = {**preparation.fixture, "product_id": product["product_id"], "project_id": product["project_id"], "owned_fixture": True}
    path = f"/v1/products/{fixture['product_id']}/projects/{fixture['project_id']}"
    provider, record = preparation.provider, preparation.record
    if starting_point != "idea":
        changed = await test_client.patch(path, json={"starting_point": starting_point}, headers=mutation_headers(1, "v10_start_" + starting_point))
        assert changed.status_code == 200, changed.text
    unrelated_before = (await test_client.get(preparation.path)).json()

    def create_ui_session():
        current = clients.read_profile(provider, provider.base_url, fixture)
        url = provider.base_url + "/api" + path + "/onboarding-sessions"
        session = api_json(
            provider.request, fixture["owner"], "post", url, body={}, headers=mutation_headers(current["revision"], "v10_session_" + starting_point)
        )
        guided = api_json(
            provider.request,
            fixture["owner"],
            "post",
            url + "/" + session["id"] + "/guidance",
            body={"mode": "deterministic", "message": "What is missing?"},
            headers=mutation_headers(session["revision"], "v10_browser_" + starting_point),
        )
        return session, guided["message"]

    run = {
        "fixture": fixture,
        "provider": provider,
        "base_url": provider.base_url,
        "binary": "local-cli",
        "checksums": {"local": True},
        "record": record,
        "deployment_source_revision": fixture["source_revision"],
        "requirements_revision": "b" * 40,
        "create_ui_session": create_ui_session,
        "observe_provider": lambda: source_inventory(provider, fixture, record),
    }
    result = await asyncio.to_thread(full.run_full_journey, run, starting_point, fixture["source_revision"], "b" * 40)
    assert result["starting_point"] == starting_point
    assert result["revision"] == (2 if starting_point == "idea" else 3)
    assert [entry["command"][0] for entry in record.cli_events] == ["resume", "guide", "step"]
    saved = (await test_client.get(path)).json()
    assert saved["product"]["purpose"] == "Confirmed by direct edit" and not saved["configuration"]
    operations = (await db_session.scalars(select(ProductOperation).where(ProductOperation.product_id == product["product_id"]))).all()
    assert {op.operation for op in operations} == {"createProduct", "startOnboarding", "updateStep"} | (
        {"updateProduct"} if starting_point != "idea" else set()
    )
    assert all(op.provider_operation_id is None for op in operations)
    history = {
        item.id: deepcopy(item.snapshot)
        for item in await db_session.scalars(select(ProductChange).where(ProductChange.product_id == product["product_id"]))
    }
    manifest = {name: fixture[name] for name in ("tenant_id", "actor_id", "run_id", "source_revision", "product_id", "project_id")}
    manifest["idempotency_key"] = key
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt["fixture_removed"] is True
    assert await retire_run_product(db_session, manifest) == receipt
    assert (await test_client.get(path)).status_code == 404
    assert (await test_client.get(preparation.path)).json() == unrelated_before
    for identity, snapshot in history.items():
        assert (await db_session.get(ProductChange, (fixture["tenant_id"], identity))).snapshot == snapshot
