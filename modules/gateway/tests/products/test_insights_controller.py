"""Controller admission must not confer collector credentials or lease authority."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Request

from src.internal.auth_deps import verify_internal_or_irsa
from src.products.models import ConnectorCell, ConnectorCollectionGrant, ProductOperation
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_collection_jobs import two_sources  # noqa: F401
from tests.products.test_insights_policy import configured_workload


@pytest.mark.asyncio
async def test_controller_admits_and_observes_but_only_collector_can_claim(test_client, db_session, two_sources, app):  # noqa: F811
    policy_path, body, admission, _ = await configured_workload(test_client, db_session, two_sources)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    cell = await db_session.get(ConnectorCell, (two_sources["tenant"], admission["cell_id"]))
    cell.insights_controller_id = "registered-controller"
    cell.routing_revision += 1
    await db_session.commit()
    collector = two_sources["service"]
    controller = collector.model_copy(update={"agent_registry_id": "registered-controller"})
    caller = [controller]

    async def verified(request: Request):
        request.state.token_context = caller[0]

    app.dependency_overrides[verify_internal_or_irsa] = verified
    selected = await test_client.get("/internal/v1/collection-jobs/insights-selections", params={"cell_id": cell.id})
    assert selected.status_code == 200 and len(selected.json()["items"]) == 1, selected.text
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    headers = {"Idempotency-Key": "distinct_controller_run_1234"}
    created = await test_client.post(endpoint, json=admission, headers=headers)
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    assert job.request["consumer"] == collector.agent_registry_id
    assert job.request["insights_controller"] == controller.agent_registry_id
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], job.request["grant_ids"][0]))
    child = await db_session.get(ProductOperation, (two_sources["tenant"], job.request["children"][0]))
    delegation = await db_session.get(CredentialServiceDelegation, child.request["delegation_id"])
    assert grant.consumer == delegation.service_id == collector.agent_registry_id
    replay = await test_client.post(endpoint, json=admission, headers=headers)
    assert replay.status_code == 200 and replay.json()["job_id"] == job.id, replay.text
    path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job.id}"
    assert (await test_client.get(path + "/insights-readback")).status_code == 200
    assert (await test_client.post(path + "/claim", json={"claim_key": "controller_cannot_claim_1234"})).status_code == 404
    assert (await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": cell.id})).status_code == 404

    caller[0] = collector
    assert (await test_client.get(path + "/insights-readback")).status_code == 404
    pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": cell.id})
    assert pickup.status_code == 200 and pickup.json()["job"]["job_id"] == job.id, pickup.text
    claim = await test_client.post(path + "/claim", json={"claim_key": "collector_owns_claim_1234"})
    assert claim.status_code == 200 and len(claim.json()["contexts"]) == 1, claim.text
    caller[0] = controller
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 404
    assert (await test_client.post(path + "/finish", json={**lease, "state": "failed"})).status_code == 404

    # Expired publication must release the scheduler, retaining real collection evidence.
    job.state = "succeeded"
    job.receipt = {"content_digest": "a" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 1}
    job.request = {**job.request, "source_refresh": True, "jira_publication_required": True}
    await db_session.commit()
    assert (await test_client.get(path + "/insights-readback")).json()["state"] == "succeeded"
    deadline = job.expires_at
    job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    expired = await test_client.get(path + "/insights-readback")
    assert expired.status_code == 200, expired.text
    assert expired.json()["state"] == "expired" and expired.json()["collection_state"] == "succeeded"
    assert expired.json()["receipt"] == job.receipt
    assert job.state == "succeeded" and job.expires_at != deadline
    # Already published history remains complete even after its grant expires.
    job.request = {**job.request, "published_version": "b" * 64}
    await db_session.commit()
    assert (await test_client.get(path + "/insights-readback")).json()["state"] == "succeeded"
    job.expires_at = deadline
    await db_session.commit()

    # A foreign service gets neither discovery nor access to an existing job.
    caller[0] = controller.model_copy(update={"agent_registry_id": "foreign-controller"})
    assert (await test_client.get("/internal/v1/collection-jobs/insights-selections", params={"cell_id": cell.id})).status_code == 404
    assert (await test_client.post(endpoint, json=admission, headers=headers)).status_code == 404
    assert (await test_client.get(path + "/insights-readback")).status_code == 404

    # Revocation/rebinding invalidates the old controller even on replay/readback.
    caller[0] = controller
    cell.insights_controller_id = "replacement-controller"
    cell.routing_revision += 1
    await db_session.commit()
    assert (await test_client.post(endpoint, json=admission, headers=headers)).status_code == 404
    assert (await test_client.get(path + "/insights-readback")).status_code == 404
    cell.insights_controller_id = controller.agent_registry_id
    cell.routing_revision += 1
    await db_session.commit()
    assert (await test_client.post(endpoint, json=admission, headers=headers)).status_code == 409
    assert (await test_client.get(path + "/insights-readback")).status_code == 404


@pytest.mark.asyncio
async def test_automatic_renewal_uses_current_source_and_revocation_fence(test_client, db_session, two_sources, app, monkeypatch):  # noqa: F811
    from datetime import UTC, datetime, timedelta

    from src.products.models import ProductInsightsPolicy, ProductSourceBinding

    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    cell = await db_session.get(ConnectorCell, (two_sources["tenant"], admission["cell_id"]))
    cell.insights_controller_id = "registered-controller"
    binding.observed = {**binding.observed, "stale_after": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
    await db_session.commit()
    controller = two_sources["service"].model_copy(update={"agent_registry_id": "registered-controller"})
    caller = [controller]

    async def verified(request: Request):
        request.state.token_context = caller[0]

    app.dependency_overrides[verify_internal_or_irsa] = verified
    path = "/internal/v1/collection-jobs/insights-selections"
    page = await test_client.get(path, params={"cell_id": cell.id})
    assert page.status_code == 200, page.text
    scope = page.json()["items"][0]
    assert scope["feeds"] == []
    renewal = scope["renewals"][0]
    source_id, tenant_id = binding.id, two_sources["tenant"]
    observed = dict(binding.observed)
    calls = []

    async def provider_read(current, connection):
        calls.append(current.id)
        assert current.id == source_id and connection is not None
        return {
            "coverage": "complete",
            "observed": {
                **observed,
                "observed_at": datetime.now(UTC).isoformat(),
                "stale_after": (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
            },
        }

    monkeypatch.setattr("src.products.insights_source_renewal.observe_binding", provider_read)
    endpoint = "/internal/v1/collection-jobs/insights-source-renewal"
    caller[0] = two_sources["service"]
    assert (await test_client.post(endpoint, json=renewal)).status_code == 404
    assert calls == []
    caller[0] = controller
    refreshed = await test_client.post(endpoint, json=renewal)
    assert refreshed.status_code == 200 and refreshed.json()["status"] == "succeeded", refreshed.text
    assert calls == [source_id]
    again = await test_client.post(endpoint, json=renewal)
    assert again.status_code == 200 and calls == [source_id], again.text
    page = await test_client.get(path, params={"cell_id": renewal["cell_id"]})
    assert page.status_code == 200 and len(page.json()["items"][0]["feeds"]) == 1, page.text
    assert "renewals" not in page.json()["items"][0]
    current = await db_session.get(ProductSourceBinding, (tenant_id, source_id), populate_existing=True)
    assert current.generation == renewal["binding_generation"]

    # A new policy revision permits another verification slot. Revoking during
    # its provider read must prevent that old request from refreshing the source.
    policy = await db_session.get(ProductInsightsPolicy, (tenant_id, renewal["product_id"], renewal["project_id"]))
    policy.revision += 1
    current.observed = {**observed, "stale_after": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
    await db_session.commit()
    next_request = {**renewal, "policy_revision": policy.revision}
    before = dict(current.observed)

    async def revoke_during_read(binding, connection):
        result = await provider_read(binding, connection)
        policy.enabled = False
        await db_session.commit()
        return result

    monkeypatch.setattr("src.products.insights_source_renewal.observe_binding", revoke_during_read)
    revoked = await test_client.post(endpoint, json=next_request)
    assert revoked.status_code == 200 and revoked.json()["status"] == "cancelled", revoked.text
    current = await db_session.get(ProductSourceBinding, (tenant_id, source_id), populate_existing=True)
    assert current.observed == before
    assert (await test_client.post(endpoint, json=next_request)).status_code == 404
