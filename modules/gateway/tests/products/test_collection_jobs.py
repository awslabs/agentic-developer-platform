"""Collection admission uses real Product work leases, never caller-made authority."""

import asyncio
import base64
import hashlib
import json
import os
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from http.server import BaseHTTPRequestHandler, HTTPServer
from threading import Thread
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import Request
from sqlalchemy import select
from sqlalchemy.orm.attributes import flag_modified

from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.connector_context_routes import _aware
from src.product_onboarding.routes import fingerprint
from src.products.collection_jobs import CollectionJobInput
from src.products.models import (
    ConnectorCell,
    ConnectorCollectionGrant,
    ConnectorModuleAdmission,
    ConnectorOperationContext,
    ConnectorPolicyRealm,
    Product,
    ProductOperation,
    ProductSourceBinding,
)
from src.shared.models.organization import Organization
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.products.test_connector_grants import make_native_collection_selection, make_registered_selection
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401


@pytest.fixture
async def two_sources(test_client, db_session, source_member, app, monkeypatch):
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    selection = await make_registered_selection(test_client, db_session, source_member)
    jira = await db_session.get(ProductSourceBinding, (source_member.org_id, selection["body"]["binding_id"]))
    credential = await db_session.get(UserCredential, jira.credential_id)
    credential.service, credential.provider, credential.credential_type = "jira", "jira", "basic_auth"
    jira.provider, jira.kind, jira.namespace, jira.native_id = "jira", "tracker", "https://fixture.atlassian.net", "91"
    installation = ChannelTenantMap(org_id=source_member.org_id, provider="github", provider_scope_id="27", installation_id="17")
    db_session.add(installation)
    await db_session.flush()
    github = ProductSourceBinding(
        tenant_id=source_member.org_id,
        project_id=selection["project_id"],
        installation_id=installation.id,
        kind="repository",
        provider="github",
        namespace="27",
        native_id="42",
        desired={},
        observed=jira.observed.copy(),
        status="healthy",
    )
    db_session.add(github)
    await db_session.commit()
    ownership = AsyncMock(return_value=installation)
    monkeypatch.setattr("src.products.source_routes.assert_installation_owned_by", ownership)
    monkeypatch.setattr("src.admin.installations.resolver.assert_installation_owned_by", ownership)
    grants = []
    for binding in (jira, github):
        response = await test_client.post(
            selection["path"],
            json={**selection["body"], "binding_id": binding.id},
            headers={**selection["headers"], "Idempotency-Key": "collection-grant-" + binding.id},
        )
        assert response.status_code == 201, response.text
        grants.append(response.json()["id"])
    service = source_member.model_copy(
        update={
            "user_id": "iam-agent:registered-worker",
            "agent_registry_id": "registered-worker",
            "org_id": "platform-service",
            "account_type": "service",
            "auth_source": "iam",
            "scope": "internal",
        }
    )

    async def verified(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = verified
    return {
        "path": selection["path"].replace("collection-grants", "collection-jobs"),
        "headers": selection["headers"],
        "body": {"grant_ids": grants, "cutoff": (datetime.now(UTC) - timedelta(days=1)).isoformat()},
        "tenant": source_member.org_id,
        "installation": installation,
        "credential": credential,
        "service": service,
    }


async def admit(test_client, selected):
    created = await test_client.post(selected["path"], json=selected["body"], headers=selected["headers"])
    assert created.status_code == 201, created.text
    path = f"/internal/v1/collection-jobs/{selected['tenant']}/{created.json()['job_id']}"
    claim = await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert claim.status_code == 200, claim.text
    return created.json(), path, claim.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_order", [False, True])
@pytest.mark.parametrize(
    "omitted_fields",
    [(), ("source_refresh", "continuation_cursor"), ("story_history",), ("source_refresh", "continuation_cursor", "story_history")],
)
async def test_pre_upgrade_job_replay(test_client, two_sources, db_session, legacy_order, omitted_fields):
    created = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    old_body = CollectionJobInput.model_validate(two_sources["body"]).model_dump(mode="json")
    for field in omitted_fields:
        del old_body[field]
    if not legacy_order:
        old_body["grant_ids"] = sorted(old_body["grant_ids"])
    job.request = {**job.request, "grant_ids": old_body["grant_ids"]}
    job.request_hash = fingerprint({"body": old_body, "product": job.product_id, "project": job.project_id})
    await db_session.commit()
    replay = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert replay.status_code == 200 and replay.json()["job_id"] == job.id, replay.text
    conflict = await test_client.post(two_sources["path"], json={**two_sources["body"], "page_limit": 4}, headers=two_sources["headers"])
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"


@pytest.mark.asyncio
async def test_receipt_recovery_after_profile_revision_checks_current_grants(test_client, two_sources, db_session):
    body = {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][:1], "source_refresh": True}
    created = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    product = await db_session.get(Product, (two_sources["tenant"], job.product_id))
    product.revision += 1
    await db_session.commit()
    replay = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert replay.status_code == 200 and replay.json()["job_id"] == job.id, replay.text
    new_work = await test_client.post(two_sources["path"], json=body, headers={**two_sources["headers"], "Idempotency-Key": "new-stale-revision-job"})
    assert new_work.status_code == 409 and new_work.json()["detail"]["code"] == "invalid_collection_selection"
    changed_revision = await test_client.post(
        two_sources["path"], json=body, headers={**two_sources["headers"], "If-Profile-Revision": str(product.revision)}
    )
    assert changed_revision.status_code == 409 and changed_revision.json()["detail"]["code"] == "idempotency_conflict"
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], body["grant_ids"][0]))
    grant.state = "revoked"
    await db_session.commit()
    denied = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert denied.status_code == 404, denied.text


@pytest.mark.asyncio
async def test_mounted_broker_resumes_partial_window_above_page_five(test_client, two_sources, db_session, app, monkeypatch):
    from src.auth.vault_routes import get_secrets_manager
    from src.internal import connector_source_broker as broker

    selected = {**two_sources, "body": {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][1:], "source_refresh": True}}
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], selected["body"]["grant_ids"][0]))
    binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
    github = AsyncMock()
    github.get_installation_repository.return_value = {"id": int(binding.native_id), "owner": {"id": int(binding.namespace)}, "private": False}
    github.get_installation_token.return_value = "synthetic-token"
    native_id = binding.native_id
    pages = []

    def upstream(request):
        assert request.url.path == "/repositories/" + native_id + "/issues"
        assert request.url.params["sort"] == "created" and request.url.params["direction"] == "asc"
        assert datetime.fromisoformat(request.url.params["since"]) == datetime.fromisoformat(selected["body"]["cutoff"])
        page = int(request.url.params["page"])
        pages.append(page)
        return httpx.Response(
            200,
            json=[{"id": number} for number in range((page - 1) * 100 + 1, page * 100 + 1)],
            headers={"link": '<https://api.github.com/next>; rel="next"'} if page < 10 else {},
        )

    actual_provider = broker.provider_page
    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:

        async def provider(*args, **kwargs):
            return await actual_provider(*args, **kwargs, client=client, github_client=github)

        monkeypatch.setattr(broker, "provider_page", provider)
        app.dependency_overrides[get_secrets_manager] = lambda: None
        _, path, claim = await admit(test_client, selected)
        resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim["contexts"][0])
        assert resolved.status_code == 201, resolved.text
        endpoint = f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page"
        for page in range(1, 6):
            result = await test_client.get(endpoint, params={"kind": "issue", "page": page, "limit": 100})
            assert result.status_code == 200 and result.json()["complete"] is False, result.text
        assert (await test_client.get(endpoint, params={"kind": "issue", "page": 6, "limit": 100})).status_code == 409
        cursor = '{"kind":"issue","page":6}'
        finished = await test_client.post(
            path + "/finish",
            json={
                **{field: claim[field] for field in ("attempt_id", "lease_fence")},
                "state": "succeeded",
                "content_digest": "a" * 64,
                "batch_id": "12345678-1234-1234-1234-123456789abc",
                "items": 500,
                "continuation_cursor": cursor,
            },
        )
        assert finished.status_code == 200, finished.text
        resumed = {
            **selected,
            "body": {**selected["body"], "continuation_cursor": cursor},
            "headers": {**selected["headers"], "Idempotency-Key": "continued-broker-window"},
        }
        _, _, next_claim = await admit(test_client, resumed)
        resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=next_claim["contexts"][0])
        assert resolved.status_code == 201, resolved.text
        endpoint = f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page"
        assert (await test_client.get(endpoint, params={"kind": "issue", "page": 11, "limit": 100})).status_code == 409
        assert (await test_client.get(endpoint, params={"kind": "issue", "page": 6, "limit": 99})).status_code == 409
        for page in range(6, 11):
            result = await test_client.get(endpoint, params={"kind": "issue", "page": page, "limit": 100})
            assert result.status_code == 200, result.text
            assert result.json()["complete"] is (page == 10)
        assert (await test_client.get(endpoint, params={"kind": "issue", "page": 10, "limit": 100})).status_code == 409
        assert pages == list(range(1, 11))


