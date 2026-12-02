"""SCN-CONT-01/02/03: Product policy is durable, scoped, and revisioned."""

import json
from datetime import UTC, datetime, timedelta

import pytest
from fastapi import Request
from sqlalchemy import func, select

from src.internal.auth_deps import verify_internal_or_irsa
from src.products.models import (
    ConnectorCollectionGrant,
    ConnectorOperationContext,
    Product,
    ProductInsightsPolicy,
    ProductOperation,
    ProductSourceBinding,
)
from src.shared.models.vault import CredentialServiceDelegation, UserCredential
from tests.products.test_collection_jobs import two_sources  # noqa: F401
from tests.products.test_connector_grants import make_native_collection_selection, make_registered_selection
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401


@pytest.mark.asyncio
async def test_ci_02_feed_cursor_is_bound_to_mode_and_generation(test_client, db_session, two_sources):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    mode = "backlog.issue_snapshot.v1"
    body["feeds"] = [{**body["feeds"][0], "mode": mode}]
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    cursor = {"kind": "issue", "page": 2, "feed_mode": mode, "feed_generation": binding.generation}
    for index, changed in enumerate(({**cursor, "feed_mode": "pipeline.runs.v1"}, {**cursor, "feed_generation": binding.generation + 1})):
        denied = await test_client.post(
            endpoint,
            json={**admission, "mode": mode, "continuation_cursor": json.dumps(changed)},
            headers={"Idempotency-Key": f"invalid_feed_cursor_{index}_1234"},
        )
        assert denied.status_code == 409 and denied.json()["detail"]["code"] == "stale_feed_cursor", denied.text
    admitted = await test_client.post(
        endpoint,
        json={**admission, "mode": mode, "continuation_cursor": json.dumps(cursor)},
        headers={"Idempotency-Key": "authorized_feed_cursor_1234"},
    )
    assert admitted.status_code == 201, admitted.text
    job_path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{admitted.json()['job_id']}"
    claimed = await test_client.post(job_path + "/claim", json={"claim_key": "authorized_feed_claim_1234"})
    assert claimed.status_code == 200, claimed.text
    assert (claimed.json()["feed_mode"], claimed.json()["feed_generation"]) == (mode, binding.generation)
    lease = {key: claimed.json()[key] for key in ("attempt_id", "lease_fence")}
    next_cursor = json.dumps({**cursor, "page": 3, "until": claimed.json()["window_end"]})
    finished = await test_client.post(
        job_path + "/finish",
        json={
            **lease,
            "state": "succeeded",
            "content_digest": "a" * 64,
            "batch_id": "12345678-1234-1234-1234-123456789abc",
            "items": 1,
            "continuation_cursor": next_cursor,
        },
    )
    assert finished.status_code == 200, finished.text
    recovered = await test_client.post(job_path + "/receipt", json={"claim_key": "authorized_feed_claim_1234"})
    assert recovered.status_code == 200, recovered.text
    assert (recovered.json()["feed_mode"], recovered.json()["feed_generation"]) == (mode, binding.generation)
    readback = await test_client.get(job_path + "/insights-readback")
    assert readback.status_code == 200, readback.text
    assert readback.json()["backfill"]["next_cursor"] == next_cursor
    assert readback.json()["backfill"]["binding_generation"] == binding.generation


