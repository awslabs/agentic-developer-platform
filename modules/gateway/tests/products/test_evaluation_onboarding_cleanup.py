# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Real local source/guidance routes retain history and clean only owned scopes."""

from copy import deepcopy
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductChange, ProductOnboardingSession, ProductOperation, ProductSourceBinding, Project
from tests.products.test_evaluation_retirement import evaluator as evaluator
from tests.products.test_evaluation_retirement import owned as owned
from tests.products.test_i07_api import mutation_headers


def root(manifest):
    return f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"


async def assert_retirement(db, client, manifest, other, *, source_ids=()):
    history = {
        change.id: deepcopy(change.snapshot)
        for change in await db.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
    }
    requests = {
        op.id: deepcopy(op.request) for op in await db.scalars(select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"]))
    }
    receipt = await retire_run_product(db, manifest)
    await db.commit()
    assert receipt["fixture_removed"] is True and receipt["source_binding_ids"] == sorted(source_ids)
    assert await retire_run_product(db, manifest) == receipt
    await db.commit()
    for suffix in ("", "/changes", "/revisions/1"):
        assert (await client.get(root(manifest) + suffix)).status_code == 404
    assert (await client.get(root(other))).json() == other
    for identity, snapshot in history.items():
        assert (await db.get(ProductChange, (manifest["tenant_id"], identity))).snapshot == snapshot
    assert {
        op.id: op.request for op in await db.scalars(select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"]))
    } == requests
    for identity in source_ids:
        source = await db.get(ProductSourceBinding, (manifest["tenant_id"], identity), populate_existing=True)
        assert source.status == "unlinked" and source.unlinked_at is not None
    changes = (await db.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))).all()
    assert sum(change.changed_paths == ["/fixture_cleanup"] for change in changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-source_reuse", "-source_status", "-source_recovery", "-guidance_effects", "-guidance_resume"], indirect=True)
async def test_each_new_case_recovers_immediately_after_create(owned, db_session, test_client):
    manifest, _, other = owned
    await assert_retirement(db_session, test_client, manifest, other)


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-source_reuse"], indirect=True)
@pytest.mark.parametrize("stage", ("selected", "verified", "interrupted", "unlinked"))
async def test_source_retirement_preserves_connections_and_fences_reads(
    owned,
    db_session,
    test_client,
    app,
    valid_token_context,
    monkeypatch,
    stage,
):
    from src.shared.models.vault import ChannelTenantMap, UserCredential
    from tests.products.test_i10 import setup_aws

    manifest, _, other = owned
    _, environment, credential, _ = await setup_aws(test_client, db_session, app, valid_token_context, monkeypatch)
    credential_before = {
        key: deepcopy(getattr(credential, key)) for key in ("id", "secret_arn", "scopes", "aws_verified_version_id", "aws_verified_binding")
    }
    connection = await db_session.get(ChannelTenantMap, "run-owned-connection")
    connection_before = (connection.installation_id, connection.org_id, connection.provider_scope_id)
    repository = {
        "kind": "repository",
        "provider": "github",
        "namespace": "27",
        "native_id": "0035",
        "connection_ref": {"kind": "github_installation", "id": connection.id},
    }
    source_ids = []
    for index, selection in enumerate((repository, environment), 1):
        response = await test_client.post(
            root(manifest) + "/bindings", json=selection, headers=mutation_headers(index, "onboarding_select_" + str(index))
        )
        assert response.status_code == 201, response.text
        source_ids.append(response.json()["id"])
    observe = AsyncMock(return_value={"coverage": "complete", "status": "healthy", "observed": {}})
    monkeypatch.setattr("src.products.source_routes.observe_binding", observe)
    if stage == "interrupted":
        # The HTTP request has durably admitted verification before the read
        # fails. Retirement must fence that stored worker with normal unlinking.
        observe.side_effect = ConnectionError("interrupted provider read")
        with pytest.raises(ConnectionError):
            await test_client.post(root(manifest) + "/bindings/" + source_ids[0] + "/verify", headers=mutation_headers(3, "onboarding_verify_001"))
    elif stage in ("verified", "unlinked"):
        verified = await test_client.post(
            root(manifest) + "/bindings/" + source_ids[0] + "/verify", headers=mutation_headers(3, "onboarding_verify_001")
        )
        assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    if stage == "unlinked":
        removed = await test_client.delete(root(manifest) + "/bindings/" + source_ids[0], headers=mutation_headers(3, "onboarding_unlink_001"))
        assert removed.status_code == 200, removed.text
    calls = observe.await_count
    await assert_retirement(db_session, test_client, manifest, other, source_ids=source_ids)
    assert observe.await_count == calls
    if stage == "interrupted":
        operation = await db_session.scalar(
            select(ProductOperation)
            .where(ProductOperation.product_id == manifest["product_id"], ProductOperation.operation == "verifyBinding")
            .execution_options(populate_existing=True)
        )
        assert operation.state == "cancelled" and operation.lease_owner is None and operation.lease_until is None
    credential = await db_session.get(UserCredential, credential.id, populate_existing=True)
    connection = await db_session.get(ChannelTenantMap, connection.id, populate_existing=True)
    assert {key: getattr(credential, key) for key in credential_before} == credential_before
    assert (connection.installation_id, connection.org_id, connection.provider_scope_id) == connection_before


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-guidance_effects"], indirect=True)
@pytest.mark.parametrize("stage", ("started", "proposed", "saved", "failed_model", "unknown_model"))
async def test_model_guidance_cleanup_preserves_proposals_and_refuses_unknown_calls(
    owned,
    db_session,
    test_client,
    monkeypatch,
    stage,
):
    manifest, _, other = owned
    monkeypatch.setenv("BG_PRODUCT_ONBOARDING_MODEL_ID", "fixture-model")
    model = AsyncMock(
        return_value={
            "model": "fixture-model",
            "content": [{"type": "text", "text": '{"proposals":[{"product":{"purpose":"An unaccepted suggestion"}}]}'}],
        }
    )
    monkeypatch.setattr("src.product_onboarding.routes.metered_model_call", model)
    started = await test_client.post(root(manifest) + "/onboarding-sessions", json={}, headers=mutation_headers(1, "onboarding_start_001"))
    assert started.status_code == 201, started.text
    session_id = started.json()["id"]
    session_path = root(manifest) + "/onboarding-sessions/" + session_id
    if stage != "started":
        if stage == "failed_model":
            model.side_effect = ValueError("invalid structured result")
        elif stage == "unknown_model":
            model.side_effect = TimeoutError("provider outcome is unknown")
        guided = await test_client.post(
            session_path + "/guidance", json={"mode": "model", "message": "What is missing?"}, headers=mutation_headers(1, "onboarding_model_001")
        )
        assert guided.status_code == 200, guided.text
    if stage == "saved":
        saved = await test_client.put(
            session_path + "/steps/information",
            json={"action": "save", "product": {"purpose": "Confirmed by direct edit"}},
            headers=mutation_headers(1, "onboarding_information_001"),
        )
        assert saved.status_code == 200, saved.text
    session = await db_session.get(ProductOnboardingSession, (manifest["tenant_id"], session_id))
    proposals = deepcopy(session.proposals)
    calls = model.await_count
    if stage == "unknown_model":
        with pytest.raises(FixtureOwnershipError, match="unfinished"):
            await retire_run_product(db_session, manifest)
        product = await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))
        assert product.archived_at is None and session.state == "open"
    else:
        await assert_retirement(db_session, test_client, manifest, other)
        assert session.state == "cancelled" and session.proposals == proposals
    assert model.await_count == calls


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-guidance_resume"], indirect=True)
@pytest.mark.parametrize("unlinked", (False, True))
async def test_source_guidance_retires_before_and_after_revocation(owned, db_session, test_client, monkeypatch, unlinked):
    from types import SimpleNamespace

    from src.product_onboarding.financial_documents import FinancialDocument
    from tests.products.test_financial_documents import DOCUMENT

    manifest, _, other = owned
    connection = SimpleNamespace(
        id="document-connection",
        installation_id="17",
        org_id=manifest["tenant_id"],
        provider="github",
        ownership_disputed=False,
        provider_scope_id="27",
    )
    monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=connection))
    reader = AsyncMock(return_value=(FinancialDocument.model_validate(DOCUMENT), "c" * 40))
    monkeypatch.setattr("src.product_onboarding.financial_documents.read_document", reader)
    selected = await test_client.post(
        root(manifest) + "/bindings",
        json={
            "kind": "document",
            "provider": "github",
            "namespace": "27",
            "native_id": "0035:plans/financials.json",
            "connection_ref": {"kind": "github_installation", "id": connection.id},
        },
        headers=mutation_headers(1, "guidance_document_select"),
    )
    assert selected.status_code == 201, selected.text
    started = await test_client.post(root(manifest) + "/onboarding-sessions", json={}, headers=mutation_headers(2, "guidance_resume_start"))
    assert started.status_code == 201, started.text
    session_id = started.json()["id"]
    imported = await test_client.post(
        root(manifest) + "/onboarding-sessions/" + session_id + "/guidance",
        json={"mode": "financial", "message": "Import the connected document"},
        headers=mutation_headers(2, "guidance_resume_import"),
    )
    assert imported.status_code == 200 and imported.json()["proposals"], imported.text
    if unlinked:
        revoked = await test_client.delete(
            root(manifest) + "/bindings/" + selected.json()["id"], headers=mutation_headers(2, "guidance_resume_revoke")
        )
        assert revoked.status_code == 200, revoked.text
    session = await db_session.get(ProductOnboardingSession, (manifest["tenant_id"], session_id))
    proposals = deepcopy(session.proposals)
    await assert_retirement(db_session, test_client, manifest, other, source_ids=[selected.json()["id"]])
    assert session.state == "cancelled" and session.proposals == proposals
    reader.assert_awaited_once()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-source_recovery"], indirect=True)