@pytest.mark.asyncio
@pytest.mark.parametrize("native", [False, True])
@pytest.mark.parametrize("page", [5, 6])
async def test_gitlab_continuation_preserves_next_page_and_detail_budget(monkeypatch, native, page):
    from src.gitlab import managed_source
    from src.internal.connector_source_broker import gitlab_collection_page, native_gitlab_collection_page

    binding = SimpleNamespace(
        provider="gitlab",
        kind="repository",
        native_id="7",
        namespace="8",
        credential_id="credential",
        tenant_id="tenant",
        managed_gitlab_product_id="product",
        observed={"credential_version": "version"},
    )
    connection = managed_source.ManagedGitlabConnection("product", "tenant", "https://gitlab.example.test", 8, "group", "digest", "owner", 1)
    repository = {"id": 7, "namespace": {"id": 8, "kind": "group"}, "visibility": "private", "path_with_namespace": "group/repo"}
    rows = [{"id": number, "project_id": 7, "status": "success", "sha": "revision"} for number in range((page - 1) * 10 + 1, page * 10 + 1)]
    requests = []

    def upstream(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/projects/7"):
            return httpx.Response(200, json=repository)
        if request.url.path.endswith("/pipelines"):
            assert request.url.params["page"] == str(page) and request.url.params["per_page"] == "10"
            return httpx.Response(200, json=rows, headers={"X-Page": str(page), "X-Per-Page": "10", "X-Next-Page": str(page + 1)})
        return httpx.Response(200, json=next(row for row in rows if request.url.path.endswith("/" + str(row["id"]))))

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:

        @asynccontextmanager
        async def native_oauth(selected):
            assert selected == connection
            yield client, {"Authorization": "Bearer synthetic-token"}

        monkeypatch.setattr(managed_source, "native_oauth", native_oauth)
        monkeypatch.setattr(
            "src.product_onboarding.expanded_provider.material",
            AsyncMock(return_value=(connection.instance_url + "/api/v4", "synthetic-token", "version")),
        )
        if native:
            result = await native_gitlab_collection_page(binding, connection, "pipeline_detail", page, 10)
        else:
            credential = SimpleNamespace(id="credential", org_id="tenant", secret_arn="synthetic-reference")
            secrets = SimpleNamespace(current_version_id=lambda reference: "version")
            result = await gitlab_collection_page(binding, credential, secrets, "pipeline_detail", page, 10, client=client)
    assert result["complete"] is False
    assert json.loads(base64.b64decode(result["payload"])) == rows
    assert len(requests) <= 13


@pytest.mark.asyncio
async def test_source_refresh_continuation_claim_and_readback(test_client, two_sources, db_session):
    selected = {**two_sources, "body": {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][:1], "source_refresh": True}}
    invalid = await test_client.post(
        selected["path"], json={**selected["body"], "grant_ids": two_sources["body"]["grant_ids"]}, headers=selected["headers"]
    )
    assert invalid.status_code == 422
    created, path, claim = await admit(test_client, selected)
    assert claim["source_refresh"] is True and claim["continuation_cursor"] is None
    lease = {field: claim[field] for field in ("attempt_id", "lease_fence")}
    partial = {
        **lease,
        "state": "succeeded",
        "content_digest": "a" * 64,
        "batch_id": "12345678-1234-1234-1234-123456789abc",
        "items": 5,
        "continuation_cursor": json.dumps({"kind": "issue", "page": 6, "until": claim["window_end"]}),
    }
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.request = {**job.request, "story_publication_required": True}
    await db_session.commit()
    assert (await test_client.post(path + "/finish", json={**partial, "batch_id": None, "items": None})).status_code == 422
    finished = await test_client.post(path + "/finish", json=partial)
    assert finished.status_code == 200, finished.text
    observed = await test_client.get(selected["path"] + "/" + created["job_id"])
    assert observed.status_code == 200, observed.text
    assert observed.json()["backfill"]["complete"] is False
    assert observed.json()["backfill"]["next_cursor"] == partial["continuation_cursor"]
    assert observed.json()["publication_required"] is False
    assert "published_version" not in observed.json()
    assert datetime.fromisoformat(observed.json()["backfill"]["cutoff"]) == datetime.fromisoformat(selected["body"]["cutoff"])
    assert (await test_client.post(path + "/finish", json=partial)).status_code == 200
    assert (await test_client.post(path + "/export", json=lease)).status_code == 409
    # Old partial story jobs must not monopolize publication recovery either.
    job.request = {**job.request, "story_publication_required": True}
    await db_session.commit()
    pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": "cell-one"})
    assert pickup.status_code == 200 and pickup.json() == {"job": None}

    resumed = {
        **selected,
        "body": {**selected["body"], "continuation_cursor": partial["continuation_cursor"]},
        "headers": {**selected["headers"], "Idempotency-Key": "refresh-continuation-job-2"},
    }
    next_job, next_path, next_claim = await admit(test_client, resumed)
    assert next_claim["continuation_cursor"] == partial["continuation_cursor"]
    completed = await test_client.post(
        next_path + "/finish",
        json={
            **{field: next_claim[field] for field in ("attempt_id", "lease_fence")},
            "state": "succeeded",
            "content_digest": "b" * 64,
            "batch_id": "12345678-1234-1234-1234-123456789abd",
            "items": 2,
        },
    )
    assert completed.status_code == 200, completed.text
    readback = await test_client.get(selected["path"] + "/" + next_job["job_id"])
    assert readback.json()["backfill"]["complete"] is True
    assert readback.json()["backfill"]["next_cursor"] is None
    assert readback.json()["backfill"]["window_end"] == claim["window_end"]
    assert readback.json()["publication_required"] is False
    assert "published_version" not in readback.json()
    assert datetime.fromisoformat(readback.json()["backfill"]["cutoff"]) == datetime.fromisoformat(selected["body"]["cutoff"])
    job = await db_session.get(ProductOperation, (two_sources["tenant"], next_job["job_id"]))
    job.request = {**job.request, "pipeline_publication_required": True}
    await db_session.commit()
    pending = await test_client.get(selected["path"] + "/" + next_job["job_id"])
    assert pending.json()["publication_required"] is True
    assert "published_version" not in pending.json()
    job.request = {**job.request, "published_version": "c" * 64}
    await db_session.commit()
    published = await test_client.get(selected["path"] + "/" + next_job["job_id"])
    assert published.json()["published_version"] == "c" * 64


@pytest.mark.asyncio
async def test_story_history_job_requires_selected_provider_and_preserves_claim_mode(test_client, db_session, two_sources):
    selected = two_sources
    denied = await test_client.post(selected["path"], json={**selected["body"], "story_history": True}, headers=selected["headers"])
    assert denied.status_code == 422
    assert denied.json()["detail"]["code"] == "invalid_collection_selection"
    scoped = {**selected, "body": {**selected["body"], "grant_ids": selected["body"]["grant_ids"][1:], "story_history": True}}
    created, _, claim = await admit(test_client, scoped)
    assert claim["story_history"] is True
    assert len(claim["contexts"]) == 1
    job = await db_session.get(ProductOperation, (scoped["tenant"], created["job_id"]))
    assert job.request["story_publication_required"] is True
    assert job.request["pipeline_publication_required"] is False


@pytest.mark.asyncio
async def test_story_refresh_requires_publication_readback(test_client, two_sources, db_session):
    selected = {
        **two_sources,
        "body": {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][1:], "source_refresh": True, "story_history": True},
    }
    created, path, claim = await admit(test_client, selected)
    assert claim["story_history"] is True and claim["source_refresh"] is True
    finished = await test_client.post(
        path + "/finish",
        json={
            **{field: claim[field] for field in ("attempt_id", "lease_fence")},
            "state": "succeeded",
            "content_digest": "a" * 64,
            "batch_id": "12345678-1234-1234-1234-123456789abc",
            "items": 1,
        },
    )
    assert finished.status_code == 200, finished.text
    observed = await test_client.get(selected["path"] + "/" + created["job_id"])
    assert observed.status_code == 200, observed.text
    assert observed.json()["backfill"]["complete"] is True
    assert observed.json()["publication_required"] is True
    assert "published_version" not in observed.json()
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    assert observed.json()["publication_recovery"] == {"expires_at": _aware(job.expires_at).isoformat(), "expired": False}
    job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    expired_at, receipt, attempts = job.expires_at, dict(job.receipt), job.attempt_count
    expired = await test_client.get(selected["path"] + "/" + created["job_id"])
    assert expired.status_code == 200, expired.text
    assert expired.json()["state"] == "succeeded"
    assert expired.json()["publication_recovery"] == {"expires_at": _aware(expired_at).isoformat(), "expired": True}
    await db_session.refresh(job)
    assert job.state == "succeeded" and job.receipt == receipt and job.attempt_count == attempts
    assert _aware(job.expires_at) == _aware(expired_at)
    job.request = {**job.request, "published_version": "c" * 64}
    await db_session.commit()
    published = await test_client.get(selected["path"] + "/" + created["job_id"])
    assert published.json()["published_version"] == "c" * 64
    assert "publication_recovery" not in published.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["revoked_grant", "changed_repository", "feed_generation"])
async def test_story_publication_authority_rechecks_selected_source(test_client, db_session, two_sources, changed):
    selected = {**two_sources, "body": {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][1:], "story_history": True}}
    _, path, claim = await admit(test_client, selected)
    lease = {field: claim[field] for field in ("attempt_id", "lease_fence")}
    receipt = {"batch_id": "12345678-1234-1234-1234-123456789abc", "content_digest": "a" * 64, "items": 1}
    finished = await test_client.post(path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert finished.status_code == 200, finished.text
    recovered = await test_client.post(path + "/receipt", json={"claim_key": "fixture_worker_claim_1234"})
    assert recovered.status_code == 200, recovered.text
    assert recovered.json()["receipt"] == receipt
    assert recovered.json()["story_history"] is True
    assert recovered.json()["publication_required"] is True
    original = await db_session.get(ConnectorCollectionGrant, (selected["tenant"], selected["body"]["grant_ids"][0]))
    binding = await db_session.get(ProductSourceBinding, (selected["tenant"], original.binding_id))
    if changed == "feed_generation":
        job = await db_session.get(ProductOperation, (selected["tenant"], path.rsplit("/", 1)[-1]))
        job.request = {
            **job.request,
            "insights_admission": {"mode": "repository.story_history.v1", "binding_generation": binding.generation},
        }
        await db_session.commit()
    grant_path = selected["path"].replace("collection-jobs", "collection-grants")
    exported = await test_client.post(
        grant_path,
        json={
            "binding_id": binding.id,
            "binding_generation": binding.generation,
            "binding_revision": binding.revision,
            "cell_id": original.cell_id,
            "consumer": original.consumer,
            "purpose": "export",
        },
        headers={**selected["headers"], "Idempotency-Key": "story-export-" + binding.id},
    )
    assert exported.status_code == 201, exported.text
    continuation = await test_client.post(path + "/export", json=lease)
    assert continuation.status_code == 200, continuation.text
    authority = path + "/publication-authority"
    headers = {"Authorization": "Bearer " + continuation.json()["publication_token"]}
    current = await test_client.post(authority, headers=headers)
    assert current.status_code == 200, current.text
    assert current.json()["story_history"] is True
    assert len(current.json()["source_keys"]) == 1
    assert json.loads(current.json()["source_keys"][0])["Scope"] == "42"
    if changed == "feed_generation":
        key = current.json()["source_keys"][0]
        assert json.loads(key)["FeedMode"] == "repository.story_history.v1"
        assert json.loads(key)["BindingGeneration"] == binding.generation
        assert current.json()["source_bindings"][key]["generation"] == binding.generation
    if changed == "revoked_grant":
        original.state = "revoked"
    elif changed == "changed_repository":
        binding.native_id = "43"
    else:
        binding.generation += 1
    await db_session.commit()
    denied = await test_client.post(authority, headers=headers)
    assert denied.status_code == 403, denied.text


async def collection_work_state(db_session):
    return (
        set(
            (
                await db_session.scalars(
                    select(ProductOperation.id).where(ProductOperation.operation.in_(("collectConnectorSources", "collectConnectorSource")))
                )
            ).all()
        ),
        set((await db_session.scalars(select(CredentialServiceDelegation.id))).all()),
        set((await db_session.scalars(select(ConnectorOperationContext.id))).all()),
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("selection", ("empty", "duplicate", "duplicate_binding", "over_limit"))
async def test_invalid_pipeline_selection_creates_no_child_or_provider_read(test_client, db_session, two_sources, monkeypatch, selection):
    connection = AsyncMock()
    monkeypatch.setattr("src.products.collection_jobs.collection_connection_access", connection)
    grant_ids = two_sources["body"]["grant_ids"]
    if selection == "duplicate_binding":
        first = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], grant_ids[0]))
        second = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], grant_ids[1]))
        second.binding_id = first.binding_id
        second.binding_generation = first.binding_generation
        second.source_selections = first.source_selections
        await db_session.commit()
    invalid = {
        "empty": [],
        "duplicate": [grant_ids[0], grant_ids[0]],
        "duplicate_binding": grant_ids,
        "over_limit": [*grant_ids, *(f"unissued-{index}" for index in range(19))],
    }[selection]
    before = await collection_work_state(db_session)
    denied = await test_client.post(two_sources["path"], json={**two_sources["body"], "grant_ids": invalid}, headers=two_sources["headers"])
    assert denied.status_code == 422, denied.text
    if selection != "duplicate_binding":
        assert connection.await_count == 0
    assert await collection_work_state(db_session) == before


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("boundary", "status"),
    (
        ("unknown", 404),
        ("revoked", 404),
        ("foreign_actor", 404),
        ("foreign_cell", 404),
        ("foreign_consumer", 404),
        ("stale_binding", 409),
        ("stale_policy", 409),
    ),
)
async def test_unauthorized_pipeline_selection_creates_no_child(test_client, db_session, two_sources, boundary, status):
    grant_ids = two_sources["body"]["grant_ids"]
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], grant_ids[0]))
    body = two_sources["body"]
    if boundary == "unknown":
        body = {**body, "grant_ids": ["foreign-tenant-grant"]}
    elif boundary == "revoked":
        grant.state = "revoked"
    elif boundary == "foreign_actor":
        grant.granting_actor_id = "another-member"
    elif boundary == "foreign_cell":
        cell = await db_session.get(ConnectorCell, (two_sources["tenant"], grant.cell_id))
        realm = await db_session.get(ConnectorPolicyRealm, (two_sources["tenant"], cell.project_id, cell.realm_id, cell.realm_revision))
        db_session.add_all(
            [
                ConnectorPolicyRealm(
                    tenant_id=two_sources["tenant"],
                    project_id=cell.project_id,
                    id="other-realm",
                    revision=1,
                    descriptor_digest=realm.descriptor_digest,
                    descriptor=realm.descriptor,
                    source_policy_ref=realm.source_policy_ref,
                    evidence_policy_ref=realm.evidence_policy_ref,
                ),
                ConnectorCell(
                    tenant_id=two_sources["tenant"],
                    project_id=cell.project_id,
                    id="other-cell",
                    realm_id="other-realm",
                    realm_revision=1,
                    database_ref="other-db",
                    role_ref="other-role",
                    object_prefix="other/",
                    workload_id=cell.workload_id,
                    audience="private",
                ),
            ]
        )
        await db_session.flush()
        grant.cell_id = "other-cell"
    elif boundary == "foreign_consumer":
        grant.consumer = "another-worker"
    elif boundary == "stale_binding":
        binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
        binding.generation += 1
    elif boundary == "stale_policy":
        grant.policy_revision += 1
    await db_session.commit()
    before = await collection_work_state(db_session)
    denied = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert denied.status_code == status, denied.text
    assert await collection_work_state(db_session) == before