@pytest.mark.asyncio
async def test_ci_01_01_policy_defaults_off_and_persists_supported_source(test_client, db_session, source_member):
    selection = await make_registered_selection(test_client, db_session, source_member)
    path = selection["path"].replace("collection-grants", "insights-policy")
    initial = await test_client.get(path)
    assert initial.status_code == 200, initial.text
    assert initial.json()["enabled"] is False
    assert initial.json()["revision"] == 0
    assert initial.json()["interval_seconds"] == 600
    assert initial.json()["feeds"] == []
    assert await db_session.scalar(select(func.count()).select_from(ProductInsightsPolicy)) == 0

    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, selection["body"]["binding_id"]))
    binding.provider, binding.kind = "jira", "tracker"
    credential = await db_session.get(UserCredential, binding.credential_id)
    credential.provider, credential.service = "jira", "jira"
    await db_session.commit()
    feed = {"feed": "jira", "binding_id": binding.id, "binding_generation": binding.generation}
    saved = await test_client.put(path, json={"expected_revision": 0, "enabled": True, "feeds": [feed], "interval_seconds": 300})
    assert saved.status_code == 200, saved.text
    assert saved.json()["revision"] == 1
    assert saved.json()["enabled"] is True
    assert saved.json()["feeds"] == [feed]
    assert saved.json()["setup_gaps"] == []
    assert (await test_client.get(path)).json()["feeds"] == [feed]
    assert (await db_session.get(ProductInsightsPolicy, (source_member.org_id, saved.json()["product_id"], selection["project_id"]))).feeds == [feed]

    binding.status = "revoked"
    await db_session.commit()
    assert (await test_client.get(path)).json()["setup_gaps"] == [{"binding_id": binding.id, "reason": "source_not_ready"}]
    binding.status = "healthy"
    binding.generation += 1
    await db_session.commit()
    assert (await test_client.get(path)).json()["setup_gaps"] == [{"binding_id": binding.id, "reason": "source_changed"}]
    binding.generation -= 1
    credential.provider, credential.service = "document", "document"
    await db_session.commit()
    assert (await test_client.get(path)).json()["setup_gaps"] == [{"binding_id": binding.id, "reason": "credential_or_scope_unavailable"}]


@pytest.mark.asyncio
async def test_ci_01_03_revision_conflicts_are_explicit_and_durable(test_client, db_session, source_member):
    selection = await make_registered_selection(test_client, db_session, source_member)
    path = selection["path"].replace("collection-grants", "insights-policy")
    first = {"expected_revision": 0, "enabled": True, "feeds": [], "interval_seconds": 600}
    assert (await test_client.put(path, json=first)).status_code == 200
    replay = await test_client.put(path, json=first)
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "stale_insights_policy"
    assert (await test_client.get(path)).json()["revision"] == 1
    saved = await test_client.put(path, json={**first, "expected_revision": 1, "enabled": False})
    assert saved.status_code == 200 and saved.json()["revision"] == 2
    assert saved.json()["enabled"] is False
    assert (await test_client.put(path, json={**first, "expected_revision": 1})).status_code == 409
    assert await db_session.scalar(select(func.count()).select_from(ProductInsightsPolicy)) == 1
    assert (await test_client.get(path)).json()["revision"] == 2


@pytest.mark.asyncio
async def test_ci_01_02_policy_rejects_unsupported_foreign_and_changed_sources(test_client, db_session, source_member):
    selection = await make_registered_selection(test_client, db_session, source_member)
    path = selection["path"].replace("collection-grants", "insights-policy")
    foreign = await make_registered_selection(test_client, db_session, source_member, suffix="-foreign")
    body = {"expected_revision": 0, "enabled": True, "feeds": [], "interval_seconds": 600}
    foreign_feed = {"feed": "jira", "binding_id": foreign["body"]["binding_id"], "binding_generation": 1}
    denied = await test_client.put(path, json={**body, "feeds": [foreign_feed]})
    assert denied.status_code == 422 and denied.json()["detail"]["code"] == "invalid_source_selection"
    bad_feed = await test_client.put(path, json={**body, "feeds": [{**foreign_feed, "feed": "sonarqube"}]})
    assert bad_feed.status_code == 422
    own_feed = {**foreign_feed, "binding_id": selection["body"]["binding_id"]}
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, own_feed["binding_id"]))
    binding.provider, binding.kind = "jira", "tracker"
    await db_session.commit()
    changed = await test_client.put(path, json={**body, "feeds": [{**own_feed, "binding_generation": 2}]})
    assert changed.status_code == 409 and changed.json()["detail"]["code"] == "source_changed"
    assert (await test_client.get(path)).json()["revision"] == 0
    assert await db_session.scalar(select(func.count()).select_from(ProductInsightsPolicy)) == 0


