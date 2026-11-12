# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Local repository fixture retirement preserves provider receipts and history."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductOperation
from tests.products.test_evaluation_onboarding_cleanup import assert_retirement, root
from tests.products.test_evaluation_retirement import evaluator as evaluator
from tests.products.test_evaluation_retirement import owned as owned
from tests.products.test_i07_api import mutation_headers


async def prepare_repository(test_client, monkeypatch, manifest, stage, *, revision=1):
    path = root(manifest)
    started = await test_client.post(path + "/onboarding-sessions", json={}, headers=mutation_headers(revision, "repository_session_123"))
    assert started.status_code == 201, started.text
    session_id = started.json()["id"]
    if stage == "session":
        return
    ref = {
        "tenant_id": manifest["tenant_id"],
        "project_id": manifest["project_id"],
        "source_connection_id": "installation",
        "record_type": "repository",
        "record_id": "91",
        "record_revision": "a" * 40,
    }
    plan = {
        "connection_ref": {"kind": "github_installation", "id": "installation"},
        "owner_native_id": "42",
        "name": "eval-product-" + manifest["run_id"] + "-repository",
        "visibility": "private",
        "confirmed": False,
        "template_ref": ref,
        "protections_ref": {**ref, "record_type": "repository_protections", "record_revision": "b" * 64},
    }
    monkeypatch.setattr("src.product_onboarding.handoffs.verify_repository_plan", AsyncMock(return_value=SimpleNamespace(installation_id="17")))
    preview = await test_client.post(
        path + "/onboarding-sessions/" + session_id + "/repository-plans",
        json={"repository_plan": plan},
        headers=mutation_headers(revision, "repository_preview_123"),
    )
    assert preview.status_code == 201, preview.text
    if stage == "preview":
        return
    receipt = {
        "native_id": "92",
        "owner_native_id": "42",
        "applied_plan": {**plan, "confirmed": True},
        "coverage": "complete",
        "protections_applied": True,
    }
    create = AsyncMock(return_value=receipt)
    monkeypatch.setattr("src.product_onboarding.repository_creation.create_confirmed_repository", create)
    confirmed = await test_client.post(
        path + "/onboarding-sessions/" + session_id + "/handoffs",
        json={
            "target": "repository_create",
            "action": "create_repository",
            "preview_id": preview.json()["id"],
            "repository_plan": {**plan, "confirmed": True},
        },
        headers=mutation_headers(revision, "repository_confirm_123"),
    )
    assert confirmed.status_code == 202 and confirmed.json()["state"] == "succeeded", confirmed.text
    assert create.await_count == 1
    return confirmed.json()["id"]


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-repository_recovery"], indirect=True)
@pytest.mark.parametrize("stage", ["created", "session", "preview", "confirmed"])
async def test_repository_records_retire_at_each_settled_stage(owned, db_session, test_client, monkeypatch, stage):
    manifest, _, other = owned
    if stage != "created":
        await prepare_repository(test_client, monkeypatch, manifest, stage)
    monkeypatch.setattr(
        "src.product_onboarding.repository_creation.create_confirmed_repository", AsyncMock(side_effect=AssertionError("Retirement must not create"))
    )
    await assert_retirement(db_session, test_client, manifest, other)


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-repository_recovery"], indirect=True)
@pytest.mark.parametrize("fault", ["running", "outcome_unknown", "actor", "hash", "receipt", "protections", "preview_link"])
async def test_repository_retirement_refuses_unsettled_or_mismatched_effects(owned, db_session, test_client, monkeypatch, fault):
    manifest, _, _ = owned
    operation_id = await prepare_repository(test_client, monkeypatch, manifest, "confirmed")
    operation = await db_session.get(ProductOperation, (manifest["tenant_id"], operation_id), populate_existing=True)
    if fault in ("running", "outcome_unknown"):
        operation.state = fault
    elif fault == "actor":
        operation.actor_id = "another-actor"
    elif fault == "hash":
        operation.request_hash = "f" * 64
    elif fault in ("receipt", "protections"):
        receipt = deepcopy(operation.receipt)
        receipt["native_id" if fault == "receipt" else "protections_applied"] = "another" if fault == "receipt" else False
        operation.receipt = receipt
    else:
        preview = await db_session.scalar(
            select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"], ProductOperation.operation == "repositoryPreview")
        )
        preview.provider_operation_id = "another-operation"
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    product = await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]), populate_existing=True)
    assert product.archived_at is None