async def configure_pipeline_grants(db_session, two_sources, monkeypatch, providers):
    monkeypatch.setattr("src.products.collection_jobs.collection_connection_access", AsyncMock(return_value=object()))
    monkeypatch.setattr("src.products.collection_jobs.connector_credential", lambda *_: True)
    jenkins_credential = None
    if "jenkins" in providers and "gitlab" in providers:
        credential = two_sources["credential"]
        jenkins_credential = UserCredential(
            org_id=two_sources["tenant"],
            user_id=credential.user_id,
            service="jenkins",
            provider="jenkins",
            credential_type="basic_auth",
            label="synthetic-pipeline-jenkins",
            secret_arn="synthetic-test-ref",
        )
        db_session.add(jenkins_credential)
        await db_session.flush()
    for index, provider in enumerate(providers):
        grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][index]))
        binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
        binding.provider = provider
        binding.kind = "repository" if provider == "gitlab" else "ci_job"
        binding.native_id = str(91 + index) if provider == "gitlab" else "folder/job"
        binding.installation_id = None
        binding.credential_id = jenkins_credential.id if provider == "jenkins" and jenkins_credential is not None else two_sources["credential"].id
        grant.source_selections = [
            {
                **grant.source_selections[0],
                "source_connection_id": binding.credential_id,
                "record_type": binding.kind,
                "record_id": binding.native_id,
            }
        ]
    two_sources["credential"].service = two_sources["credential"].provider = providers[0]
    await db_session.commit()


@pytest.mark.asyncio
@pytest.mark.parametrize("providers", [("gitlab",), ("jenkins",), ("gitlab", "gitlab"), ("gitlab", "jenkins")])
async def test_independent_pipeline_grants_admit_exact_children(test_client, db_session, two_sources, monkeypatch, providers):
    await configure_pipeline_grants(db_session, two_sources, monkeypatch, providers)
    body = {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][: len(providers)]}
    response = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert response.status_code == 201, response.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], response.json()["job_id"]))
    assert job.request["pipeline_publication_required"] is True
    assert len(job.request["children"]) == len(providers)
    children = [await db_session.get(ProductOperation, (two_sources["tenant"], child_id)) for child_id in job.request["children"]]
    assert {child.request["grant_id"] for child in children} == set(body["grant_ids"])


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("providers", "legacy"),
    [(("gitlab",), False), (("jenkins",), False), (("gitlab", "gitlab"), False), (("gitlab", "jenkins"), False), (("gitlab", "jenkins"), True)],
)
async def test_pipeline_reordered_replay_preserves_one_durable_job(test_client, db_session, two_sources, monkeypatch, providers, legacy):
    await configure_pipeline_grants(db_session, two_sources, monkeypatch, providers)
    grants = sorted(two_sources["body"]["grant_ids"][: len(providers)])
    body = {**two_sources["body"], "grant_ids": list(reversed(grants))}
    created = await test_client.post(two_sources["path"], json=body, headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    if legacy:
        legacy_hash = fingerprint(
            {"body": CollectionJobInput.model_validate(body).model_dump(mode="json"), "product": job.product_id, "project": job.project_id}
        )
        job.request_hash = legacy_hash
        job.request = {**job.request, "grant_ids": body["grant_ids"]}
        for child_id in job.request["children"]:
            child = await db_session.get(ProductOperation, (two_sources["tenant"], child_id))
            child.request_hash = legacy_hash
        await db_session.commit()
    initial = await collection_work_state(db_session)
    canonical = {**body, "grant_ids": grants}
    for _ in range(2):
        replay = await test_client.post(two_sources["path"], json=canonical, headers=two_sources["headers"])
        assert replay.status_code == 200 and replay.json()["job_id"] == job.id, replay.text
    assert await collection_work_state(db_session) == initial
    path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job.id}"
    claim = await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert claim.status_code == 200, claim.text
    assert len(claim.json()["contexts"]) == len(grants)
    retry = await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert retry.status_code == 200 and retry.json()["attempt_id"] == claim.json()["attempt_id"]
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    digest = hashlib.sha256((job.id + "\x00" + lease["attempt_id"]).encode()).hexdigest()[:32]
    batch_id = f"{digest[:8]}-{digest[8:12]}-{digest[12:16]}-{digest[16:20]}-{digest[20:]}"
    receipt = {"batch_id": batch_id, "content_digest": "a" * 64, "items": len(grants)}
    finish = {**lease, "state": "succeeded", **receipt}
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    recovered = await test_client.post(path + "/receipt", json={"claim_key": "fixture_worker_claim_1234"})
    assert recovered.status_code == 200 and recovered.json()["receipt"] == receipt
    assert recovered.json()["publication_required"] is True
    assert (await test_client.post(two_sources["path"], json=canonical, headers=two_sources["headers"])).json()["job_id"] == job.id
    assert await collection_work_state(db_session) == initial


async def test_pickup_returns_only_owned_admitted_job_ids(test_client, db_session, two_sources, app, monkeypatch):
    path = "/internal/v1/collection-jobs/pickup"
    cell = {"cell_id": "cell-one"}
    idle = await test_client.post(path, json=cell)
    assert idle.status_code == 200 and idle.json() == {"job": None}
    assert idle.headers["cache-control"] == "no-store"

    created = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    picked = await test_client.post(path, json=cell)
    assert picked.status_code == 200 and picked.json() == {"job": {"job_id": job_id, "tenant_id": two_sources["tenant"]}}
    assert "claim_key" not in picked.text and "contexts" not in picked.text

    wrong_cell = await test_client.post(path, json={"cell_id": "other-cell"})
    assert wrong_cell.status_code == 404
    service = two_sources["service"].model_copy(update={"agent_registry_id": "other-worker"})
    original_identity = app.dependency_overrides[verify_internal_or_irsa]

    async def foreign_identity(request: Request):
        request.state.token_context = service

    app.dependency_overrides[verify_internal_or_irsa] = foreign_identity
    assert (await test_client.post(path, json=cell)).status_code == 404
    app.dependency_overrides[verify_internal_or_irsa] = original_identity

    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "false")
    assert (await test_client.post(path, json=cell)).status_code == 503
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    created_job = await db_session.get(ProductOperation, (two_sources["tenant"], job_id))
    created_job.state = "running"
    created_job.lease_owner = "worker-one"
    created_job.lease_until = datetime.now(UTC) + timedelta(minutes=1)
    await db_session.commit()
    assert (await test_client.post(path, json=cell)).json() == {"job": None}
    created_job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    assert (await test_client.post(path, json=cell)).json() == picked.json()


@pytest.mark.asyncio
async def test_revoked_grant_is_retired_without_pickup_or_provider_read(test_client, db_session, two_sources, monkeypatch):
    path = "/internal/v1/collection-jobs/pickup"
    created = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job_id = created.json()["job_id"]
    worker_path = f"/internal/v1/collection-jobs/{two_sources['tenant']}/{job_id}"
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "false")
    denied = await test_client.post(path, json={"cell_id": "cell-one"})
    assert denied.status_code == 503 and denied.json()["detail"]["code"] == "feature_disabled"
    job = await db_session.get(ProductOperation, (two_sources["tenant"], job_id), populate_existing=True)
    assert job.state == "pending" and job.attempt_count == 0
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    picked = await test_client.post(path, json={"cell_id": "cell-one"})
    assert picked.status_code == 200 and picked.json()["job"]["job_id"] == job_id
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][0]))
    grant.state = "revoked"
    await db_session.commit()
    assert (await test_client.post(worker_path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})).status_code == 409
    job = await db_session.get(ProductOperation, (two_sources["tenant"], job_id), populate_existing=True)
    assert job.state == "pending" and job.attempt_count == 0
    denied = await test_client.post(path, json={"cell_id": "cell-one"})
    assert denied.status_code == 200 and denied.json() == {"job": None}
    job = await db_session.get(ProductOperation, (two_sources["tenant"], job_id), populate_existing=True)
    assert job.state == "failed" and job.attempt_count == 0
    assert not (await db_session.scalars(select(ConnectorOperationContext))).all()
    assert (await test_client.post(worker_path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})).status_code == 409
    assert (await test_client.post(path, json={"cell_id": "cell-one"})).json() == {"job": None}


@pytest.mark.asyncio
async def test_expired_unclaimed_job_is_retired_at_pickup(test_client, db_session, two_sources):
    created = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert created.status_code == 201, created.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]))
    job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": "cell-one"})
    assert pickup.status_code == 200 and pickup.json() == {"job": None}
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created.json()["job_id"]), populate_existing=True)
    assert job.state == "expired" and job.attempt_count == 0


async def managed_native_collection_job(test_client, db_session, source_member, native_source, monkeypatch, *, story_history=False):
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    binding, product, grant_path, selection, headers = await make_native_collection_selection(db_session, source_member, native_source)
    jenkins_credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        provider="jenkins",
        service="jenkins",
        credential_type="basic_auth",
        label="synthetic-jenkins-collection",
        secret_arn="synthetic-test-ref",
    )
    db_session.add(jenkins_credential)
    await db_session.flush()
    jenkins = ProductSourceBinding(
        tenant_id=source_member.org_id,
        project_id=binding.project_id,
        credential_id=jenkins_credential.id,
        provider="jenkins",
        kind="ci_job",
        namespace="folder",
        native_id="folder/job",
        desired={},
        observed=binding.observed.copy(),
        status="healthy",
    )
    db_session.add(jenkins)
    await db_session.commit()
    native_grant = await test_client.post(grant_path, json=selection, headers=headers)
    assert native_grant.status_code == 201, native_grant.text
    legacy_grant = await test_client.post(
        grant_path,
        json={**selection, "binding_id": jenkins.id, "binding_revision": jenkins.revision},
        headers={**headers, "Idempotency-Key": "jenkins_collection_grant_123456"},
    )
    assert legacy_grant.status_code == 201, legacy_grant.text
    job_path = grant_path.replace("collection-grants", "collection-jobs")
    body = {
        "grant_ids": [native_grant.json()["id"]] if story_history else [native_grant.json()["id"], legacy_grant.json()["id"]],
        "cutoff": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        "page_limit": 5,
        "story_history": story_history,
    }
    result = await test_client.post(job_path, json=body, headers=headers)
    assert result.status_code == 201, result.text
    job = await db_session.get(ProductOperation, (source_member.org_id, result.json()["job_id"]))
    assert job.product_id == product.id and len(job.request["children"]) == (1 if story_history else 2)
    children = [await db_session.get(ProductOperation, (source_member.org_id, child_id)) for child_id in job.request["children"]]
    delegations = [await db_session.get(CredentialServiceDelegation, child.request["delegation_id"]) for child in children]
    native_child = next(child for child in children if child.binding_id == binding.id)
    native_delegation = next(delegation for delegation in delegations if delegation.id == native_child.request["delegation_id"])
    assert native_delegation.managed_gitlab_product_id == product.id
    assert native_delegation.credential_id is None and native_delegation.installation_id is None
    assert native_delegation.sources == [native_child.request["source_ref"]]
    assert native_child.binding_generation == binding.generation
    assert native_child.request["source_ref"]["source_connection_id"] == product.id
    if not story_history:
        assert next(delegation for delegation in delegations if delegation.credential_id == jenkins_credential.id).managed_gitlab_product_id is None
    assert len((await db_session.scalars(select(UserCredential))).all()) == 1
    return {"job_id": result.json()["job_id"], "product": product, "binding": binding, "native_grant": native_grant.json()["id"]}