async def configured_workload(test_client, db_session, selected):
    grant = await db_session.get(ConnectorCollectionGrant, (selected["tenant"], selected["body"]["grant_ids"][0]))
    binding = await db_session.get(ProductSourceBinding, (selected["tenant"], grant.binding_id))
    policy_path = selected["path"].replace("collection-jobs", "insights-policy")
    feed = {"feed": binding.provider, "binding_id": binding.id, "binding_generation": binding.generation}
    body = {"expected_revision": 0, "enabled": True, "feeds": [feed], "interval_seconds": 600}
    admission = {
        "product_id": selected["path"].split("/")[3],
        "project_id": binding.project_id,
        "binding_id": binding.id,
        "binding_generation": binding.generation,
        "cell_id": grant.cell_id,
        "cutoff": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    return policy_path, body, admission, binding


async def job_count(db_session):
    return await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))


@pytest.mark.asyncio
async def test_ci_02_versioned_feeds_on_one_binding_are_independent_and_reauthorized(test_client, db_session, two_sources):  # noqa: F811
    policy_path, body, admission, _ = await configured_workload(test_client, db_session, two_sources)
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][1]))
    binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
    selection = {"feed": "github", "binding_id": binding.id, "binding_generation": binding.generation}
    story = {**selection, "mode": "repository.story_history.v1"}
    pipeline = {**selection, "mode": "pipeline.runs.v1"}
    deployments = {**selection, "mode": "repository.deployments.v1"}
    body["feeds"] = [story, pipeline, deployments]
    saved = await test_client.put(policy_path, json=body)
    assert saved.status_code == 200, saved.text
    assert saved.json()["feeds"] == [story, pipeline, deployments]
    assert saved.json()["setup_gaps"] == []
    duplicate = await test_client.put(policy_path, json={**body, "expected_revision": 1, "feeds": [story, story]})
    assert duplicate.status_code == 422
    wrong_provider = await test_client.put(policy_path, json={**body, "expected_revision": 1, "feeds": [{**story, "feed": "jira"}]})
    assert wrong_provider.status_code == 422

    endpoint = "/internal/v1/collection-jobs/insights-admission"
    admission.update(binding_id=binding.id, binding_generation=binding.generation, cell_id=grant.cell_id)
    created = []
    for mode in (story["mode"], pipeline["mode"], deployments["mode"]):
        response = await test_client.post(
            endpoint, json={**admission, "mode": mode}, headers={"Idempotency-Key": f"continuous_mode_{mode.replace('.', '_')}_1234"}
        )
        assert response.status_code == 201, response.text
        job = await db_session.get(ProductOperation, (two_sources["tenant"], response.json()["job_id"]))
        assert job.request["insights_sources"] == [{**selection, "mode": mode}]
        assert job.request["story_history"] is (mode == story["mode"])
        created.append(response.json()["job_id"])
    assert len(set(created)) == 3
    denied = await test_client.post(
        endpoint, json={**admission, "mode": "backlog.issue_snapshot.v1"}, headers={"Idempotency-Key": "continuous_wrong_mode_1234"}
    )
    assert denied.status_code == 409
    stale = await test_client.post(
        endpoint,
        json={**admission, "binding_generation": binding.generation + 1, "mode": story["mode"]},
        headers={"Idempotency-Key": "continuous_stale_mode_1234"},
    )
    assert stale.status_code == 409
    assert await job_count(db_session) == 3
    duplicate = await test_client.post(
        endpoint, json={**admission, "mode": story["mode"]}, headers={"Idempotency-Key": "continuous_duplicate_story_1234"}
    )
    assert duplicate.status_code == 409 and duplicate.json()["detail"]["code"] == "collection_already_active"
    binding.generation += 1
    await db_session.commit()
    revoked = await test_client.post(
        f"/internal/v1/collection-jobs/{two_sources['tenant']}/{created[0]}/claim",
        json={"claim_key": "continuous_revoked_mode_1234"},
    )
    assert revoked.status_code in (404, 409)


