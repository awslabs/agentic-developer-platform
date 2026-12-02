# ruff: noqa: F811 -- pytest fixtures are injected by name.
"""Retire financial fixtures using real saved operations and retained history."""

from copy import deepcopy
from datetime import timedelta

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project, ProjectRun
from src.shared.models.base import utcnow
from tests.products.test_evaluation_retirement import HEADERS, PATH
from tests.products.test_evaluation_retirement import evaluator as evaluator
from tests.products.test_evaluation_retirement import owned as owned
from tests.products.test_i01 import REQUEST
from tests.products.test_i07_api import mutation_headers
from tests.products.test_v09_live_preparation import preparation as preparation

pytest_plugins = ("tests.products.test_i07_api",)


async def confirm_date(test_client, preparation, prepared):
    response = await test_client.put(
        preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/steps/financials",
        json={"action": "confirm", "proposal_id": prepared["proposal_id"], "confirmed_paths": ["/configuration/financials/release_target_date"]},
        headers=mutation_headers(prepared["session_before_confirmation"]["revision"], "financial_cleanup_confirm_001"),
    )
    assert response.status_code == 200, response.text
    return response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-financial_browser"], indirect=True)
async def test_protected_route_recovers_before_any_financial_source_was_created(test_client, owned):
    manifest, _, other = owned
    first = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert first.status_code == 200, first.text
    assert first.json()["fixture_removed"] is True and first.json()["source_binding_ids"] == []
    replay = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).json() == other