@pytest.mark.asyncio
async def test_managed_native_collection_job_preserves_paired_sources(test_client, db_session, source_member, managed_gitlab_source, monkeypatch):  # noqa: F811
    await managed_native_collection_job(test_client, db_session, source_member, managed_gitlab_source, monkeypatch)


@pytest.mark.asyncio
@pytest.mark.parametrize("reverified", [False, True])
async def test_native_job_admission_requires_verified_home_revision(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    reverified,
):
    selected = await managed_native_collection_job(test_client, db_session, source_member, managed_gitlab_source, monkeypatch)
    binding = selected["binding"]
    binding.observed = {**binding.observed, "managed_home_revision": "retired-home-revision"}
    job = await db_session.get(ProductOperation, (source_member.org_id, selected["job_id"]))
    job.state = "cancelled"
    await db_session.commit()
    if reverified:
        from src.gitlab.managed_source import binding_connection

        replacement = "https://replacement-gitlab.example.test"
        managed_gitlab_source["home"].instance_url = replacement
        await db_session.commit()
        monkeypatch.setattr("src.auth.gitlab_sso._discover_gitlab_url", lambda: replacement)
        current = await binding_connection(db_session, source_member, binding)
        binding.observed = {**binding.observed, "managed_home_revision": current.revision}
        await db_session.commit()
    body = {key: job.request[key] for key in ("grant_ids", "cutoff", "page_limit")}
    denied = await test_client.post(
        f"/v1/products/{selected['product'].id}/projects/{binding.project_id}/collection-jobs",
        json=body,
        headers={"Idempotency-Key": "native_stale_home_job_123456", "If-Profile-Revision": str(selected["product"].revision)},
    )
    assert denied.status_code == 409, denied.text
    assert denied.json()["detail"]["code"] == "stale_source"


@pytest.mark.asyncio
async def test_native_job_persisted_replay_and_stale_lease(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app):  # noqa: F811
    from src.products.connector_policy import descriptor_digest

    selected = await managed_native_collection_job(test_client, db_session, source_member, managed_gitlab_source, monkeypatch)
    tenant = source_member.org_id
    job = await db_session.get(ProductOperation, (tenant, selected["job_id"]))
    body = {key: job.request[key] for key in ("grant_ids", "cutoff", "page_size", "page_limit")}
    path = f"/v1/products/{selected['product'].id}/projects/{selected['binding'].project_id}/collection-jobs"
    grant_path = path.replace("collection-jobs", "collection-grants")
    headers = {"Idempotency-Key": "native_collection_grant_123456", "If-Profile-Revision": str(selected["product"].revision)}
    replay = await test_client.post(path, json=body, headers=headers)
    assert replay.status_code == 200 and replay.json()["job_id"] == job.id
    changed_window = await test_client.post(
        path, json={**body, "cutoff": (datetime.fromisoformat(body["cutoff"]) + timedelta(hours=1)).isoformat()}, headers=headers
    )
    assert changed_window.status_code == 409 and changed_window.json()["detail"]["code"] == "idempotency_conflict"

    other_grant_id = next(grant_id for grant_id in body["grant_ids"] if grant_id != selected["native_grant"])
    other_grant = await db_session.get(ConnectorCollectionGrant, (tenant, other_grant_id))
    other_binding = await db_session.get(ProductSourceBinding, (tenant, other_grant.binding_id))
    alternate = await test_client.post(
        grant_path,
        json={
            "binding_id": other_binding.id,
            "binding_generation": other_binding.generation,
            "binding_revision": other_binding.revision,
            "cell_id": other_grant.cell_id,
            "consumer": other_grant.consumer,
            "purpose": "collection",
        },
        headers={**headers, "Idempotency-Key": "native_replay_alternate_123456"},
    )
    assert alternate.status_code == 201, alternate.text
    changed_source = await test_client.post(
        path,
        json={**body, "grant_ids": [selected["native_grant"], alternate.json()["id"]]},
        headers=headers,
    )
    assert changed_source.status_code == 409 and changed_source.json()["detail"]["code"] == "idempotency_conflict"

    native_grant = await db_session.get(ConnectorCollectionGrant, (tenant, selected["native_grant"]))
    selected["binding"].generation += 1
    native_grant.binding_generation += 1
    await db_session.commit()
    changed_generation = await test_client.post(path, json=body, headers=headers)
    assert changed_generation.status_code == 409 and changed_generation.json()["detail"]["code"] == "idempotency_conflict"
    selected["binding"].generation -= 1
    native_grant.binding_generation -= 1
    await db_session.commit()

    realm = await db_session.get(ConnectorPolicyRealm, (tenant, selected["binding"].project_id, "native-collection-realm", 1))
    descriptor = {
        "version": 1,
        "audience_expression": "current:owner",
        "policies": [
            {"ref": "source-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
            {"ref": "evidence-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
            {"ref": "ci-private", "revision": 1, "visibility": "private", "audience_expression": "current:ci-owner"},
            {"ref": "cost-private", "revision": 1, "visibility": "private", "audience_expression": "current:billing-owner"},
        ],
    }
    realm.descriptor, realm.descriptor_digest = descriptor, descriptor_digest(descriptor)
    await db_session.commit()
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
    worker_path = f"/internal/v1/collection-jobs/{tenant}/{job.id}"
    claim = await test_client.post(worker_path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert claim.status_code == 200, claim.text
    lease = {key: claim.json()[key] for key in ("attempt_id", "lease_fence")}
    selected["binding"].generation += 1
    await db_session.commit()
    stale = await test_client.post(worker_path + "/renew", json=lease)
    assert stale.status_code in (404, 409) and "contexts" not in stale.text
    assert (await test_client.post(worker_path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})).status_code in (404, 409)
    assert len((await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("kind,limit", [("pipeline", 100), ("pipeline_detail", 10)])
async def test_managed_native_collection(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, kind, limit):  # noqa: F811
    from src.products.connector_policy import descriptor_digest
    from src.products.models import ConnectorOperationContext

    selected = await managed_native_collection_job(test_client, db_session, source_member, managed_gitlab_source, monkeypatch)
    realm = await db_session.get(ConnectorPolicyRealm, (source_member.org_id, selected["binding"].project_id, "native-collection-realm", 1))
    descriptor = {
        "version": 1,
        "audience_expression": "current:owner",
        "policies": [
            {"ref": "source-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
            {"ref": "evidence-private", "revision": 1, "visibility": "private", "audience_expression": "current:owner"},
            {"ref": "ci-private", "revision": 1, "visibility": "private", "audience_expression": "current:ci-owner"},
            {"ref": "cost-private", "revision": 1, "visibility": "private", "audience_expression": "current:billing-owner"},
        ],
    }
    realm.descriptor, realm.descriptor_digest = descriptor, descriptor_digest(descriptor)
    await db_session.commit()
    source = managed_gitlab_source
    provider_reads = []
    pipeline = {"id": 71, "project_id": 5, "sha": "a" * 40, "status": "success"}

    async def provider(request):
        provider_reads.append(request.url.path)
        if request.url.path == "/gitlab/api/v4/projects/5":
            return httpx.Response(200, json=source["repository"])
        if request.url.path == "/gitlab/api/v4/projects/5/pipelines/71":
            assert kind == "pipeline_detail"
            assert dict(request.url.params) == {"with_stats": "true"}
            return httpx.Response(200, json=pipeline)
        assert request.url.path == "/gitlab/api/v4/projects/5/pipelines"
        assert dict(request.url.params) == {"page": "1", "per_page": str(limit)}
        return httpx.Response(
            200,
            json=[pipeline],
            headers={"X-Page": "1", "X-Per-Page": str(limit), "X-Next-Page": ""},
        )

    source["state"]["provider_request"] = provider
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
    worker_path = f"/internal/v1/collection-jobs/{source_member.org_id}/{selected['job_id']}"
    claimed = await test_client.post(worker_path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert claimed.status_code == 200, claimed.text
    claim = claimed.json()
    request = next(item for item in claim["contexts"] if item["grant_id"] == selected["native_grant"])
    context = await test_client.post("/internal/v1/connector-contexts/resolve", json=request)
    assert context.status_code == 201, context.text
    handle = context.json()["handle"]
    read = await test_client.get("/internal/v1/connector-contexts/" + handle)
    assert read.status_code == 200, read.text
    assert read.json()["source_selections"] == [
        {
            "tenant_id": source_member.org_id,
            "project_id": selected["binding"].project_id,
            "source_connection_id": selected["product"].id,
            "record_type": "repository",
            "record_id": "5",
            "record_revision": selected["binding"].observed["source_revision"],
        }
    ]
    result = await test_client.get(f"/internal/v1/connector-contexts/{handle}/page?kind={kind}&page=1&limit={limit}")
    assert result.status_code == 200, result.text
    assert json.loads(base64.b64decode(result.json()["payload"])) == [pipeline]
    assert result.json()["complete"] is True and result.json()["private"] is True
    expected_reads = ["/gitlab/api/v4/projects/5", "/gitlab/api/v4/projects/5/pipelines"]
    if kind == "pipeline_detail":
        expected_reads.append("/gitlab/api/v4/projects/5/pipelines/71")
    assert provider_reads == [*expected_reads, "/gitlab/api/v4/projects/5"]
    assert source["state"]["exchanges"] == source["state"]["revocations"]
    assert await db_session.get(ConnectorOperationContext, (source_member.org_id, handle)) is not None
    if kind == "pipeline_detail":
        from src.products.models import ConnectorEvidenceDependency

        root = {
            **read.json()["source_selections"][0],
            "record_type": "pipeline",
            "record_id": "71",
            "record_revision": hashlib.sha256(json.dumps(pipeline, separators=(",", ":")).encode()).hexdigest(),
        }
        for index in range(120):
            unrelated = {**root, "record_id": str(1000 + index)}
            db_session.add(
                ConnectorEvidenceDependency(
                    tenant_id=source_member.org_id,
                    project_id=selected["binding"].project_id,
                    cell_id=read.json()["cell_id"],
                    identity_hash=descriptor_digest(unrelated),
                    revision=1,
                    identity=unrelated,
                    policy_refs=[],
                    depends_on=[],
                    state="active",
                )
            )
        await db_session.commit()
        derived = await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": root})
        assert derived.status_code == 200, derived.text
        assert root in derived.json()["policy_envelope"]["dependency_identities"]
        dependency = await db_session.scalar(
            select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(root))
        )
        projection = {**root, "record_type": "cicd_pipelines", "record_id": "gitlab:GitlabPipeline:11:71"}
        derived_projection = await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": projection})
        assert derived_projection.status_code == 200, derived_projection.text
        assert root in derived_projection.json()["policy_envelope"]["dependency_identities"]
        alias = await db_session.scalar(
            select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(projection))
        )
        assert alias.depends_on == [root]
        unknown = {**projection, "record_id": "gitlab:GitlabPipeline:11:999"}
        assert (await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": unknown})).status_code == 409
        dependency.state = "revoked"
        await db_session.commit()
        assert (await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": projection})).status_code == 409
        assert (await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": root})).status_code == 409
        dependency.state = "active"
        alias.state = "revoked"
        await db_session.commit()
        assert (await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": projection})).status_code == 409
        # An unregistered projection cannot borrow a native record from a different source revision.
        dependency.depends_on = [{**read.json()["source_selections"][0], "record_revision": "foreign-revision"}]
        await db_session.commit()
        foreign = {**projection, "record_id": "gitlab:GitlabPipeline:12:71"}
        assert (await test_client.post(f"/internal/v1/connector-contexts/{handle}/derive", json={"root": foreign})).status_code == 409
        dependency.depends_on = [read.json()["source_selections"][0]]
        await db_session.commit()

    # Collection and export use distinct operations. Managed GitLab must retain
    # the original verified home across that handoff and persisted retries.
    tenant = source_member.org_id
    job = await db_session.get(ProductOperation, (tenant, selected["job_id"]))
    grant_path = f"/v1/products/{job.product_id}/projects/{job.project_id}/collection-grants"
    for grant_id in job.request["grant_ids"]:
        original = await db_session.get(ConnectorCollectionGrant, (tenant, grant_id))
        binding = await db_session.get(ProductSourceBinding, (tenant, original.binding_id))
        exported = await test_client.post(
            grant_path,
            json={
                "binding_id": binding.id,
                "binding_generation": binding.generation,
                "binding_revision": binding.revision,
                "cell_id": original.cell_id,
                "consumer": original.consumer,
                "purpose": "export",
            },
            headers={"Idempotency-Key": "native-export-" + binding.id, "If-Profile-Revision": str(selected["product"].revision)},
        )
        assert exported.status_code == 201, exported.text
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    receipt = {"batch_id": "12345678-1234-1234-1234-123456789abc", "content_digest": "a" * 64, "items": 1}
    finished = await test_client.post(worker_path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert finished.status_code == 200, finished.text
    for _ in range(2):
        continuation = await test_client.post(worker_path + "/export", json=lease)
        assert continuation.status_code == 200, continuation.text
        assert continuation.json()["receipt"] == receipt
        authorized = await test_client.post(
            worker_path + "/publication-authority", headers={"Authorization": "Bearer " + continuation.json()["publication_token"]}
        )
        assert authorized.status_code == 200, authorized.text
    job = await db_session.get(ProductOperation, (tenant, job.id), populate_existing=True)
    native_child = await db_session.get(ProductOperation, (tenant, request["operation_id"]))
    native_export = next(
        child
        for child in [await db_session.get(ProductOperation, (tenant, child_id)) for child_id in job.request["export_children"]]
        if child.binding_id == selected["binding"].id
    )
    assert "managed_home_revision" not in native_export.request
    for field, invalid in (("state", "failed"), ("receipt", {**receipt, "items": 2}), ("binding_generation", 999)):
        before = getattr(native_child, field)
        setattr(native_child, field, invalid)
        await db_session.commit()
        assert (await test_client.post(worker_path + "/export", json=lease)).status_code == 404
        setattr(native_child, field, before)
        await db_session.commit()
    native_child.request = {**native_child.request, "managed_home_revision": "retired-home-revision"}
    await db_session.commit()
    assert (await test_client.post(worker_path + "/export", json=lease)).status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "provider,kind,credential_type,native_id",
    [
        ("sonarqube", "quality_project", "api_key", "quality"),
        ("jenkins", "ci_job", "basic_auth", "folder/job"),
        ("argocd", "deployment_application", "bearer", "example"),
        ("gitlab", "repository", "api_key", "91"),
        ("pagerduty", "incident_service", "api_key", "P123"),
        ("linear", "tracker_team", "api_key", "team"),
        ("slack", "communication_channel", "oauth_token", "C123"),
    ],
)
async def test_native_grant_is_admitted_with_current_scope(test_client, db_session, two_sources, provider, kind, credential_type, native_id):
    db_session.add(ConnectorModuleAdmission(tenant_id=two_sources["tenant"], enabled=True))
    credential = two_sources["credential"]
    credential.service = credential.provider = provider
    credential.credential_type = credential_type
    if provider == "slack":
        credential.scopes = {"oauth_scopes": ["channels:read", "groups:read"]}
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][0]))
    binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
    binding.provider, binding.kind, binding.native_id = provider, kind, native_id
    reference = {**grant.source_selections[0], "record_type": kind, "record_id": native_id}
    grant.source_selections = [reference]
    await db_session.commit()
    created, worker_path, claim = await admit(test_client, two_sources)
    assert len(claim["contexts"]) == 2
    resolved = []
    for request in claim["contexts"]:
        response = await test_client.post("/internal/v1/connector-contexts/resolve", json=request)
        assert response.status_code == 201, response.text
        read = await test_client.get("/internal/v1/connector-contexts/" + response.json()["handle"])
        resolved.append(read.json())
    assert any(context["provider"] == provider and context["source_selections"] == [reference] for context in resolved)
    receipt = {"content_digest": "b" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 2}
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    finished = await test_client.post(worker_path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert finished.status_code == 200, finished.text
    observed = await test_client.get(two_sources["path"] + "/" + created["job_id"])
    assert observed.status_code == 200, observed.text
    assert observed.json()["receipt"] == receipt
    assert {source["tool"] for source in observed.json()["selected_sources"]} == {"github", provider}
    assert next(source for source in observed.json()["selected_sources"] if source["tool"] == provider) == {
        "tool": provider,
        "connection_id": credential.id,
        "scope": native_id,
        "binding_id": binding.id,
        "generation": binding.generation,
        "revision": binding.revision,
    }


@pytest.mark.asyncio
async def test_native_grant_denies_unsupported_scope_and_credential(test_client, db_session, two_sources):
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][0]))
    db_session.add(ConnectorModuleAdmission(tenant_id=two_sources["tenant"], enabled=True))
    binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
    credential = two_sources["credential"]
    credential.service = credential.provider = "gitlab"
    binding.provider, binding.kind, binding.native_id = "gitlab", "repository", "non-numeric"
    grant.source_selections = [{**grant.source_selections[0], "record_id": "non-numeric", "record_type": "repository"}]
    await db_session.commit()
    response = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert response.status_code == 422
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()
    binding.native_id = "9" * 200
    grant.source_selections = [{**grant.source_selections[0], "record_id": binding.native_id}]
    await db_session.commit()
    oversized = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert oversized.status_code == 422
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()
    binding.native_id = "91"
    grant.source_selections = [{**grant.source_selections[0], "record_id": "91"}]
    credential.credential_type = "basic_auth"
    await db_session.commit()
    response = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert response.status_code == 422
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()

    credential.credential_type = "api_key"
    binding.kind = "tracker_team"
    grant.source_selections = [{**grant.source_selections[0], "record_type": "tracker_team"}]
    await db_session.commit()
    response = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert response.status_code == 422
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()


@pytest.mark.asyncio
async def test_two_native_grants_share_only_their_current_cell(test_client, db_session, two_sources):
    db_session.add(ConnectorModuleAdmission(tenant_id=two_sources["tenant"], enabled=True))
    first = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][0]))
    second = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][1]))
    first_binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], first.binding_id))
    second_binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], second.binding_id))
    credential = two_sources["credential"]
    credential.provider = credential.service = "gitlab"
    credential.credential_type = "api_key"
    first_binding.provider, first_binding.kind, first_binding.native_id = "gitlab", "repository", "91"
    first.source_selections = [{**first.source_selections[0], "record_type": "repository"}]
    second_credential = UserCredential(
        org_id=two_sources["tenant"],
        user_id=credential.user_id,
        service="linear",
        provider="linear",
        credential_type="api_key",
        label="native-pair-fixture",
        secret_arn="synthetic-test-ref",
    )
    db_session.add(second_credential)
    await db_session.flush()
    second_binding.installation_id = None
    second_binding.credential_id = second_credential.id
    second_binding.provider, second_binding.kind, second_binding.native_id = "linear", "tracker_team", "team"
    second.source_selections = [
        {**second.source_selections[0], "source_connection_id": second_credential.id, "record_type": "tracker_team", "record_id": "team"}
    ]
    await db_session.commit()
    created, worker_path, claim = await admit(test_client, two_sources)
    assert len(claim["contexts"]) == 2
    for request in claim["contexts"]:
        response = await test_client.post("/internal/v1/connector-contexts/resolve", json=request)
        assert response.status_code == 201, response.text
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    finished = await test_client.post(worker_path + "/finish", json={**lease, "state": "succeeded", "content_digest": "b" * 64})
    assert finished.status_code == 200, finished.text
    observed = await test_client.get(two_sources["path"] + "/" + created["job_id"])
    assert observed.status_code == 200, observed.text
    assert {source["tool"] for source in observed.json()["selected_sources"]} == {"gitlab", "linear"}