@pytest.mark.parametrize(
    "fault",
    (
        None,
        "foreign_actor",
        "unknown_operation",
        "changed_selection",
        "unrecorded_purpose",
        "execution_budget",
        "wrong_generation",
    ),
)
async def test_source_recovery_requires_original_ownership_and_no_execution(owned, db_session, test_client, monkeypatch, fault):
    from src.shared.models.vault import ChannelTenantMap

    manifest, _, other = owned
    connection = ChannelTenantMap(
        org_id=manifest["tenant_id"],
        id="retirement-connection",
        provider="github",
        provider_scope_id="27",
        installation_id="17",
        ownership_disputed=False,
    )
    db_session.add(connection)
    await db_session.commit()
    source_ids = []
    for index, native_id in enumerate(("35", "36"), 1):
        selected = await test_client.post(
            root(manifest) + "/bindings",
            json={
                "kind": "repository",
                "provider": "github",
                "namespace": "27",
                "native_id": native_id,
                "connection_ref": {"kind": "github_installation", "id": connection.id},
            },
            headers=mutation_headers(index, "recovery_source_" + native_id),
        )
        assert selected.status_code == 201, selected.text
        source_ids.append(selected.json()["id"])
    monkeypatch.setattr(
        "src.products.source_routes.observe_binding", AsyncMock(return_value={"coverage": "complete", "status": "healthy", "observed": {}})
    )
    verified = await test_client.post(
        root(manifest) + "/bindings/" + source_ids[0] + "/verify", headers=mutation_headers(3, "recovery_verification_001")
    )
    assert verified.status_code == 202, verified.text
    product = await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))
    project = await db_session.get(Project, (manifest["tenant_id"], manifest["project_id"]))
    operation = await db_session.get(ProductOperation, (manifest["tenant_id"], verified.json()["operation_id"]))
    if fault == "foreign_actor":
        operation.actor_id = "another-actor"
    elif fault == "unknown_operation":
        operation.operation = "createRepository"
    elif fault == "wrong_generation":
        operation.binding_generation += 1
    elif fault == "changed_selection":
        source = await db_session.get(ProductSourceBinding, (manifest["tenant_id"], source_ids[0]))
        source.desired = {**source.desired, "native_id": "another-repository"}
    elif fault == "unrecorded_purpose":
        product.purpose = "Unrecorded change"
    elif fault == "execution_budget":
        project.budget_meter_initialized = True
    await db_session.commit()
    if fault:
        with pytest.raises(FixtureOwnershipError):
            await retire_run_product(db_session, manifest)
        assert product.archived_at is None and project.archived_at is None
        for identity in source_ids:
            assert (await db_session.get(ProductSourceBinding, (manifest["tenant_id"], identity))).unlinked_at is None
    else:
        await assert_retirement(db_session, test_client, manifest, other, source_ids=source_ids)