@pytest.mark.asyncio
async def test_ci_02_service_discovers_current_owned_feeds_and_denies_stale_readback(test_client, db_session, two_sources, app):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    feed = {"feed": binding.provider, "binding_id": binding.id, "binding_generation": binding.generation, "mode": "backlog.issue_snapshot.v1"}
    body["feeds"] = [feed]
    path = "/internal/v1/collection-jobs/insights-selections"
    params = {"cell_id": admission["cell_id"]}
    assert (await test_client.get(path, params=params)).json() == {"items": [], "next_cursor": None}
    saved = await test_client.put(policy_path, json=body)
    assert saved.status_code == 200, saved.text
    discovered = await test_client.get(path, params=params)
    assert discovered.status_code == 200, discovered.text
    assert discovered.headers["Cache-Control"] == "no-store"
    assert discovered.json()["next_cursor"] is None
    (scope,) = discovered.json()["items"]
    assert scope["generation"] == "1" and scope["product_id"] == admission["product_id"]
    assert scope["feeds"] == [{"source_id": binding.id, "grant_id": binding.id, "feed": feed["mode"], "binding_generation": binding.generation}]
    assert scope["native_delegations"] == {}
    product = await db_session.get(Product, (two_sources["tenant"], admission["product_id"]))
    native = CredentialServiceDelegation(
        tenant_id=two_sources["tenant"],
        credential_id=two_sources["credential"].id,
        service_id=two_sources["service"].agent_registry_id,
        product_id=admission["product_id"],
        project_id=admission["project_id"],
        created_by=product.owner_user_id,
        operations=["product:read"],
        sources=["adp.delivery", "adp.usage"],
        capabilities=[],
        visibility="restricted",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    db_session.add(native)
    await db_session.commit()
    current = await test_client.get(path, params=params)
    assert current.status_code == 200, current.text
    assert current.json()["items"][0]["native_delegations"] == {"adp.delivery": native.id, "adp.usage": native.id}
    native.revoked_at = datetime.now(UTC)
    await db_session.commit()
    assert (await test_client.get(path, params=params)).json()["items"][0]["native_delegations"] == {}
    created = await test_client.post(
        "/internal/v1/collection-jobs/insights-admission",
        json={**admission, "mode": feed["mode"]},
        headers={"Idempotency-Key": "continuous_discovery_job_1234"},
    )
    assert created.status_code == 201, created.text
    changed_cursor = await test_client.post(
        "/internal/v1/collection-jobs/insights-admission",
        json={**admission, "mode": feed["mode"], "continuation_cursor": "changed-checkpoint"},
        headers={"Idempotency-Key": "continuous_discovery_job_1234"},
    )
    assert changed_cursor.status_code == 409 and changed_cursor.json()["detail"]["code"] == "idempotency_conflict"
    readback = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{created.json()['job_id']}/insights-readback"
    visible = await test_client.get(readback)
    assert visible.status_code == 200 and visible.json()["state"] == "pending"
    original_verifier = app.dependency_overrides[verify_internal_or_irsa]

    async def foreign_worker(request: Request):
        request.state.token_context = two_sources["service"].model_copy(update={"agent_registry_id": "foreign-worker"})

    app.dependency_overrides[verify_internal_or_irsa] = foreign_worker
    assert (await test_client.get(path, params=params)).status_code == 404
    assert (await test_client.get(readback)).status_code == 404
    app.dependency_overrides[verify_internal_or_irsa] = original_verifier
    binding.generation += 1
    await db_session.commit()
    assert (await test_client.get(path, params=params)).json() == {"items": [], "next_cursor": None}
    denied = await test_client.get(readback)
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "stale_insights_policy"
    native.revoked_at = None
    await db_session.commit()
    native_only = await test_client.put(policy_path, json={**body, "expected_revision": 1, "feeds": []})
    assert native_only.status_code == 200, native_only.text
    selected = await test_client.get(path, params=params)
    assert selected.status_code == 200, selected.text
    assert selected.json()["items"][0]["feeds"] == []
    assert selected.json()["items"][0]["native_delegations"] == {"adp.delivery": native.id, "adp.usage": native.id}
    native.revoked_at = datetime.now(UTC)
    await db_session.commit()
    assert (await test_client.get(path, params=params)).json() == {"items": [], "next_cursor": None}


@pytest.mark.asyncio
async def test_ci_02_legacy_jira_selection_remains_collectable(test_client, db_session, two_sources):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    source = await test_client.get("/internal/v1/collection-jobs/insights-selections", params={"cell_id": admission["cell_id"]})
    assert source.status_code == 200, source.text
    assert source.json()["items"][0]["feeds"][0]["feed"] == "backlog.issue_snapshot.v1"
    admitted = await test_client.post(
        "/internal/v1/collection-jobs/insights-admission",
        json={**admission, "mode": "backlog.issue_snapshot.v1"},
        headers={"Idempotency-Key": "continuous_legacy_jira_1234"},
    )
    assert admitted.status_code == 201, admitted.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], admitted.json()["job_id"]))
    assert job.request["insights_sources"] == [{**body["feeds"][0], "mode": "backlog.issue_snapshot.v1"}]
    assert job.request["jira_publication_required"] is True
    assert job.request["pipeline_publication_required"] is False
    claim_path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job.id}"
    claim = await test_client.post(claim_path + "/claim", json={"claim_key": "jira_snapshot_claim_1234"})
    assert claim.status_code == 200, claim.text
    finished = await test_client.post(
        claim_path + "/finish",
        json={
            **{field: claim.json()[field] for field in ("attempt_id", "lease_fence")},
            "state": "succeeded",
            "content_digest": "a" * 64,
            "batch_id": "12345678-1234-1234-1234-123456789abc",
            "items": 2,
        },
    )
    assert finished.status_code == 200, finished.text
    receipt = await test_client.post(claim_path + "/receipt", json={"claim_key": "jira_snapshot_claim_1234"})
    assert receipt.status_code == 200, receipt.text
    assert receipt.json()["publication_required"] is True
    changed = await test_client.put(
        policy_path, json={**body, "expected_revision": 1, "feeds": [body["feeds"][0], {**body["feeds"][0], "mode": "backlog.issue_snapshot.v1"}]}
    )
    assert changed.status_code == 422
    readback = await test_client.get(f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job.id}/insights-readback")
    assert readback.status_code == 200, readback.text