@pytest.mark.asyncio
async def test_trusted_job_claim_context_renew_and_finish(test_client, db_session, two_sources):
    created, path, claim = await admit(test_client, two_sources)
    jobs = (
        await db_session.scalars(
            select(ProductOperation).where(ProductOperation.operation.in_(("collectConnectorSources", "collectConnectorSource")))
        )
    ).all()
    assert len(jobs) == 3 and all(job.state == "running" for job in jobs)
    retry = await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert retry.status_code == 200 and retry.json()["attempt_started_at"] == claim["attempt_started_at"]
    delegates = (await db_session.scalars(select(CredentialServiceDelegation))).all()
    assert {(grant.credential_id, grant.installation_id) for grant in delegates} == {
        (two_sources["credential"].id, None),
        (None, two_sources["installation"].id),
    }
    replay = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert replay.status_code == 200 and replay.json()["job_id"] == created["job_id"]
    handles = []
    for requested in claim["contexts"]:
        response = await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)
        assert response.status_code == 201, response.text
        handles.append(response.json()["handle"])
        read = await test_client.get("/internal/v1/connector-contexts/" + handles[-1])
        assert read.status_code == 200 and read.json()["attempt_id"] == claim["attempt_id"], read.text
    competing = await test_client.post(path + "/claim", json={"claim_key": "other_worker_claim_1234"})
    assert competing.status_code == 409
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 200
    assert (await test_client.post(path + "/renew", json={**lease, "lease_fence": 2})).status_code == 409
    completed = await test_client.post(path + "/finish", json={**lease, "state": "succeeded", "content_digest": "a" * 64})
    assert completed.status_code == 200, completed.text
    assert (await test_client.get("/internal/v1/connector-contexts/" + handles[0])).status_code == 404
    assert (await test_client.post(path + "/finish", json={**lease, "state": "succeeded", "content_digest": "a" * 64})).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("cursor_mode", ["initial", "legacy", "pinned"])
