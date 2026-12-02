# ruff: noqa: F811 -- imported fixtures are injected by name.
"""Catalog retirement refuses live relationships and unrelated configuration."""

from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import ProductOperation, Project
from tests.products.test_evaluation_onboarding_cleanup import assert_retirement, root
from tests.products.test_evaluation_retirement import evaluator as evaluator
from tests.products.test_evaluation_retirement import owned as owned
from tests.products.test_i07_api import mutation_headers


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-catalog_primary"], indirect=True)
@pytest.mark.parametrize("fault", [None, "foreign_actor", "unrelated_configuration", "extra_project_edit"])
async def test_catalog_tracker_retirement_checks_original_scope_and_request(owned, db_session, test_client, monkeypatch, fault):
    manifest, _, other = owned
    connection = SimpleNamespace(
        id="catalog-connection",
        installation_id="17",
        org_id=manifest["tenant_id"],
        provider="github",
        ownership_disputed=False,
        provider_scope_id="27",
    )
    monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=connection))
    selected = await test_client.post(
        root(manifest) + "/bindings",
        json={
            "kind": "repository",
            "provider": "github",
            "namespace": "27",
            "native_id": "35",
            "connection_ref": {"kind": "github_installation", "id": connection.id},
        },
        headers=mutation_headers(1, "catalog_source_select"),
    )
    assert selected.status_code == 201, selected.text
    configuration = {
        "basic": {
            "trackers": [
                {
                    "tenant_id": manifest["tenant_id"],
                    "project_id": manifest["project_id"],
                    "source_connection_id": "adp.profile",
                    "record_type": "tracker",
                    "record_id": connection.id,
                    "record_revision": "1",
                }
            ]
        }
    }
    updated = await test_client.patch(
        root(manifest) + "/configuration", json={"configuration": configuration}, headers=mutation_headers(2, "catalog_tracker_config")
    )
    assert updated.status_code == 200, updated.text
    operation = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"], ProductOperation.operation == "updateProject")
    )
    if fault == "foreign_actor":
        operation.actor_id = "another-person"
    elif fault == "unrelated_configuration":
        project = await db_session.get(Project, (manifest["tenant_id"], manifest["project_id"]))
        project.configuration = {**deepcopy(project.configuration), "financials": {"release_target_date": "2027-01-01"}}
    elif fault == "extra_project_edit":
        updated = await test_client.patch(
            root(manifest) + "/configuration",
            json={"configuration": {"financials": {"release_target_date": "2027-01-01"}}},
            headers=mutation_headers(3, "catalog_unrelated_edit"),
        )
        assert updated.status_code == 200, updated.text
    await db_session.commit()
    if fault:
        with pytest.raises(FixtureOwnershipError):
            await retire_run_product(db_session, manifest)
    else:
        await assert_retirement(db_session, test_client, manifest, other, source_ids=[selected.json()["id"]])


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-catalog_primary"], indirect=True)
async def test_catalog_retirement_refuses_current_membership_and_preserves_closed_history(owned, db_session, test_client, monkeypatch):
    from src.catalog.models import CatalogChange, MembershipVersion
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import User

    manifest, product, other = owned
    monkeypatch.setenv("BG_CATALOG_ENABLED", "true")
    user = await db_session.get(User, manifest["actor_id"])
    user.role = "org_admin"
    membership = await db_session.scalar(
        select(TenantMembership).where(TenantMembership.user_id == manifest["actor_id"], TenantMembership.tenant_id == manifest["tenant_id"])
    )
    if membership is None:
        db_session.add(TenantMembership(user_id=manifest["actor_id"], tenant_id=manifest["tenant_id"], role="org_admin", is_active=True))
    else:
        membership.role = "org_admin"
    await db_session.commit()
    reference = {
        "tenant_id": manifest["tenant_id"],
        "project_id": manifest["project_id"],
        "source_connection_id": "adp.profile",
        "record_type": "product",
        "record_id": manifest["product_id"],
        "record_revision": str(product["revision"]),
    }
    portfolio = await test_client.post(
        "/v1/catalog/portfolios",
        json={"name": "Owned catalog", "lifecycle_status": "active", "owner_ref": {"kind": "user", "id": manifest["actor_id"]}},
        headers={"Idempotency-Key": "catalog_owned_portfolio"},
    )
    assert portfolio.status_code == 201, portfolio.text
    portfolio = portfolio.json()
    path = "/v1/catalog/portfolios/" + portfolio["id"] + "/memberships"
    member = await test_client.post(
        path,
        json={
            "portfolio_ref": {
                **reference,
                "source_connection_id": "adp.catalog",
                "record_type": "portfolio",
                "record_id": portfolio["id"],
                "record_revision": portfolio["revision"],
            },
            "product_ref": reference,
            "source_refs": [reference],
            "valid_from": "2026-01-01T00:00:00Z",
        },
        headers={"Idempotency-Key": "catalog_owned_membership"},
    )
    assert member.status_code == 201, member.text
    with pytest.raises(FixtureOwnershipError, match="links must close"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    member = member.json()
    close = await test_client.patch(
        path + "/" + member["id"],
        json={"valid_to": "2026-02-01T00:00:00Z"},
        headers={"Idempotency-Key": "catalog_close_membership", "If-Match": member["revision"]},
    )
    assert close.status_code == 200, close.text
    await assert_retirement(db_session, test_client, manifest, other)
    versions = (await db_session.scalars(select(MembershipVersion).where(MembershipVersion.relationship_id == member["id"]))).all()
    assert len(versions) == 2
    changes = (await db_session.scalars(select(CatalogChange).where(CatalogChange.record_id == member["id"]))).all()
    assert len(changes) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-catalog_secondary"], indirect=True)
async def test_secondary_catalog_scope_restores_team_before_owned_retirement(owned, db_session, test_client, monkeypatch):
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import Team, TeamMembership, User

    manifest, original, other = owned
    user = await db_session.get(User, manifest["actor_id"])
    user.role = "org_admin"
    membership = await db_session.scalar(
        select(TenantMembership).where(TenantMembership.user_id == manifest["actor_id"], TenantMembership.tenant_id == manifest["tenant_id"])
    )
    if membership is None:
        db_session.add(TenantMembership(user_id=manifest["actor_id"], tenant_id=manifest["tenant_id"], role="org_admin", is_active=True))
    else:
        membership.role = "org_admin"
    await db_session.commit()
    primary = await db_session.get(Team, original["product"]["team_id"])
    private_team = "eval-regression-catalog-private-test"
    db_session.add(Team(id=private_team, org_id=manifest["tenant_id"], department_id=primary.department_id, name=private_team))
    await db_session.flush()
    db_session.add(TeamMembership(org_id=manifest["tenant_id"], team_id=private_team, user_id=manifest["actor_id"], role="member", is_primary=False))
    await db_session.commit()
    unshared = await test_client.patch(root(manifest), json={"team_id": private_team}, headers=mutation_headers(1, "catalog_team_unshare"))
    assert unshared.status_code == 200, unshared.text
    connection = SimpleNamespace(
        id="catalog-connection",
        installation_id="17",
        org_id=manifest["tenant_id"],
        provider="github",
        ownership_disputed=False,
        provider_scope_id="27",
    )
    monkeypatch.setattr("src.products.source_routes.connection_access", AsyncMock(return_value=connection))
    source = await test_client.post(
        root(manifest) + "/bindings",
        json={
            "kind": "repository",
            "provider": "github",
            "namespace": "27",
            "native_id": "35",
            "connection_ref": {"kind": "github_installation", "id": connection.id},
        },
        headers=mutation_headers(2, "catalog_secondary_source"),
    )
    assert source.status_code == 201, source.text
    configuration = {
        "basic": {
            "trackers": [
                {
                    "tenant_id": manifest["tenant_id"],
                    "project_id": manifest["project_id"],
                    "source_connection_id": "adp.profile",
                    "record_type": "tracker",
                    "record_id": connection.id,
                    "record_revision": "1",
                }
            ]
        }
    }
    configured = await test_client.patch(
        root(manifest) + "/configuration", json={"configuration": configuration}, headers=mutation_headers(3, "catalog_secondary_tracker")
    )
    assert configured.status_code == 200, configured.text
    with pytest.raises(FixtureOwnershipError):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    restored = await test_client.patch(
        root(manifest), json={"team_id": original["product"]["team_id"]}, headers=mutation_headers(4, "catalog_secondary_restore")
    )
    assert restored.status_code == 200, restored.text
    unlinked = await test_client.delete(root(manifest) + "/bindings/" + source.json()["id"], headers=mutation_headers(5, "catalog_secondary_unlink"))
    assert unlinked.status_code == 200, unlinked.text
    await assert_retirement(db_session, test_client, manifest, other, source_ids=[source.json()["id"]])