@pytest.mark.asyncio
async def test_ci_01_01_renewed_workload_creates_one_bounded_job(test_client, db_session, two_sources, app):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    headers = {"Idempotency-Key": "continuous_fixture_run_1234"}
    initial_grants = await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant))
    initial_jobs = await job_count(db_session)
    disabled = await test_client.post(endpoint, json=admission, headers=headers)
    assert disabled.status_code == 404
    assert await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)) == initial_grants
    assert (await test_client.put(policy_path, json=body)).status_code == 200

    created = await test_client.post(endpoint, json=admission, headers=headers)
    assert created.status_code == 201, created.text
    assert await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)) == initial_grants + 1
    assert await job_count(db_session) == initial_jobs + 1
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    assert job.request["insights_admission"]["binding_id"] == binding.id
    assert job.request["page_limit"] == 5 and job.request["page_size"] == 100

    async def renewed_token(request: Request):
        request.state.token_context = two_sources["service"].model_copy()

    app.dependency_overrides[verify_internal_or_irsa] = renewed_token
    replay = await test_client.post(endpoint, json=admission, headers=headers)
    assert replay.status_code == 200 and replay.json()["job_id"] == created.json()["job_id"], replay.text
    assert await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)) == initial_grants + 1
    assert await job_count(db_session) == initial_jobs + 1
    job_path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{created.json()['job_id']}"
    claim = await test_client.post(job_path + "/claim", json={"claim_key": "renewed_workload_claim_1234"})
    assert claim.status_code == 200, claim.text
    assert len(claim.json()["contexts"]) == 1
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    assert (await test_client.post(job_path + "/renew", json=lease)).status_code == 200