@pytest.mark.parametrize("partial_mode", [None, "pipeline.runs.v1", "repository.deployments.v1"])
async def test_refresh_publication_window_matches_completed_readback(test_client, db_session, two_sources, cursor_mode, partial_mode):
    pinned_end = (datetime.now(UTC) - timedelta(hours=1)).isoformat()
    cursor = {"kind": "workflow_run", "page": 3}
    if cursor_mode == "pinned":
        cursor["until"] = pinned_end
    selected = {
        **two_sources,
        "body": {
            **two_sources["body"],
            "grant_ids": two_sources["body"]["grant_ids"][-1:],
            "source_refresh": True,
            "continuation_cursor": None if cursor_mode == "initial" else json.dumps(cursor),
        },
    }
    created, path, claim = await admit(test_client, selected)
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    original = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], selected["body"]["grant_ids"][0]))
    binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], original.binding_id))
    exported = await test_client.post(
        selected["path"].replace("collection-jobs", "collection-grants"),
        json={
            "binding_id": binding.id,
            "binding_generation": binding.generation,
            "binding_revision": binding.revision,
            "cell_id": original.cell_id,
            "consumer": original.consumer,
            "purpose": "export",
        },
        headers={**selected["headers"], "Idempotency-Key": "window-export-" + binding.id},
    )
    assert exported.status_code == 201, exported.text
    receipt = {"batch_id": "12345678-1234-1234-1234-123456789abc", "content_digest": "a" * 64, "items": 1}
    if partial_mode:
        job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
        job.request = {
            **job.request,
            "pipeline_publication_required": True,
            "insights_admission": {"mode": partial_mode, "binding_generation": binding.generation},
        }
        await db_session.commit()
        receipt["continuation_cursor"] = json.dumps({"kind": "workflow_run", "page": 4, "until": claim["window_end"]})
    finished = await test_client.post(path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert finished.status_code == 200, finished.text
    readback = await test_client.get(selected["path"] + "/" + created["job_id"])
    assert readback.status_code == 200, readback.text
    backfill = readback.json()["backfill"]
    expected_end = pinned_end if cursor_mode == "pinned" else claim["window_end"]
    assert backfill["window_end"] == expected_end
    if partial_mode:
        assert backfill["complete"] is False
        assert readback.json()["publication_required"] is True
        assert readback.json()["publication_recovery"]["expired"] is False
        pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": original.cell_id})
        assert pickup.status_code == 200, pickup.text
        assert pickup.json()["job"]["recovery"] is True
        assert pickup.json()["job"]["receipt"] == receipt
    continuation = await test_client.post(path + "/export", json=lease)
    assert continuation.status_code == 200, continuation.text
    assert continuation.json()["window"] == [backfill["cutoff"], expected_end]
    authorization = {"Authorization": "Bearer " + continuation.json()["publication_token"]}
    authority = await test_client.post(path + "/publication-authority", headers=authorization)
    assert authority.status_code == 200, authority.text
    assert authority.json()["window"] == {"start": backfill["cutoff"], "end": expected_end}

    if partial_mode:
        assert authority.json()["receipt"] == receipt
        if partial_mode == "repository.deployments.v1":
            assert authority.json()["deployment_coverage"]["complete"] is False
        assert (await test_client.post(path + "/published", json={**lease, "dataset_version": "c" * 64})).status_code == 200
        pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": original.cell_id})
        assert pickup.json() == {"job": None}
    if cursor_mode == "pinned":
        job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]), populate_existing=True)
        token_hash = job.request["publication_token_hash"]
        for invalid in ["{", "[]", '{"until":null}', '{"until":"2026-01-01T00:00:00"}', json.dumps({"until": "2099-01-01T00:00:00Z"})]:
            job.request = {**job.request, "continuation_cursor": invalid}
            await db_session.commit()
            for response in (
                await test_client.get(selected["path"] + "/" + created["job_id"]),
                await test_client.post(path + "/export", json=lease),
                await test_client.post(path + "/publication-authority", headers=authorization),
            ):
                assert response.status_code == 409, response.text
                assert response.json()["detail"] == {"code": "invalid_collection_window"}
            await db_session.refresh(job)
            assert job.request["publication_token_hash"] == token_hash


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["collection_revoked", "delegation_revoked", "continuation_expired"])
async def test_completed_job_creates_export_only_continuation(test_client, db_session, two_sources, app, boundary):
    _, path, claim = await admit(test_client, two_sources)
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    receipt = {"batch_id": "12345678-1234-1234-1234-123456789abc", "content_digest": "a" * 64, "items": 2}
    assert (await test_client.post(path + "/export", json=lease)).status_code == 409
    assert (await test_client.post(path + "/finish", json={**lease, "state": "succeeded", **receipt})).status_code == 200
    assert (await test_client.post(path + "/export", json=lease)).status_code == 409
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "exportConnectorSource"))).all()

    grant_path = two_sources["path"].replace("collection-jobs", "collection-grants")
    renewed_grants = set()
    for collection_grant_id in two_sources["body"]["grant_ids"]:
        original = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], collection_grant_id))
        binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], original.binding_id))
        exported = await test_client.post(
            grant_path,
            json={
                "binding_id": binding.id,
                "binding_generation": binding.generation,
                "binding_revision": binding.revision,
                "cell_id": original.cell_id,
                "consumer": original.consumer,
                "purpose": "export",
            },
            headers={**two_sources["headers"], "Idempotency-Key": "export-" + binding.id},
        )
        assert exported.status_code == 201, exported.text
        renewed = await test_client.post(
            grant_path,
            json={
                "binding_id": binding.id,
                "binding_generation": binding.generation,
                "binding_revision": binding.revision,
                "cell_id": original.cell_id,
                "consumer": original.consumer,
                "purpose": "export",
            },
            headers={**two_sources["headers"], "Idempotency-Key": "renew-export-" + binding.id},
        )
        assert renewed.status_code == 201, renewed.text
        renewed_grants.add(renewed.json()["id"])
    continuation = await test_client.post(path + "/export", json=lease)
    assert continuation.status_code == 200, continuation.text
    assert continuation.json()["receipt"] == receipt
    assert len(continuation.json()["contexts"]) == 2
    assert {item["grant_id"] for item in continuation.json()["contexts"]} == renewed_grants
    renewed = await test_client.post(path + "/export", json=lease)
    assert renewed.status_code == 200
    assert renewed.json()["receipt"] == continuation.json()["receipt"]
    assert renewed.json()["contexts"] == continuation.json()["contexts"]
    assert renewed.json()["publication_token"] != continuation.json()["publication_token"]
    authority = path + "/publication-authority"
    token = renewed.json()["publication_token"]
    forged_token = ("A" if token[0] != "A" else "B") + token[1:]
    for authorization in (None, "Basic " + token, "Bearer short", "Bearer " + forged_token):
        headers = {"Authorization": authorization} if authorization else {}
        denied = await test_client.post(authority, headers=headers)
        assert denied.status_code == 401, denied.text
        assert denied.json()["detail"] == {"code": "publication_unauthorized"}
    db_session.add(Organization(id="foreign-tenant", name="Independent synthetic tenant"))
    await db_session.commit()
    for foreign_authority in (
        authority.replace(two_sources["tenant"], "foreign-tenant"),
        path.rsplit("/", 1)[0] + "/foreign-job/publication-authority",
    ):
        denied = await test_client.post(foreign_authority, headers={"Authorization": "Bearer " + token})
        assert denied.status_code == 401, denied.text
        assert denied.json()["detail"] == {"code": "publication_unauthorized"}
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + continuation.json()["publication_token"]})).status_code == 401
    authorized = await test_client.post(authority, headers={"Authorization": "Bearer " + renewed.json()["publication_token"]})
    assert authorized.status_code == 200, authorized.text
    assert set(authorized.json()["source_bindings"]) == set(authorized.json()["source_keys"])
    original_grants = [
        await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], grant_id)) for grant_id in two_sources["body"]["grant_ids"]
    ]
    assert {pin["id"] for pin in authorized.json()["source_bindings"].values()} == {grant.binding_id for grant in original_grants}
    job = await db_session.get(ProductOperation, (two_sources["tenant"], path.rsplit("/", 1)[-1]))
    collection_child = await db_session.get(ProductOperation, (two_sources["tenant"], job.request["children"][0]))
    collection_child.state = "failed"
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + token})).status_code == 403
    collection_child.state = "succeeded"
    collection_child.receipt = {**receipt, "items": 1}
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + token})).status_code == 403
    collection_child.receipt = receipt
    original_children = job.request["children"]
    job.request = {**job.request, "children": original_children[:1]}
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + token})).status_code == 403
    job.request = {**job.request, "children": original_children}
    await db_session.commit()
    export_child = await db_session.get(ProductOperation, (two_sources["tenant"], job.request["export_children"][1]))
    export_request = dict(export_child.request)
    export_child.request = {**export_request, "collection_grant_id": job.request["grant_ids"][0]}
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + token})).status_code == 403
    export_child.request = export_request
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + token})).status_code == 200
    job.request = {**job.request, "pipeline_publication_required": True}
    await db_session.commit()
    pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": continuation.json()["cell_id"]})
    assert pickup.status_code == 200 and pickup.json()["job"]["recovery"] is True
    assert pickup.json()["job"]["receipt"] == receipt
    acknowledged = await test_client.post(path + "/published", json={**lease, "dataset_version": "c" * 64})
    assert acknowledged.status_code == 200, acknowledged.text
    pickup = await test_client.post("/internal/v1/collection-jobs/pickup", json={"cell_id": continuation.json()["cell_id"]})
    assert pickup.status_code == 200 and pickup.json()["job"] is None
    handles = []
    for requested in continuation.json()["contexts"]:
        resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)
        assert resolved.status_code == 201, resolved.text
        handle = resolved.json()["handle"]
        handles.append(handle)
        current = await test_client.get("/internal/v1/connector-contexts/" + handle)
        assert current.status_code == 200, current.text
        assert current.json()["purpose"] == "export"
        assert (
            await test_client.get("/internal/v1/connector-contexts/" + handle + "/page", params={"kind": "repository", "page": 1, "limit": 100})
        ).status_code == 409
    first_export = await db_session.get(ProductOperation, (two_sources["tenant"], continuation.json()["contexts"][0]["operation_id"]))
    delegation = await db_session.get(CredentialServiceDelegation, first_export.request["delegation_id"])
    if boundary == "delegation_revoked":
        delegation.revoked_at = datetime.now(UTC)
        await db_session.commit()
        assert (await test_client.post(authority, headers={"Authorization": "Bearer " + renewed.json()["publication_token"]})).status_code == 403
        assert (await test_client.get("/internal/v1/connector-contexts/" + handles[0])).status_code == 404
        assert (await test_client.post(path + "/export", json=lease)).status_code == 404
        delegation.expires_at = first_export.expires_at = first_export.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        assert (await test_client.post(path + "/export", json=lease)).status_code == 409
        return
    if boundary == "continuation_expired":
        old_revision = delegation.revision
        delegation.expires_at = first_export.expires_at = first_export.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        assert (await test_client.post(authority, headers={"Authorization": "Bearer " + renewed.json()["publication_token"]})).status_code == 403
        recovered = await test_client.post(path + "/export", json=lease)
        assert recovered.status_code == 200, recovered.text
        assert recovered.json()["receipt"] == receipt
        requested = recovered.json()["contexts"][0]
        assert requested["delegation_revision"] == old_revision + 1
        assert requested["operation_id"] == first_export.id
        assert requested["attempt_id"] != continuation.json()["contexts"][0]["attempt_id"]
        assert (await test_client.get("/internal/v1/connector-contexts/" + handles[0])).status_code == 404
        assert _aware(first_export.expires_at) <= _aware(job.expires_at)
        assert _aware(first_export.expires_at) <= datetime.now(UTC) + timedelta(minutes=10)
        assert (await test_client.post(authority, headers={"Authorization": "Bearer " + renewed.json()["publication_token"]})).status_code == 401
        assert (await test_client.post(authority, headers={"Authorization": "Bearer " + recovered.json()["publication_token"]})).status_code == 200
        resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)
        assert resolved.status_code == 201, resolved.text
        assert (
            await test_client.get(
                "/internal/v1/connector-contexts/" + resolved.json()["handle"] + "/page", params={"kind": "repository", "page": 1, "limit": 100}
            )
        ).status_code == 409
        job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        await db_session.commit()
        assert (await test_client.post(path + "/export", json=lease)).status_code == 409
        assert (await test_client.post(authority, headers={"Authorization": "Bearer " + recovered.json()["publication_token"]})).status_code == 401
        return
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], first_export.request["collection_grant_id"]))
    grant.state = "revoked"
    await db_session.commit()
    assert (await test_client.post(authority, headers={"Authorization": "Bearer " + renewed.json()["publication_token"]})).status_code == 403
    assert (
        await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], first_export.request["collection_grant_id"]), populate_existing=True)
    ).state == "revoked"
    assert (await test_client.get("/internal/v1/connector-contexts/" + handles[0])).status_code == 409
    assert (await test_client.post(path + "/export", json=lease)).status_code == 409


@pytest.mark.asyncio
async def test_foreign_service_cannot_create_export_continuation(test_client, db_session, two_sources, app):
    _, path, claim = await admit(test_client, two_sources)
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    assert (
        await test_client.post(
            path + "/finish",
            json={**lease, "state": "succeeded", "batch_id": "12345678-1234-1234-1234-123456789abc", "content_digest": "a" * 64, "items": 0},
        )
    ).status_code == 200
    original_identity = app.dependency_overrides[verify_internal_or_irsa]

    async def foreign_identity(request: Request):
        request.state.token_context = two_sources["service"].model_copy(update={"agent_registry_id": "foreign-worker"})

    app.dependency_overrides[verify_internal_or_irsa] = foreign_identity
    try:
        assert (await test_client.post(path + "/export", json=lease)).status_code == 404
    finally:
        app.dependency_overrides[verify_internal_or_irsa] = original_identity


