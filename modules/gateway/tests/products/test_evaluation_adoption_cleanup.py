# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Exercise adoption, unlink and retirement through real local Product routes."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductOperation
from tests.products.test_evaluation_onboarding_cleanup import assert_retirement, root
from tests.products.test_evaluation_repository_cleanup import prepare_repository
from tests.products.test_evaluation_retirement import evaluator as evaluator
from tests.products.test_evaluation_retirement import owned as owned
from tests.products.test_i07_api import mutation_headers


async def make_running(client, manifest):
    response = await client.patch(root(manifest), json={"starting_point": "running_product"}, headers=mutation_headers(1, "adoption_starting_point"))
    assert response.status_code == 200 and response.json()["revision"] == 2, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-repository_cleanup"], indirect=True)
@pytest.mark.parametrize("stage", ["created", "running", "session", "preview", "confirmed", "bound", "unlinked"])
async def test_adoption_retires_at_every_stage_and_retains_provider_receipts(owned, db_session, test_client, monkeypatch, stage):
    manifest, _, other = owned
    source_ids = ()
    if stage != "created":
        await make_running(test_client, manifest)
    if stage not in ("created", "running"):
        await prepare_repository(test_client, monkeypatch, manifest, stage if stage in ("session", "preview") else "confirmed", revision=2)
    if stage in ("bound", "unlinked"):
        connection = SimpleNamespace(
            id="installation", org_id=manifest["tenant_id"], provider="github", installation_id="17", provider_scope_id="42", ownership_disputed=False
        )
        monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=connection))
        profile = (await test_client.get(root(manifest))).json()
        selected = await test_client.post(
            root(manifest) + "/bindings",
            json={
                "kind": "repository",
                "provider": "github",
                "namespace": "42",
                "native_id": "91",
                "display_name": "example/template",
                "connection_ref": {"kind": "github_installation", "id": "installation"},
            },
            headers=mutation_headers(profile["revision"], "adoption_source_bind"),
        )
        assert selected.status_code == 201, selected.text
        source_ids = (selected.json()["id"],)
        if stage == "unlinked":
            profile = (await test_client.get(root(manifest))).json()
            unlinked = await test_client.delete(
                root(manifest) + "/bindings/" + source_ids[0], headers=mutation_headers(profile["revision"], "adoption_source_unlink")
            )
            assert unlinked.status_code == 200, unlinked.text
    effects = select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"], ProductOperation.operation != "createProduct")
    receipts = {op.id: deepcopy(op.receipt) for op in await db_session.scalars(effects)}
    monkeypatch.setattr(
        "src.product_onboarding.repository_creation.create_confirmed_repository",
        AsyncMock(side_effect=AssertionError("Cleanup must not create repositories")),
    )
    await assert_retirement(db_session, test_client, manifest, other, source_ids=source_ids)
    assert {op.id: op.receipt for op in await db_session.scalars(effects)} == receipts


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-repository_cleanup"], indirect=True)
@pytest.mark.parametrize("fault", ["unrelated_edit", "hash", "receipt", "request"])
async def test_adoption_cleanup_refuses_unowned_product_changes(owned, db_session, test_client, fault):
    manifest, _, _ = owned
    await make_running(test_client, manifest)
    operation = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"], ProductOperation.operation == "updateProduct")
    )
    if fault == "unrelated_edit":
        response = await test_client.patch(root(manifest), json={"purpose": "New real work"}, headers=mutation_headers(2, "unrelated_product_edit"))
        assert response.status_code == 200, response.text
    elif fault == "hash":
        operation.request_hash = "0" * 64
    elif fault == "receipt":
        operation.receipt = {**operation.receipt, "revision": 99}
    else:
        operation.request = {**operation.request, "patch": {"starting_point": "idea"}}
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))).archived_at is None