@pytest.mark.asyncio
async def test_ci_01_02_workload_denies_foreign_stale_and_unselected_source(test_client, db_session, two_sources, app):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    headers = {"Idempotency-Key": "continuous_fixture_denied_12"}
    initial_grants = await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant))
    initial_jobs = await job_count(db_session)
    foreign = await test_client.post(endpoint, json={**admission, "product_id": "other-product"}, headers=headers)
    assert foreign.status_code == 404
    original_verifier = app.dependency_overrides[verify_internal_or_irsa]

    async def foreign_worker(request: Request):
        request.state.token_context = two_sources["service"].model_copy(update={"agent_registry_id": "other-product-worker"})

    app.dependency_overrides[verify_internal_or_irsa] = foreign_worker
    denied_worker = await test_client.post(endpoint, json=admission, headers=headers)
    assert denied_worker.status_code == 404
    app.dependency_overrides[verify_internal_or_irsa] = original_verifier
    stale = await test_client.post(endpoint, json={**admission, "binding_generation": binding.generation + 1}, headers=headers)
    assert stale.status_code == 409 and stale.json()["detail"]["code"] == "stale_insights_policy"
    other = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][1]))
    unselected = await test_client.post(endpoint, json={**admission, "binding_id": other.binding_id}, headers=headers)
    assert unselected.status_code == 409
    assert await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)) == initial_grants
    assert await job_count(db_session) == initial_jobs


@pytest.mark.asyncio
async def test_ci_01_03_policy_revocation_denies_replay_and_pickup(test_client, db_session, two_sources):  # noqa: F811
    policy_path, body, admission, _ = await configured_workload(test_client, db_session, two_sources)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    headers = {"Idempotency-Key": "continuous_fixture_replay_123"}
    created = await test_client.post(endpoint, json=admission, headers=headers)
    assert created.status_code == 201, created.text
    job_path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{created.json()['job_id']}"
    claim = await test_client.post(job_path + "/claim", json={"claim_key": "revocation_claim_fixture_12"})
    assert claim.status_code == 200, claim.text
    before = await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant))
    revoked = await test_client.put(policy_path, json={**body, "expected_revision": 1, "enabled": False})
    assert revoked.status_code == 200 and revoked.json()["revision"] == 2
    denied = await test_client.post(endpoint, json=admission, headers=headers)
    assert denied.status_code == 404
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    renewal = await test_client.post(job_path + "/renew", json=lease)
    assert renewal.status_code == 409 and renewal.json()["detail"]["code"] == "stale_insights_policy"
    context = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim.json()["contexts"][0])
    assert context.status_code == 409
    assert (await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": admission["cell_id"]})).json() == {"job": None}
    assert await db_session.scalar(select(func.count()).select_from(ConnectorCollectionGrant)) == before


@pytest.mark.asyncio
@pytest.mark.usefixtures("two_sources")
@pytest.mark.parametrize("claimed", [False, True], ids=["pending", "running"])
@pytest.mark.parametrize("expired", [False, True], ids=["unexpired", "expired"])
@pytest.mark.parametrize("policy_change", ["interval", "disable"])
async def test_ci_01_03_pickup_retires_stale_policy_work(test_client, db_session, request, monkeypatch, claimed, expired, policy_change):
    selected = request.getfixturevalue("two_sources")
    policy_path, body, admission, _ = await configured_workload(test_client, db_session, selected)
    now = datetime.now(UTC)
    monkeypatch.setattr("src.products.collection_jobs.utcnow", lambda: now)
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    endpoint = "/internal/v1/collection-jobs/insights-admission"
    created = await test_client.post(endpoint, json=admission, headers={"Idempotency-Key": "stale_policy_pickup_old_1234"})
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    job_path = f"/internal/v1/collection-jobs/{selected['tenant']}/{job_id}"
    if claimed:
        claim = await test_client.post(job_path + "/claim", json={"claim_key": "stale_policy_pickup_claim_1234"})
        assert claim.status_code == 200, claim.text
        context = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim.json()["contexts"][0])
        assert context.status_code == 201, context.text

    job = await db_session.get(ProductOperation, (selected["tenant"], job_id))
    job.created_at = now - timedelta(minutes=5)
    if expired:
        job.expires_at = now - timedelta(seconds=1)
    if claimed:
        job.lease_until = now - timedelta(seconds=1)
    await db_session.commit()
    changed = await test_client.put(
        policy_path, json={**body, "expected_revision": 1, "enabled": policy_change != "disable", "interval_seconds": 300}
    )
    assert changed.status_code == 200 and changed.json()["revision"] == 2

    if expired:
        if policy_change == "disable":
            assert (await test_client.put(policy_path, json={**body, "expected_revision": 2})).status_code == 200
        next_job = await test_client.post(endpoint, json=admission, headers={"Idempotency-Key": "stale_policy_pickup_next_1234"})
        assert next_job.status_code == 201, next_job.text

    pickup_path = "/internal/v1/collection-jobs/pickup"
    pickup_body = {"cell_id": admission["cell_id"]}
    retired = await test_client.post(pickup_path, json=pickup_body)
    assert retired.status_code == 200 and retired.json() == {"job": None}
    assert retired.headers["Cache-Control"] == "no-store"
    await db_session.refresh(job)
    assert job.state == ("expired" if expired else "failed")
    assert job.completed_at is not None
    for child_id in job.request["children"]:
        child = await db_session.get(ProductOperation, (selected["tenant"], child_id), populate_existing=True)
        assert child.state == job.state
        delegation = await db_session.get(CredentialServiceDelegation, child.request["delegation_id"], populate_existing=True)
        assert delegation.revoked_at is not None
        contexts = (await db_session.scalars(select(ConnectorOperationContext).where(ConnectorOperationContext.operation_id == child_id))).all()
        assert len(contexts) == int(claimed)
        assert all(context.revoked_at is not None for context in contexts)

    if not expired:
        if policy_change == "disable":
            assert (await test_client.put(policy_path, json={**body, "expected_revision": 2})).status_code == 200
        next_job = await test_client.post(endpoint, json=admission, headers={"Idempotency-Key": "stale_policy_pickup_next_1234"})
        assert next_job.status_code == 201, next_job.text
    pickup = await test_client.post(pickup_path, json=pickup_body)
    assert pickup.status_code == 200
    assert pickup.json() == {"job": {"job_id": next_job.json()["job_id"], "tenant_id": selected["tenant"]}}
    next_path = f"/internal/v1/collection-jobs/{selected['tenant']}/{next_job.json()['job_id']}"
    next_claim = await test_client.post(next_path + "/claim", json={"claim_key": "stale_policy_pickup_next_claim"})
    assert next_claim.status_code == 200, next_claim.text