@pytest.mark.asyncio
async def test_off_creates_no_job_and_revocation_denies_renew(test_client, db_session, two_sources, monkeypatch):
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "false")
    response = await test_client.post(two_sources["path"], json=two_sources["body"], headers=two_sources["headers"])
    assert response.status_code == 503
    assert not (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSources"))).all()
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "true")
    _, path, claim = await admit(test_client, two_sources)
    revoked_context = next(context for context in claim["contexts"] if context["grant_id"] == two_sources["body"]["grant_ids"][0])
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=revoked_context)
    assert resolved.status_code == 201, resolved.text
    child = await db_session.get(ProductOperation, (two_sources["tenant"], revoked_context["operation_id"]), populate_existing=True)
    assert child.request["read_count"] == 0
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], two_sources["body"]["grant_ids"][0]))
    grant.state = "revoked"
    await db_session.commit()
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 409
    await db_session.refresh(child)
    assert child.request["read_count"] == 0
    page = await test_client.get(
        f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page", params={"kind": "issue", "page": 1, "limit": claim["page_size"]}
    )
    assert page.status_code == 409 and "payload" not in page.json()
    await db_session.refresh(child)
    assert child.request["read_count"] == 0
    assert (await test_client.post(path + "/finish", json={**lease, "state": "failed"})).status_code == 200


@pytest.mark.asyncio
async def test_disabled_after_claim_denies_renew_and_provider_read(test_client, db_session, two_sources, monkeypatch):
    _, path, claim = await admit(test_client, two_sources)
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim["contexts"][0])
    assert resolved.status_code == 201, resolved.text
    monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "false")
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 503
    disabled_page = await test_client.get(
        f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page", params={"kind": "issue", "page": 1, "limit": claim["page_size"]}
    )
    assert disabled_page.status_code == 503 and "payload" not in disabled_page.json()
    child = await db_session.get(ProductOperation, (two_sources["tenant"], claim["contexts"][0]["operation_id"]), populate_existing=True)
    assert child.request["read_count"] == 0


@pytest.mark.asyncio
async def test_expired_lease_reclaims_with_new_fence(test_client, db_session, two_sources):
    created, path, first = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    second = await test_client.post(path + "/claim", json={"claim_key": "successor_worker_1234"})
    assert second.status_code == 200, second.text
    assert second.json()["lease_fence"] == first["lease_fence"] + 1
    assert second.json()["attempt_id"] != first["attempt_id"]
    assert datetime.fromisoformat(second.json()["attempt_started_at"]) > datetime.fromisoformat(first["attempt_started_at"])
    stale = await test_client.post(path + "/finish", json={"attempt_id": first["attempt_id"], "lease_fence": first["lease_fence"], "state": "failed"})
    assert stale.status_code == 409


@pytest.mark.asyncio
async def test_reclaimed_lease_finishes_original_sealed_batch_once(test_client, db_session, two_sources):
    created, path, original = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    reclaimed = await test_client.post(path + "/claim", json={"claim_key": "replacement_worker_claim_1234"})
    assert reclaimed.status_code == 200, reclaimed.text
    successor = reclaimed.json()
    assert successor["attempt_id"] != original["attempt_id"]
    identity = hashlib.sha256((created["job_id"] + "\x00" + original["attempt_id"]).encode()).hexdigest()[:32]
    batch_id = f"{identity[:8]}-{identity[8:12]}-{identity[12:16]}-{identity[16:20]}-{identity[20:]}"
    receipt = {"batch_id": batch_id, "batch_attempt_id": original["attempt_id"], "items": 2, "content_digest": "a" * 64}
    lease = {key: successor[key] for key in ("attempt_id", "lease_fence")}
    finish = {**lease, "state": "succeeded", **receipt}
    assert (await test_client.post(path + "/finish", json={**finish, "batch_id": successor["attempt_id"]})).status_code == 422
    assert (await test_client.post(path + "/finish", json={**lease, "attempt_id": original["attempt_id"], "state": "failed"})).status_code == 409
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    readback = await test_client.post(path + "/receipt", json={"claim_key": "replacement_worker_claim_1234"})
    assert readback.status_code == 200 and readback.json()["receipt"] == receipt
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]), populate_existing=True)
    assert job.attempt_count == 2 and job.state == "succeeded" and job.receipt == receipt
    assert (await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})).status_code == 409


@pytest.mark.asyncio
async def test_historic_active_claim_cannot_invent_attempt_start(test_client, db_session, two_sources):
    created, path, first = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.request = {key: value for key, value in job.request.items() if key != "attempt_started_at"}
    await db_session.commit()
    replay = await test_client.post(path + "/claim", json={"claim_key": "fixture_worker_claim_1234"})
    assert replay.status_code == 409 and replay.json()["detail"]["code"] == "collection_attempt_start_unavailable"
    await db_session.refresh(job)
    assert job.attempt_count == first["lease_fence"] and "attempt_started_at" not in job.request


@pytest.mark.asyncio
async def test_installation_dispute_denies_existing_work(test_client, db_session, two_sources):
    _, path, claim = await admit(test_client, two_sources)
    two_sources["installation"].ownership_disputed = True
    await db_session.commit()
    response = await test_client.post(path + "/renew", json={key: claim[key] for key in ("attempt_id", "lease_fence")})
    assert response.status_code in (404, 409), response.text


@pytest.mark.asyncio
async def test_expired_job_retires_children_and_delegation(test_client, db_session, two_sources):
    created, path, _ = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    response = await test_client.post(path + "/claim", json={"claim_key": "expired_worker_claim_1234"})
    assert response.status_code == 409
    await db_session.refresh(job)
    assert job.state == "expired"
    assert all(grant.revoked_at is not None for grant in (await db_session.scalars(select(CredentialServiceDelegation))).all())


@pytest.mark.asyncio
async def test_removed_delegation_denies_renew_but_allows_failure_receipt(test_client, db_session, two_sources):
    _, path, claim = await admit(test_client, two_sources)
    delegation = await db_session.scalar(select(CredentialServiceDelegation))
    await db_session.delete(delegation)
    await db_session.commit()
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 409
    assert (await test_client.post(path + "/finish", json={**lease, "state": "failed"})).status_code == 200


@pytest.mark.asyncio
async def test_terminal_receipt_recovery_preserves_retired_authority(test_client, db_session, two_sources, app):
    from src.products.models import ConnectorOperationContext

    created, path, claim = await admit(test_client, two_sources)
    for requested in claim["contexts"]:
        assert (await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)).status_code == 201
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    receipt = {"content_digest": "a" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 5}
    finish = {**lease, "state": "succeeded", **receipt}
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    assert (await test_client.post(path + "/finish", json={**finish, "items": 6})).status_code == 409
    assert (await test_client.post(path + "/finish", json=finish)).status_code == 200
    jobs = (
        await db_session.scalars(
            select(ProductOperation)
            .where(ProductOperation.id.in_([created["job_id"], *[requested["operation_id"] for requested in claim["contexts"]]]))
            .execution_options(populate_existing=True)
        )
    ).all()
    assert len(jobs) == 3 and all(job.state == "succeeded" and job.receipt == receipt for job in jobs)
    contexts = (await db_session.scalars(select(ConnectorOperationContext).execution_options(populate_existing=True))).all()
    delegations = (await db_session.scalars(select(CredentialServiceDelegation).execution_options(populate_existing=True))).all()
    assert len(contexts) == 2 and all(context.revoked_at for context in contexts)
    assert len(delegations) == 2 and all(delegation.revoked_at for delegation in delegations)
    retired = [(entry.id, entry.revoked_at) for entry in [*contexts, *delegations]]
    job = next(job for job in jobs if job.id == created["job_id"])
    job.lease_until = job.expires_at = datetime.now(UTC) - timedelta(days=1)
    await db_session.commit()
    original = {"claim_key": "fixture_worker_claim_1234"}
    for _ in range(2):
        recovered = await test_client.post(path + "/receipt", json=original)
        assert recovered.status_code == 200, recovered.text
        assert recovered.headers["Cache-Control"] == "no-store"
        assert recovered.json() == {
            "job_id": created["job_id"],
            "tenant_id": two_sources["tenant"],
            "state": "succeeded",
            **lease,
            "receipt": receipt,
            "publication_required": False,
            "story_history": False,
        }
    assert (await test_client.post(path + "/claim", json=original)).status_code == 409
    assert (await test_client.post(path + "/renew", json=lease)).status_code == 409
    assert (await test_client.post(path + "/receipt", json={"claim_key": "different_worker_claim"})).status_code == 404
    assert (await test_client.post(path.replace(two_sources["tenant"], "different-tenant") + "/receipt", json=original)).status_code == 404
    for requested in claim["contexts"]:
        assert (await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)).status_code != 201
    for entry, snapshot in zip([*contexts, *delegations], retired):
        await db_session.refresh(entry)
        assert (entry.id, entry.revoked_at) == snapshot
    await db_session.refresh(job)
    assert (job.lease_owner, job.attempt_count, job.receipt) == (claim["attempt_id"], claim["lease_fence"], receipt)

    async def wrong_consumer(request: Request):
        request.state.token_context = two_sources["service"].model_copy(update={"agent_registry_id": "different-worker"})

    app.dependency_overrides[verify_internal_or_irsa] = wrong_consumer
    assert (await test_client.post(path + "/receipt", json=original)).status_code == 404


@pytest.mark.asyncio
async def test_receipt_probe_does_not_claim_or_extend_running_work(test_client, db_session, two_sources):
    created, path, claim = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]), populate_existing=True)
    before = (job.lease_owner, job.attempt_count, job.lease_until)
    successor = {"claim_key": "successor_worker_1234"}
    probe = await test_client.post(path + "/receipt", json=successor)
    assert probe.status_code == 200 and probe.json()["state"] == "running" and probe.json()["receipt"] is None
    assert "attempt_id" not in probe.json() and "lease_fence" not in probe.json()
    await db_session.refresh(job)
    assert (job.lease_owner, job.attempt_count, job.lease_until) == before
    assert (await test_client.post(path + "/claim", json=successor)).status_code == 409
    job.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db_session.commit()
    assert (await test_client.post(path + "/receipt", json=successor)).json()["receipt"] is None
    reclaimed = await test_client.post(path + "/claim", json=successor)
    assert reclaimed.status_code == 200 and reclaimed.json()["lease_fence"] == claim["lease_fence"] + 1


@pytest.mark.asyncio
@pytest.mark.parametrize("metadata", [{"items": 5}, {"batch_id": "12345678-1234-1234-1234-123456789abc"}, {"items": -1}])
async def test_finish_rejects_partial_receipt(test_client, two_sources, metadata):
    _, path, claim = await admit(test_client, two_sources)
    lease = {key: claim[key] for key in ("attempt_id", "lease_fence")}
    response = await test_client.post(path + "/finish", json={**lease, "state": "succeeded", "content_digest": "a" * 64, **metadata})
    assert response.status_code == 422


