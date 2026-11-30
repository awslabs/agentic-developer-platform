"""DevOps discovers current Product repository pins through the mounted API."""

from datetime import timedelta

import httpx
import pytest
from l5_services.models.base import Base as L5Base

from src.auth.dependencies import get_current_user
from src.products.models import ProductSourceBinding
from src.shared.models.base import utcnow
from tests.products.test_i08_api import mutation
from tests.products.test_managed_gitlab_source import managed_source_setup  # noqa: F401

COMMIT = "a" * 40


@pytest.fixture
async def review_repository(managed_source_setup, test_client, test_engine, db_session, source_member, app):  # noqa: F811
    fixture = managed_source_setup
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    app.dependency_overrides[get_current_user] = lambda: source_member.model_copy(update={"token_use": "access"})
    created = await test_client.post(fixture["root"] + "/bindings", json=fixture["selection"], headers=mutation(1, "devops_options_bind_01"))
    assert created.status_code == 201, created.text
    binding_id = created.json()["id"]

    async def provider(request):
        assert request.method == "GET"
        if request.url.path.endswith("/projects/5"):
            return httpx.Response(200, json=fixture["repository"])
        assert request.url.path.endswith("/repository/commits/" + COMMIT)
        return httpx.Response(200, json={"id": COMMIT})

    fixture["state"]["provider_request"] = provider
    pinned = await test_client.patch(
        fixture["root"] + f"/bindings/{binding_id}/revision", json={"source_revision": COMMIT}, headers=mutation(2, "devops_options_pin_001")
    )
    assert pinned.status_code == 200, pinned.text
    selected = await test_client.patch(
        fixture["root"] + "/configuration",
        json={"configuration": {"selected_capabilities": [{"capability": "devops", "ownership_mode": "integrated"}]}},
        headers=mutation(3, "devops_options_select_01"),
    )
    assert selected.status_code == 200, selected.text
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, binding_id))
    fixture.update(
        binding=binding,
        reference={
            "tenant_id": source_member.org_id,
            "project_id": binding.project_id,
            "source_connection_id": fixture["product"].id,
            "record_type": "repository_commit",
            "record_id": binding.native_id,
            "record_revision": COMMIT,
        },
    )
    return fixture


async def test_options_include_new_product_repository_without_legacy_profile_or_capability_toggle(review_repository, test_client):
    fixture = review_repository
    profile = await test_client.get(fixture["root"])
    assert profile.status_code == 200, profile.text
    assert not profile.json()["configuration"].get("basic", {}).get("repositories")
    assert any(item["kind"] == "repository" and item["native_id"] == "5" for item in profile.json()["shared_profile"]["resources"])
    configured = await test_client.put(
        fixture["root"] + "/services/devops/configuration",
        json={"service_id": "devops", "devops": {"space_mode": "create"}, "capabilities": ["investigation"], "enabled": False},
        headers={"Idempotency-Key": "devops_options_draft_01", "If-None-Match": "*"},
    )
    assert configured.status_code == 201, configured.text
    assert configured.json()["settings"]["capabilities"] == ["investigation"]
    assert configured.json()["settings"]["source_refs"] == []
    before = fixture["state"]["exchanges"]
    result = await test_client.get(fixture["root"] + "/services/devops/configuration/options")
    assert result.status_code == 200, result.text
    assert result.json()["sources"] == [fixture["reference"]]
    assert "release_readiness" in result.json()["capabilities"]
    assert result.headers["cache-control"] == "no-store"
    assert fixture["state"]["exchanges"] == before  # The catalog does not re-pin through provider reads.
    current = await test_client.get(fixture["root"] + "/services/devops/configuration")
    assert current.json()["settings"] == configured.json()["settings"]


@pytest.mark.parametrize("fault", ["stale", "unverified", "degraded", "revoked", "unlinked", "unowned", "unpinned", "changed_pin", "wrong_namespace"])
async def test_options_do_not_offer_unusable_or_unowned_repositories(review_repository, test_client, db_session, fault):
    fixture = review_repository
    row = fixture["binding"]
    if fault == "stale":
        row.observed = {**row.observed, "stale_after": (utcnow() - timedelta(seconds=1)).isoformat()}
    elif fault in {"unverified", "degraded", "revoked", "unlinked"}:
        row.status = fault
        if fault == "unlinked":
            row.unlinked_at = utcnow()
    elif fault == "unowned":
        fixture["home"].members = {}
    elif fault == "unpinned":
        row.observed = {**row.observed, "source_revision": "main"}
    elif fault == "changed_pin":
        row.desired = {**row.desired, "source_revision": "b" * 40}
    elif fault == "wrong_namespace":
        row.observed = {**row.observed, "namespace": "other"}
    await db_session.commit()
    result = await test_client.get(fixture["root"] + "/services/devops/configuration/options")
    assert result.status_code == 200, result.text
    assert result.json()["sources"] == []


async def test_options_keep_product_membership_boundary(review_repository, test_client, db_session, source_member):
    from sqlalchemy import delete

    from src.shared.models.organization import TeamMembership

    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    result = await test_client.get(review_repository["root"] + "/services/devops/configuration/options")
    assert result.status_code == 404, result.text