@pytest.mark.asyncio
async def test_ci_01_01_managed_gitlab_admission_reuses_current_home(test_client, db_session, source_member, managed_gitlab_source, app, monkeypatch):  # noqa: F811
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    binding, product, _, _, _ = await make_native_collection_selection(db_session, source_member, managed_gitlab_source)
    policy_path = f"{managed_gitlab_source['root']}/insights-policy"
    feed = {"feed": "gitlab", "binding_id": binding.id, "binding_generation": binding.generation}
    saved = await test_client.put(policy_path, json={"expected_revision": 0, "enabled": True, "feeds": [feed], "interval_seconds": 600})
    assert saved.status_code == 200, saved.text
    service = source_member.model_copy(
        update={
            "user_id": "iam-agent:native-collector",
            "agent_registry_id": "native-collector",
            "org_id": "platform-service",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
        }
    )

    async def verified(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = verified
    body = {
        "product_id": product.id,
        "project_id": binding.project_id,
        "binding_id": binding.id,
        "binding_generation": binding.generation,
        "cell_id": "native-collection-cell",
        "cutoff": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
    }
    created = await test_client.post(
        "/internal/v1/collection-jobs/insights-admission", json=body, headers={"Idempotency-Key": "managed_gitlab_workload_1234"}
    )
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (source_member.org_id, created.json()["job_id"]))
    grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, job.request["grant_ids"][0]))
    assert grant.source_selections[0]["source_connection_id"] == product.id
    assert job.request["insights_admission"]["policy_revision"] == saved.json()["revision"]