@pytest.mark.asyncio
@pytest.mark.parametrize("stage", ("selected", "prepared", "confirmed", "unlinked", "excluded", "resumed"))
async def test_financial_cleanup_after_each_setup_or_acceptance_stage(preparation, test_client, db_session, stage):
    from src.products.models import ProductOnboardingSession

    manifest = preparation.manifest
    prepared = await preparation.run() if stage != "selected" else None
    if stage == "confirmed":
        await confirm_date(test_client, preparation, prepared)
    elif stage == "resumed":
        from tests.e2e.cli_uplift.product_financials import verify_financial_progress

        confirmed = await confirm_date(test_client, preparation, prepared)
        assert await confirm_date(test_client, preparation, prepared) == confirmed
        step_path = preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/steps/financials"
        later = await test_client.put(
            step_path, json={"action": "later"}, headers=mutation_headers(confirmed["revision"], "financial_cleanup_later_001")
        )
        assert later.status_code == 200, later.text
        later_profile = (await test_client.get(preparation.path)).json()
        excluded = await test_client.put(
            step_path,
            json={"action": "not_applicable", "reason": "No financial approval requested"},
            headers=mutation_headers(later.json()["revision"], "financial_cleanup_exclude_001"),
        )
        assert excluded.status_code == 200, excluded.text
        excluded_profile = (await test_client.get(preparation.path)).json()
        verify_financial_progress(later.json(), later_profile, excluded.json(), excluded_profile, document_connected=True)
    elif stage == "unlinked":
        response = await test_client.delete(
            preparation.path + "/bindings/" + preparation.binding["id"],
            headers=mutation_headers(prepared["session_before_confirmation"]["revision"], "financial_cleanup_unlink_001"),
        )
        assert response.status_code == 200, response.text
    elif stage == "excluded":
        response = await test_client.put(
            preparation.path + "/onboarding-sessions/" + prepared["session_id"] + "/steps/financials",
            json={"action": "not_applicable", "reason": "No financial approval requested"},
            headers=mutation_headers(prepared["session_before_confirmation"]["revision"], "financial_cleanup_exclude_001"),
        )
        assert response.status_code == 200, response.text
    source = await db_session.get(ProductSourceBinding, (manifest["tenant_id"], preparation.binding["id"]))
    source_identity = {name: deepcopy(getattr(source, name)) for name in ("installation_id", "native_id", "namespace", "desired")}
    saved = {
        change.id: deepcopy(change.snapshot)
        for change in await db_session.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
    }
    operations_before = {
        op.id: deepcopy(op.request)
        for op in await db_session.scalars(select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"]))
    }
    other = await test_client.post(
        "/v1/products", json={**REQUEST, "name": "Keep unrelated Product"}, headers={"Idempotency-Key": "financial_cleanup_other_001"}
    )
    assert other.status_code == 201, other.text
    other_path = f"/v1/products/{other.json()['product_id']}/projects/{other.json()['project_id']}"
    calls_before = preparation.reader.await_count
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt["fixture_removed"] is True and receipt["source_binding_ids"] == [preparation.binding["id"]]
    assert (await retire_run_product(db_session, manifest)) == receipt
    await db_session.commit()
    assert preparation.reader.await_count == calls_before
    for suffix in ("", "/changes", "/revisions/1"):
        assert (await test_client.get(preparation.path + suffix)).status_code == 404
    assert (await test_client.get(other_path)).json() == other.json()
    assert (await test_client.get("/v1/products")).json()["items"][0]["id"] == other.json()["product_id"]
    assert source.status == "unlinked" and source.unlinked_at is not None
    assert {name: getattr(source, name) for name in source_identity} == source_identity
    for change_id, snapshot in saved.items():
        assert (await db_session.get(ProductChange, (manifest["tenant_id"], change_id))).snapshot == snapshot
    operations_after = {
        op.id: op.request for op in await db_session.scalars(select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"]))
    }
    assert operations_after == operations_before
    cleanup_changes = [
        row
        for row in await db_session.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
        if row.changed_paths == ["/fixture_cleanup"]
    ]
    assert len(cleanup_changes) == 1
    if prepared:
        session = await db_session.get(ProductOnboardingSession, (manifest["tenant_id"], prepared["session_id"]))
        assert session.state == "cancelled" and session.proposals
        assert (await test_client.get(preparation.path + "/onboarding-sessions/" + prepared["session_id"])).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault",
    (
        "foreign_actor",
        "source_identity",
        "shared_project",
        "budget",
        "agent_run",
        "delivery_flow",
        "provider_operation",
        "unrecorded_values",
    ),
)
async def test_financial_cleanup_refuses_unowned_or_executing_resources(preparation, test_client, db_session, fault):
    await preparation.run()
    manifest = preparation.manifest
    product = await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))
    project = await db_session.get(Project, (manifest["tenant_id"], manifest["project_id"]))
    source = await db_session.get(ProductSourceBinding, (manifest["tenant_id"], preparation.binding["id"]))
    if fault in ("foreign_actor", "provider_operation"):
        op = await db_session.scalar(
            select(ProductOperation).where(ProductOperation.product_id == product.id, ProductOperation.operation == "guideOnboarding")
        )
        if fault == "foreign_actor":
            op.actor_id = "another-actor"
        else:
            op.provider_operation_id = "external-provider-job"
    elif fault == "source_identity":
        source.native_id = "456:another-project/plan.json"
    elif fault == "budget":
        project.budget_policy_ref = {"record_id": "active-execution-budget"}
    elif fault == "agent_run":
        db_session.add(
            ProjectRun(
                tenant_id=manifest["tenant_id"],
                run_id="observed-agent-run",
                product_id=product.id,
                project_id=project.id,
                owner_user_id=manifest["actor_id"],
                relationship_revision=1,
            )
        )
    elif fault == "delivery_flow":
        from src.orchestration.models import OrchestrationFlow

        db_session.add(
            OrchestrationFlow(
                org_id=manifest["tenant_id"], slug="financial-fixture-flow", title="Connected flow", product_id=product.id, project_id=project.id
            )
        )
    elif fault == "unrecorded_values":
        project.configuration = {**project.configuration, "financials": {**project.configuration["financials"], "release_target_date": "2028-01-01"}}
    else:
        other = await test_client.post(
            "/v1/products", json={**REQUEST, "name": "Shared Product"}, headers={"Idempotency-Key": "financial_cleanup_shared_001"}
        )
        assert other.status_code == 201, other.text
        db_session.add(
            ProductProjectBinding(
                tenant_id=manifest["tenant_id"],
                product_id=other.json()["product_id"],
                project_id=project.id,
                valid_from=utcnow() - timedelta(days=2),
                valid_to=utcnow() - timedelta(days=1),
                provenance={"actor_id": manifest["actor_id"], "source": "direct_input"},
            )
        )
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError):
        await retire_run_product(db_session, manifest)
    assert product.archived_at is None and project.archived_at is None and source.unlinked_at is None


def test_owned_case_names_match_the_client_recovery_contract(preparation):
    from src.products import evaluation_onboarding_cleanup as server
    from tests.e2e.new_ui import product_recovery as client

    for collection in ("FINANCIAL_CASES", "SOURCE_CASES", "GUIDANCE_CASES"):
        assert getattr(server, collection) == getattr(client, collection)