@pytest.mark.asyncio
@pytest.mark.parametrize("providers", (None, ("gitlab", "jenkins"), ("gitlab", "gitlab")))
async def test_go_worker_recovers_lost_committed_finish_response(test_client, db_session, two_sources, monkeypatch, providers):
    from src.products.models import ConnectorOperationContext

    binary = os.getenv("DEVLAKE_S03_RECOVERY_TEST_BINARY")
    if not binary:
        pytest.skip("requires pinned Go worker recovery test binary")
    if providers is not None:
        await configure_pipeline_grants(db_session, two_sources, monkeypatch, providers)
    created, path, claim = await admit(test_client, two_sources)
    for requested in claim["contexts"]:
        assert (await test_client.post("/internal/v1/connector-contexts/resolve", json=requested)).status_code == 201
    loop = asyncio.get_running_loop()
    requests = []
    failures = []

    class GatewayBridge(BaseHTTPRequestHandler):
        def do_POST(self):
            try:
                assert self.path in (path + "/finish", path + "/receipt")
                payload = self.rfile.read(int(self.headers["Content-Length"]))
                forwarded = asyncio.run_coroutine_threadsafe(test_client.post(self.path, json=json.loads(payload)), loop).result(timeout=20)
                assert forwarded.status_code == 200, forwarded.text
                requests.append((self.path, json.loads(payload), forwarded.json()))
                if self.path.endswith("/finish"):
                    self.close_connection = True
                    return
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(forwarded.content)))
                self.end_headers()
                self.wfile.write(forwarded.content)
            except Exception as error:
                failures.append(str(error))
                self.send_error(500)

        def log_message(self, format, *args):
            pass

    server = HTTPServer(("127.0.0.1", 0), GatewayBridge)
    thread = Thread(target=server.serve_forever, daemon=True)
    thread.start()
    process = None
    try:
        fixture = {
            "url": f"http://127.0.0.1:{server.server_port}",
            "claim_key": "fixture_worker_claim_1234",
            "claim": claim,
            "publication_required": providers is not None,
        }
        process = await asyncio.create_subprocess_exec(
            binary,
            "-test.run=^TestGatewayCommittedReceiptRecovery$",
            "-test.v",
            "-test.timeout=60s",
            env={**os.environ, "DEVLAKE_S03_RECOVERY_FIXTURE": json.dumps(fixture)},
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.STDOUT,
        )
        output, _ = await asyncio.wait_for(process.communicate(), timeout=90)
        assert process.returncode == 0, output.decode()
        assert b"--- PASS: TestGatewayCommittedReceiptRecovery" in output
        assert failures == []
        assert [entry[0] for entry in requests] == [path + "/finish", path + "/receipt", path + "/receipt"]
        receipt = {key: requests[0][1][key] for key in ("batch_id", "content_digest", "items")}
        for _, _, recovered in requests[1:]:
            assert recovered["receipt"] == receipt
            assert recovered["publication_required"] is (providers is not None)
            assert recovered["attempt_id"] == claim["attempt_id"] and recovered["lease_fence"] == claim["lease_fence"]
        job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]), populate_existing=True)
        assert job.state == "succeeded" and job.receipt == receipt and job.attempt_count == 1
        contexts = (await db_session.scalars(select(ConnectorOperationContext).execution_options(populate_existing=True))).all()
        delegations = (await db_session.scalars(select(CredentialServiceDelegation).execution_options(populate_existing=True))).all()
        assert len(contexts) == 2 and all(context.revoked_at for context in contexts)
        assert len(delegations) == 2 and all(delegation.revoked_at for delegation in delegations)
        assert (await test_client.post(path + "/claim", json={"claim_key": fixture["claim_key"]})).status_code == 409
    finally:
        if process is not None and process.returncode is None:
            process.kill()
            await process.wait()
        server.shutdown()
        server.server_close()
        thread.join(timeout=5)


@pytest.mark.asyncio
async def test_human_collection_observer_reads_terminal_receipt_without_worker_claim(test_client, db_session, two_sources):
    created, worker_path, claim = await admit(test_client, two_sources)
    observer_path = two_sources["path"] + "/" + created["job_id"]
    running = await test_client.get(observer_path)
    assert running.status_code == 200, running.text
    assert running.headers["Cache-Control"] == "no-store"
    created_at = datetime.fromisoformat(running.json()["created_at"])
    assert created_at.tzinfo is not None
    assert running.json() == {
        "job_id": created["job_id"],
        "tenant_id": two_sources["tenant"],
        "product_id": observer_path.split("/")[3],
        "project_id": observer_path.split("/")[5],
        "created_at": created_at.isoformat(),
        "state": "running",
        "receipt": None,
        "cell_id": "cell-one",
        "attempt_id": claim["attempt_id"],
        "lease_fence": claim["lease_fence"],
        "attempt_started_at": claim["attempt_started_at"],
    }
    assert "claim_key" not in running.text and "children" not in running.text
    receipt = {"content_digest": "a" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 5}
    lease = {"attempt_id": claim["attempt_id"], "lease_fence": claim["lease_fence"]}
    finished = await test_client.post(worker_path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert finished.status_code == 200, finished.text
    observed = await test_client.get(observer_path)
    assert observed.status_code == 200, observed.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    expected_sources = []
    for grant_id in job.request["grant_ids"]:
        grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], grant_id))
        binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
        expected_sources.append(
            {
                "tool": binding.provider,
                "connection_id": binding.installation_id or binding.credential_id,
                "scope": binding.native_id,
                "binding_id": binding.id,
                "generation": binding.generation,
                "revision": binding.revision,
            }
        )
    assert observed.json() == {
        **running.json(),
        **lease,
        "attempt_started_at": claim["attempt_started_at"],
        "completed_at": _aware(job.completed_at).isoformat(),
        "state": "succeeded",
        "receipt": receipt,
        "selected_sources": sorted(expected_sources, key=lambda source: source["tool"]),
    }
    assert "claim_key" not in observed.text and "children" not in observed.text
    assert created_at == _aware(job.created_at)
    assert datetime.fromisoformat(claim["attempt_started_at"]) <= _aware(job.completed_at)
    assert datetime.fromisoformat(observed.json()["completed_at"]) >= _aware(job.created_at)
    assert job.completed_at == job.updated_at
    repeated = await test_client.post(worker_path + "/finish", json={**lease, "state": "succeeded", **receipt})
    assert repeated.status_code == 200
    assert (await test_client.get(observer_path)).json()["completed_at"] == observed.json()["completed_at"]


@pytest.mark.asyncio
async def test_legacy_collection_receipt_remains_readable_without_source_pins(test_client, db_session, two_sources):
    created, worker_path, claim = await admit(test_client, two_sources)
    receipt = {"content_digest": "b" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 2}
    finished = await test_client.post(
        worker_path + "/finish",
        json={
            "attempt_id": claim["attempt_id"],
            "lease_fence": claim["lease_fence"],
            "state": "succeeded",
            **receipt,
        },
    )
    assert finished.status_code == 200, finished.text
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.request = {key: value for key, value in job.request.items() if key != "source_pins_version"}
    for child_id in job.request["children"]:
        child = await db_session.get(ProductOperation, (two_sources["tenant"], child_id))
        child.request = {key: value for key, value in child.request.items() if key != "binding_revision"}
    await db_session.commit()
    path = two_sources["path"] + "/" + created["job_id"]
    observed = await test_client.get(path)
    assert observed.status_code == 200, observed.text
    assert observed.json()["receipt"] == receipt
    assert "selected_sources" not in observed.json()
    job.completed_at = None
    await db_session.commit()
    historical = await test_client.get(path)
    assert historical.status_code == 200
    assert "completed_at" not in historical.json()
    child = await db_session.get(ProductOperation, (two_sources["tenant"], job.request["children"][0]))
    original_request = child.request
    duplicate_type = "tracker" if original_request["source_ref"]["record_type"] == "repository" else "repository"
    child.request = {**original_request, "source_ref": {**original_request["source_ref"], "record_type": duplicate_type}}
    await db_session.commit()
    assert (await test_client.get(path)).status_code == 404
    child.request = original_request
    await db_session.commit()
    job.request = {**job.request, "source_pins_version": 1}
    await db_session.commit()
    assert (await test_client.get(path)).status_code == 404
    job.request = {**job.request, "source_pins_version": True}
    flag_modified(job, "request")
    await db_session.commit()
    assert (await test_client.get(path)).status_code == 404


@pytest.mark.asyncio
async def test_human_collection_observer_refuses_foreign_or_worker_scope(test_client, two_sources, app):
    from src.auth.dependencies import get_current_user

    created, _, claim = await admit(test_client, two_sources)
    observer_path = two_sources["path"] + "/" + created["job_id"]
    assert (await test_client.get(observer_path + "-other")).status_code == 404
    assert (await test_client.get(observer_path.replace("/projects/", "/projects/other-", 1))).status_code == 404
    assert (await test_client.get(observer_path.replace("/products/", "/products/other-", 1))).status_code == 404
    child_path = two_sources["path"] + "/" + claim["contexts"][0]["operation_id"]
    assert (await test_client.get(child_path)).status_code == 404
    app.dependency_overrides[get_current_user] = lambda: two_sources["service"]
    assert (await test_client.get(observer_path)).status_code == 404


@pytest.mark.asyncio
async def test_collection_receipt_is_visible_to_separate_current_team_observer(test_client, db_session, two_sources, source_member, app):
    from src.auth.dependencies import get_current_user
    from src.shared.models.organization import User
    from tests.products.membership import add_team_member

    created, worker_path, claim = await admit(test_client, two_sources)
    receipt = {"content_digest": "b" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 3}
    finished = await test_client.post(
        worker_path + "/finish",
        json={
            "attempt_id": claim["attempt_id"],
            "lease_fence": claim["lease_fence"],
            "state": "succeeded",
            **receipt,
        },
    )
    assert finished.status_code == 200, finished.text
    observer = source_member.model_copy(update={"user_id": "separate-human-observer"})
    db_session.add(User(id=observer.user_id, org_id=observer.org_id, team_id=observer.team_id, email="observer@example.test", user_kind="human"))
    membership = await add_team_member(db_session, observer)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: observer
    observer_path = two_sources["path"] + "/" + created["job_id"]
    observed = await test_client.get(observer_path)
    assert observed.status_code == 200, observed.text
    assert observed.json()["receipt"] == receipt
    assert observed.json()["attempt_id"] == claim["attempt_id"]
    assert {source["tool"] for source in observed.json()["selected_sources"]} == {"github", "jira"}
    assert "grant_ids" not in observed.text and "delegation_id" not in observed.text
    await db_session.delete(membership)
    await db_session.commit()
    assert (await test_client.get(observer_path)).status_code == 404


@pytest.mark.asyncio
async def test_collection_observer_refuses_job_without_selected_cell(test_client, db_session, two_sources):
    created, _, _ = await admit(test_client, two_sources)
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    job.request = {**job.request, "cell_id": None}
    await db_session.commit()
    observer_path = two_sources["path"] + "/" + created["job_id"]
    assert (await test_client.get(observer_path)).status_code == 404


@pytest.mark.asyncio
async def test_collection_observer_refuses_incomplete_or_reassigned_job_sources(test_client, db_session, two_sources):
    created, worker_path, claim = await admit(test_client, two_sources)
    receipt = {"content_digest": "b" * 64, "batch_id": "12345678-1234-1234-1234-123456789abc", "items": 2}
    finished = await test_client.post(
        worker_path + "/finish",
        json={
            "attempt_id": claim["attempt_id"],
            "lease_fence": claim["lease_fence"],
            "state": "succeeded",
            **receipt,
        },
    )
    assert finished.status_code == 200, finished.text
    path = two_sources["path"] + "/" + created["job_id"]
    assert (await test_client.get(path)).status_code == 200
    job = await db_session.get(ProductOperation, (two_sources["tenant"], created["job_id"]))
    child = await db_session.get(ProductOperation, (two_sources["tenant"], job.request["children"][0]))
    original_job = dict(job.request)
    original_child = dict(child.request)
    for change in ("duplicate_children", "duplicate_grant", "other_job", "missing_source", "missing_revision", "false_revision"):
        if change == "duplicate_children":
            job.request = {**original_job, "children": [original_job["children"][0]] * 2}
        elif change == "duplicate_grant":
            job.request = {**original_job, "grant_ids": [original_job["grant_ids"][0]] * 2}
        elif change == "other_job":
            child.request = {**original_child, "job_id": "unrelated-job"}
        elif change == "missing_source":
            child.request = {**original_child, "source_ref": None}
        elif change == "missing_revision":
            child.request = {key: value for key, value in original_child.items() if key != "binding_revision"}
        else:
            child.request = {**original_child, "binding_revision": True}
            flag_modified(child, "request")
        await db_session.commit()
        assert (await test_client.get(path)).status_code == 404, change
        job.request, child.request = dict(original_job), dict(original_child)
        await db_session.commit()
    for field in ("record_type", "source_connection_id", "record_id", "tenant_id", "project_id"):
        child.request = {**original_child, "source_ref": {**original_child["source_ref"], field: "unrelated"}}
        await db_session.commit()
        assert (await test_client.get(path)).status_code == 404, field
        child.request = dict(original_child)
        await db_session.commit()