@pytest.mark.asyncio
async def test_scheduled_feed_can_export_without_a_manual_expiring_grant(test_client, db_session, two_sources):  # noqa: F811
    policy_path, body, admission, binding = await configured_workload(test_client, db_session, two_sources)
    mode = "backlog.issue_snapshot.v1"
    body["feeds"] = [{**body["feeds"][0], "mode": mode}]
    assert (await test_client.put(policy_path, json=body)).status_code == 200
    admitted = await test_client.post(
        "/internal/v1/collection-jobs/insights-admission",
        json={**admission, "mode": mode},
        headers={"Idempotency-Key": "scheduled_export_authority_1234"},
    )
    assert admitted.status_code == 201, admitted.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], admitted.json()["job_id"]))
    collection = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], job.request["grant_ids"][0]))
    exports = (
        await db_session.scalars(
            select(ConnectorCollectionGrant).where(
                ConnectorCollectionGrant.binding_id == binding.id,
                ConnectorCollectionGrant.purpose == "export",
            )
        )
    ).all()
    assert len(exports) == 1
    export = exports[0]
    for field in (
        "tenant_id",
        "project_id",
        "binding_id",
        "binding_generation",
        "cell_id",
        "consumer",
        "source_selections",
        "granting_actor_id",
        "policy_revision",
        "expires_at",
    ):
        assert getattr(export, field) == getattr(collection, field)
    path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job.id}"
    claim = await test_client.post(path + "/claim", json={"claim_key": "scheduled_export_claim_1234"})
    assert claim.status_code == 200, claim.text
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    finished = await test_client.post(
        path + "/finish",
        json={**lease, "state": "succeeded", "content_digest": "a" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 0},
    )
    assert finished.status_code == 200, finished.text
    result = await test_client.post(path + "/export", json=lease)
    assert result.status_code == 200, result.text
    disabled = await test_client.put(policy_path, json={**body, "expected_revision": 1, "enabled": False})
    assert disabled.status_code == 200, disabled.text
    denied = await test_client.post(path + "/export", json=lease)
    assert denied.status_code in (404, 409), denied.text


@pytest.mark.asyncio
async def test_native_feeds_use_current_owner_policy_without_credential_grant(test_client, db_session, two_sources):  # noqa: F811
    from fastapi import HTTPException

    from src.products.insights_native_policy import native_policy_scope
    from src.products.models import ProductProjectBinding

    path, body, admission, _ = await configured_workload(test_client, db_session, two_sources)
    body["feeds"] = [{"feed": "adp", "mode": mode} for mode in ("adp.delivery", "adp.usage")]
    before = await db_session.scalar(select(func.count()).select_from(CredentialServiceDelegation))
    saved = await test_client.put(path, json=body)
    assert saved.status_code == 200, saved.text
    selected = await test_client.get("/internal/v1/collection-jobs/insights-selections", params={"cell_id": admission["cell_id"]})
    assert selected.status_code == 200, selected.text
    references = selected.json()["items"][0]["native_delegations"]
    assert set(references) == {"adp.delivery", "adp.usage"}
    assert await db_session.scalar(select(func.count()).select_from(CredentialServiceDelegation)) == before
    reference = references["adp.delivery"]
    actor = two_sources["service"]
    product, project = admission["product_id"], admission["project_id"]
    scope = await native_policy_scope(db_session, actor, reference, product, project, "adp.delivery")
    assert scope[1] == two_sources["tenant"]
    for changes in ({"agent_registry_id": "foreign"}, {"account_type": "human"}):
        with pytest.raises(HTTPException) as error:
            await native_policy_scope(db_session, actor.model_copy(update=changes), reference, product, project, "adp.delivery")
        assert error.value.status_code == 403
    for args in ((product, "other", "adp.delivery"), ("other", project, "adp.delivery"), (product, project, "other")):
        with pytest.raises(HTTPException):
            await native_policy_scope(db_session, actor, reference, *args)
    relation = await db_session.get(ProductProjectBinding, (scope[1], scope[6]))
    relation.relationship_revision += 1
    await db_session.commit()
    assert await native_policy_scope(db_session, actor, reference, product, project, "adp.delivery") != scope
    changed = await test_client.put(path, json={**body, "expected_revision": 1, "feeds": [{"feed": "adp", "mode": "adp.usage"}]})
    assert changed.status_code == 200, changed.text
    with pytest.raises(HTTPException):
        await native_policy_scope(db_session, actor, reference, product, project, "adp.delivery")
    disabled = await test_client.put(path, json={**body, "expected_revision": 2, "enabled": False})
    assert disabled.status_code == 200, disabled.text
    assert (await test_client.get("/internal/v1/collection-jobs/insights-selections", params={"cell_id": admission["cell_id"]})).json()["items"] == []
