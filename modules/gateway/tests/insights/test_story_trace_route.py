"""The mounted Product trace route releases only currently scoped worker rows."""

import asyncio
import base64
import hashlib
import io
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError

import httpx
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from starlette.concurrency import run_in_threadpool

from src.insights_results import routes
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation, UserCredential
from tests.insights import test_pipeline_route
from tests.products import test_i07_api

member = test_i07_api.member
preparation_selection = test_pipeline_route.preparation_selection


def mounted_authority(app, actor=None):
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "modules/insights/emitter"))
    from modules.insights.emitter.registry_runtime import GatewayAuthority

    original_client = httpx.AsyncClient

    def opener(request, timeout):
        if request.full_url == "https://gateway.example/auth/me" and actor is not None:
            return io.BytesIO(json.dumps({"org_id": actor.org_id, "user_id": actor.user_id}).encode())

        async def mounted():
            async with original_client(transport=httpx.ASGITransport(app=app), base_url="https://gateway.example") as client:
                return await client.get(request.full_url, headers={"Authorization": request.get_header("Authorization")})

        answer = asyncio.run(mounted())
        if answer.status_code != 200:
            raise HTTPError(request.full_url, answer.status_code, "denied", {}, None)
        return io.BytesIO(answer.content)

    return GatewayAuthority("https://gateway.example", opener=opener)


@pytest.mark.asyncio
async def test_native_authority_expires_and_revokes(test_client, db_session, member, preparation_selection, app):
    product_id, project_id, bindings = preparation_selection
    endpoint = f"/engineering-insights/v2/projects/{project_id}/native-lineage-authority"
    query = {"product_id": product_id}
    headers = test_i07_api.HEADERS
    assert (await test_client.get(endpoint, params=query, headers=headers)).status_code == 403
    grant = CredentialServiceDelegation(
        id="native-trace-grant",
        tenant_id=member.org_id,
        credential_id=bindings[0].credential_id,
        service_id="worker",
        product_id=product_id,
        project_id=project_id,
        created_by=member.user_id,
        operations=["product:read"],
        sources=["adp.delivery"],
        capabilities=[],
        visibility="restricted",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(grant)
    await db_session.commit()
    assert (await test_client.get(endpoint, params=query, headers=headers)).json() == {"authorized": True}
    assert (await test_client.get(endpoint, params={**query, "source": "adp.usage"}, headers=headers)).status_code == 403
    assert (await test_client.get(endpoint, params={**query, "source": "other"}, headers=headers)).status_code == 403
    grant.sources = ["adp.delivery", "adp.usage"]
    await db_session.commit()
    assert (await test_client.get(endpoint, params={**query, "source": "adp.usage"}, headers=headers)).json() == {"authorized": True}
    authority = mounted_authority(app)
    actor = {"org_id": member.org_id, "user_id": member.user_id}
    token = "fixture-token"
    assert await run_in_threadpool(authority.grant, token, actor, member.org_id, project_id, product_id, "adp.usage")
    assert await run_in_threadpool(authority.grant, token, actor, member.org_id, project_id, product_id, "adp.delivery")
    assert (await test_client.get(endpoint, params=query, headers=headers)).headers["Cache-Control"] == "no-store"
    grant.revoked_at = datetime.now(UTC)
    await db_session.commit()
    assert (await test_client.get(endpoint, params=query, headers=headers)).status_code == 403
    assert (await test_client.get(endpoint, params={**query, "source": "adp.usage"}, headers=headers)).status_code == 403
    assert not await run_in_threadpool(authority.grant, token, actor, member.org_id, project_id, product_id, "adp.usage")


@pytest.mark.asyncio
async def test_native_story_reaches_mounted_gateway_from_real_worker(test_client, db_session, member, monkeypatch, preparation_selection, app):
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "modules/insights/tests"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "modules/insights/worker"))
    from modules.insights.adapters.story_history import map_records
    from modules.insights.tests.test_catalog_contract import BUCKET, CommittedAdmissions
    from modules.insights.tests.test_pipeline_publication import MemoryStorage
    from modules.insights.tests.test_story_history import native
    from modules.insights.worker.dataset_runtime import dataset_router
    from modules.insights.worker.story_trace import trace_router

    product_id, project_id, bindings = preparation_selection
    binding = bindings[0]
    binding.native_id = "42"
    binding.desired = {**binding.desired, "native_id": "42", "connection_ref": {"kind": "credential", "id": binding.credential_id}}
    credential = await db_session.get(UserCredential, binding.credential_id)
    credential.scopes = {**(credential.scopes or {}), "instance": "https://gitlab-one.example"}
    await db_session.commit()
    storage = MemoryStorage()
    sink = CommittedAdmissions(storage)
    admission_id = "a" * 64
    original = native("story_issue", 100)
    (record,) = map_records(
        [original],
        tenant_id=member.org_id,
        project_id=project_id,
        source_connection_id=binding.credential_id,
        source_system="gitlab",
        scope="42",
        observed_at="2026-11-21T14:03:00Z",
    )
    body = json.dumps(record).encode() + b"\n"
    key = sink._upload_prefix(member.org_id, project_id) + f"objects/{admission_id}/0"
    storage.put_object(Bucket=BUCKET, Key=key, Body=body, ContentType="application/x-ndjson")
    sha256 = hashlib.sha256(body).hexdigest()
    source = binding.credential_id
    profile = await test_client.get(f"/v1/products/{product_id}/projects/{project_id}", headers=test_i07_api.HEADERS)
    assert profile.status_code == 200, profile.text
    binding_page = await test_client.get(f"/v1/products/{product_id}/projects/{project_id}/bindings", headers=test_i07_api.HEADERS)
    assert binding_page.status_code == 200, binding_page.text
    assert any(item.get("selection", {}).get("connection_ref", {}).get("id") == source for item in binding_page.json()["items"])
    sink.sessions[member.org_id, project_id, admission_id] = (
        {
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
        },
        "etag",
    )
    sink.manifests[member.org_id, project_id, admission_id] = (
        {
            "tenant_id": member.org_id,
            "project_id": project_id,
            "receipt": {
                "admission_id": admission_id,
                "state": "admitted",
                "digest": hashlib.sha256(json.dumps([sha256], separators=(",", ":")).encode()).hexdigest(),
            },
            "source_revision": "source-r1",
            "policy_revision": "policy-r1",
            "sources": [source],
            "record_count": 1,
            "objects": [
                {
                    "key": key,
                    "sha256": sha256,
                    "size": len(body),
                    "record_count": 1,
                    "media_type": "application/x-ndjson",
                    "schema_version": "admission-v2",
                }
            ],
        },
        "etag",
    )

    worker = FastAPI()
    worker.include_router(dataset_router(mounted_authority(app, member), sink, enabled=lambda: True))
    worker.include_router(trace_router(mounted_authority(app, member), sink, enabled=lambda: True))
    headers = {**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"}
    published = TestClient(worker).post(
        "/internal/v2/datasets/publish",
        json={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "admission_ids": [admission_id],
            "generation": 1,
            "include_history": True,
        },
        headers=headers,
    )
    assert published.status_code == 200, published.text

    selected = {"source_connection_id": source, "source_system": "gitlab", "source_scope": "42", "native_number": "3"}
    token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "https://reader.example/internal/v2/stories")
    monkeypatch.setenv("INSIGHTS_PIPELINE_CURSOR_SECRET", "test-only-cursor-secret")
    direct = TestClient(worker).get(
        f"/internal/v2/stories/{token}/trace",
        params={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "start": "2026-11-01T00:00:00Z",
            "end": "2026-11-22T00:00:00Z",
            "repository_instance": "https://gitlab-one.example",
        },
        headers=headers,
    )
    assert direct.status_code == 200, direct.text
    instance_response = await test_client.get(
        f"/engineering-insights/v2/projects/{project_id}/repository-instance-authority",
        params={"product_id": product_id, "source_connection_id": source, "source_scope": "42"},
        headers=headers,
    )
    assert instance_response.status_code == 200, instance_response.text
    original_client = httpx.AsyncClient
    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.ASGITransport(app=worker), **kwargs))
    result = await test_client.get(
        f"/engineering-insights/v2/projects/{project_id}/stories/{token}/trace",
        params={"product_id": product_id, "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z"},
        headers=headers,
    )
    assert result.status_code == 200, result.text
    assert result.json()["dataset_version"] == published.json()["dataset_version"]
    foreign = TestClient(worker).get(
        f"/internal/v2/stories/{token}/trace",
        params={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "start": "2026-11-01T00:00:00Z",
            "end": "2026-11-22T00:00:00Z",
            "repository_instance": "https://gitlab-two.example",
        },
        headers=headers,
    )
    assert foreign.status_code == 403
    assert "nodes" not in foreign.text
    (node,) = result.json()["nodes"]
    assert (node["record_id"], node["event_time"], node["historical_membership"], node["native_sha256"]) == (
        "gitlab:42:story_issue:100",
        "2026-11-21T14:03:00Z",
        "unknown",
        record["native_sha256"],
    )
    binding.status = "revoked"
    await db_session.commit()
    revoked = TestClient(worker).get(
        f"/internal/v2/stories/{token}/trace",
        params={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "start": "2026-11-01T00:00:00Z",
            "end": "2026-11-22T00:00:00Z",
            "repository_instance": "https://gitlab-one.example",
        },
        headers=headers,
    )
    assert revoked.status_code == 403
    assert "nodes" not in revoked.text


@pytest.mark.asyncio
@pytest.mark.parametrize("visibility", ["same_page", "later_page", "outside_slice"])
async def test_shared_connection_requires_every_linked_repository(
    test_client, db_session, member, preparation_selection, app, monkeypatch, visibility
):
    root = Path(__file__).resolve().parents[4]
    sys.path[:0] = [str(root), str(root / "modules/insights/tests"), str(root / "modules/insights/worker")]
    from modules.insights.tests import test_catalog_contract as fixtures
    from modules.insights.tests.test_pipeline_publication import MemoryStorage
    from modules.insights.tests.test_report_evidence import JUNIT, context
    from modules.insights.worker.dataset_runtime import dataset_router
    from modules.insights.worker.story_trace import trace_router

    product_id, project_id, bindings = preparation_selection
    binding, linked_binding = bindings
    binding.native_id = "42"
    binding.desired = {**binding.desired, "native_id": "42", "connection_ref": {"kind": "credential", "id": binding.credential_id}}
    credential = await db_session.get(UserCredential, binding.credential_id)
    credential.scopes = {**(credential.scopes or {}), "instance": "https://gitlab-one.example"}
    await db_session.commit()
    for key, value in [("TENANT", member.org_id), ("PROJECT", project_id), ("PRODUCT", product_id)]:
        monkeypatch.setattr(fixtures, key, value)
    sink = fixtures.CommittedAdmissions(MemoryStorage())
    common = {
        "tenant_id": member.org_id,
        "project_id": project_id,
        "source_connection_id": binding.credential_id,
        "source_system": "gitlab",
        "record_revision": "revision-1",
        "event_time": "2026-11-02T00:00:00Z",
    }
    foreign = {
        **common,
        "source_scope": "43",
        "record_type": "commit",
        "record_id": "gitlab:43:commit:private-commit",
        "title": "retained private repository evidence",
        "event_time": "2026-10-01T00:00:00Z" if visibility == "outside_slice" else "2026-11-03T00:00:00Z",
    }
    story = {
        **common,
        "source_scope": "42",
        "native_id": "100",
        "native_number": "3",
        "record_type": "story_issue",
        "record_id": "gitlab:42:story_issue:100",
        "commit_ref": {field: foreign[field] for field in routes.results.projection.REFERENCE_FIELDS},
        "report": context("junit", JUNIT)["report"],
    }
    admission = sink.admit(1, [story, foreign], revision="retained-r1")
    manifest = sink.manifests[member.org_id, project_id, admission][0]
    manifest["sources"] = [binding.credential_id]
    attachment_key = sink._upload_prefix(member.org_id, project_id) + f"objects/{admission}/1"
    sink.client.put_object(Bucket=fixtures.BUCKET, Key=attachment_key, Body=JUNIT, ContentType="application/xml")
    manifest["objects"].append(
        {
            "key": attachment_key,
            "size": len(JUNIT),
            "sha256": story["report"]["sha256"],
            "record_count": 0,
            "schema_version": "report-evidence-v1",
            "media_type": "application/xml",
            "report": story["report"],
        }
    )
    manifest["receipt"]["digest"] = hashlib.sha256(
        json.dumps(
            [{"sha256": item["sha256"], "report": item.get("report")} for item in manifest["objects"]],
            sort_keys=True,
            separators=(",", ":"),
        ).encode()
    ).hexdigest()
    worker = FastAPI()
    authority = mounted_authority(app, member)
    worker.include_router(dataset_router(authority, sink, enabled=lambda: True))
    worker.include_router(trace_router(authority, sink, enabled=lambda: True))
    headers = {**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"}
    published = TestClient(worker).post(
        "/internal/v2/datasets/publish",
        json={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "admission_ids": [admission],
            "generation": 1,
            "include_history": True,
        },
        headers=headers,
    )
    assert published.status_code == 200, published.text
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "https://reader.example/internal/v2/stories")
    monkeypatch.setenv("INSIGHTS_PIPELINE_CURSOR_SECRET", "test-only-secret")
    original_client = httpx.AsyncClient
    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.ASGITransport(app=worker), **kwargs))
    selected = {"source_connection_id": binding.credential_id, "source_system": "gitlab", "source_scope": "42", "native_number": "3"}
    token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
    path = f"/engineering-insights/v2/projects/{project_id}/stories/{token}"
    params = {
        "product_id": product_id,
        "start": "2026-11-01T00:00:00Z",
        "end": "2026-11-22T00:00:00Z",
        "limit": 1 if visibility == "later_page" else 100,
    }
    denied = await test_client.get(path + "/trace", params=params, headers=headers)
    assert denied.status_code == 403, denied.text
    assert denied.json() == {"error": {"code": "access_denied", "message": "Story trace unavailable"}}

    linked_binding.provider = binding.provider
    linked_binding.kind = "repository"
    linked_binding.native_id = "43"
    linked_binding.credential_id = binding.credential_id
    linked_binding.desired = {**binding.desired, "native_id": "43"}
    await db_session.commit()
    allowed = await test_client.get(path + "/trace", params=params, headers=headers)
    assert allowed.status_code == 200, allowed.text
    assert {identity["record_id"] for identity in allowed.json()["dependency_identities"]} == {"42", "43"}
    if visibility == "same_page":
        assert {node["record_id"] for node in allowed.json()["nodes"]} == {story["record_id"], foreign["record_id"]}
        assert allowed.json()["edges"][0]["from"]["record_id"] == foreign["record_id"]
    else:
        assert [node["record_id"] for node in allowed.json()["nodes"]] == [story["record_id"]]
    evidence_token = allowed.json()["nodes"][0]["evidence_token"]
    evidence = await test_client.get(path + "/evidence/" + evidence_token, params=params, headers=headers)
    assert evidence.status_code == 200, evidence.text
    assert evidence.content == JUNIT
    if visibility == "later_page":
        cursor = allowed.json()["next_cursor"]
        page = await test_client.get(path + "/trace", params={**params, "cursor": cursor}, headers=headers)
        assert page.status_code == 200, page.text
        assert page.json()["nodes"][0]["record_id"] == foreign["record_id"]
        linked_binding.revision += 1
        await db_session.commit()
        stale = await test_client.get(path + "/trace", params={**params, "cursor": cursor}, headers=headers)
        assert stale.status_code == 409, stale.text
        assert stale.json()["error"]["code"] == "stale_cursor"
    linked_binding.unlinked_at = datetime.now(UTC)
    linked_binding.status = "unlinked"
    await db_session.commit()
    for endpoint in ("/trace", "/evidence/" + evidence_token):
        revoked = await test_client.get(path + endpoint, params=params, headers=headers)
        assert revoked.status_code == 403, revoked.text
        assert revoked.json() == {"error": {"code": "access_denied", "message": "Story trace unavailable"}}
    linked_binding.unlinked_at = None
    linked_binding.status = "healthy"
    await db_session.commit()

    async def revoke_before_release(request):
        async with original_client(transport=httpx.ASGITransport(app=worker)) as client:
            response = await client.send(request)
        if ("/evidence/" in request.url.path) == (visibility == "same_page"):
            linked_binding.unlinked_at = datetime.now(UTC)
            linked_binding.status = "unlinked"
            await db_session.commit()
        return response

    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.MockTransport(revoke_before_release), **kwargs))
    endpoint = "/evidence/" + evidence_token if visibility == "same_page" else "/trace"
    raced = await test_client.get(path + endpoint, params=params, headers=headers)
    assert raced.status_code == 403, raced.text
    assert "nodes" not in raced.text and JUNIT not in raced.content and foreign["title"] not in raced.text


@pytest.mark.asyncio
async def test_source_to_gateway_multi_producer_trace(
    test_client,
    db_session,
    member,
    monkeypatch,
    preparation_selection,
    tmp_path,
):
    sys.path.insert(0, str(Path(__file__).resolve().parents[4]))
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "modules/insights/tests"))
    sys.path.insert(0, str(Path(__file__).resolve().parents[4] / "modules/insights/emitter"))
    from modules.insights.adapters import report_evidence
    from modules.insights.adapters.story_history import map_records
    from modules.insights.scripts.publish_ci_evidence import publish, publish_native_action, publish_native_page
    from modules.insights.tests.test_admission_contract import AdmissionS3
    from modules.insights.tests.test_lineage_export import FixtureSource
    from modules.insights.tests.test_report_evidence import JUNIT, context
    from modules.insights.tests.test_story_history import native
    from modules.insights.worker.dataset_runtime import dataset_router
    from modules.insights.worker.story_trace import trace_router
    from s3_admission import S3Admission
    from upload_sessions import UploadSessions, upload_router

    oracle = json.loads((Path(__file__).resolve().parents[2] / "frontend/src/__tests__/fixtures/story-trace-oracle.json").read_text())

    product_id, project_id, bindings = preparation_selection
    binding = bindings[0]
    binding.native_id = "42"
    binding.provider = "github"
    credential = await db_session.get(test_pipeline_route.UserCredential, binding.credential_id)
    credential.service = "github"
    db_session.add(
        CredentialServiceDelegation(
            id="multi-producer-native-grant",
            tenant_id=member.org_id,
            credential_id=binding.credential_id,
            service_id="worker",
            product_id=product_id,
            project_id=project_id,
            created_by=member.user_id,
            operations=["product:read"],
            sources=["adp.delivery"],
            capabilities=[],
            visibility="restricted",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
    )
    await db_session.commit()
    source = binding.credential_id
    sink = S3Admission(AdmissionS3(str(tmp_path)), "example-bucket", "example-key")

    class Authority:
        def authenticate(self, authorization):
            if authorization != "Bearer fixture-token":
                raise PermissionError("unauthenticated")
            return "fixture-token", {"org_id": member.org_id, "user_id": member.user_id}

        def grant(self, token, actor, tenant_id, project_id_value, product_id_value, source_id):
            return (
                (tenant_id, project_id_value, product_id_value)
                == (
                    member.org_id,
                    project_id,
                    product_id,
                )
                and source_id in {source, "adp.delivery"}
                and binding.status == "healthy"
            )

    worker = FastAPI()
    worker.include_router(upload_router(UploadSessions(Authority(), sink, enabled=lambda: True)))
    worker.include_router(dataset_router(Authority(), sink, enabled=lambda: True))
    worker.include_router(trace_router(Authority(), sink, enabled=lambda: True))
    worker_client = TestClient(worker, headers={"Authorization": "Bearer fixture-token"})
    original = [
        native("story_issue", 100),
        native("story_merge", 200, parent="100", merge_sha="b" * 40),
        native("story_review", 300, parent="200", review_sha="a" * 40),
    ]
    rows = map_records(
        original,
        tenant_id=member.org_id,
        project_id=project_id,
        source_connection_id=source,
        source_system="github",
        scope="42",
        observed_at="2026-11-21T14:03:00Z",
    )
    content = b"".join(json.dumps(item, sort_keys=True).encode() + b"\n" for item in rows)
    scope_path = f"/engineering-insights/v2/projects/{project_id}"
    session = worker_client.post(
        scope_path + "/upload-sessions",
        json={
            "product_id": product_id,
            "source_connection_id": source,
            "source_revision": "historical-r1",
            "policy_revision": "policy-r1",
            "idempotency_key": "story-r1",
            "objects": [
                {
                    "name": "story.jsonl",
                    "sha256": hashlib.sha256(content).hexdigest(),
                    "size": len(content),
                    "record_count": len(rows),
                    "media_type": "application/x-ndjson",
                    "schema_version": "admission-v2",
                }
            ],
        },
    )
    assert session.status_code == 201, session.text
    assert worker_client.put(session.json()["destinations"][0], content=content).status_code == 204
    admission = worker_client.post(scope_path + f"/upload-sessions/{session.json()['session_id']}/finalize")
    assert admission.status_code == 201, admission.text
    native_source = FixtureSource()
    for item in native_source.items:
        item.update(tenant_id=member.org_id, project_id=project_id, product_id=product_id, event_time="2026-11-21T14:03:00Z")
    native_source.items[0]["payload"].update(
        issue_ref="3", provider_repository_id=42, repository_connection={"provider": "github", "installation_id": 1}
    )
    native_source.items[4]["payload"].update(provider="github", provider_repository_id=42, head_sha="a" * 40)
    native_page = {
        "schema_version": "lineage-source-v1",
        "tenant_id": member.org_id,
        "project_id": project_id,
        "items": native_source.items,
        "complete": True,
        "next_cursor": None,
        "high_watermark": "2026-11-21T14:04:00Z",
    }
    native_receipt = publish_native_page(
        native_page,
        product_id=product_id,
        policy_revision="native-r1",
        base_url="https://gateway.example",
        token="fixture-token",
        client=worker_client,
    )
    report_context = context(
        "junit", JUNIT, tenant_id=member.org_id, project_id=project_id, source_connection_id=source, source_system="github", source_scope="42"
    )
    report_document, report_raw = report_evidence.capture(
        report_context, JUNIT, expected={key: report_context[key] for key in report_evidence.IDENTITY + ("source_system", "source_scope")}
    )
    report_receipt = publish(
        report_document,
        product_id=product_id,
        base_url="https://gateway.example",
        token="fixture-token",
        client=worker_client,
        report_object=report_raw,
    )
    coverage_bytes = b'<coverage lines-covered="8" lines-valid="10"/>'
    coverage_context = context(
        "cobertura",
        coverage_bytes,
        tenant_id=member.org_id,
        project_id=project_id,
        source_connection_id=source,
        source_system="github",
        source_scope="42",
        source_revision="coverage-r1",
        run_id="coverage-run",
    )
    coverage_context["report"] = {**coverage_context["report"], "artifact_id": "coverage-report"}
    coverage_document, coverage_raw = report_evidence.capture(
        coverage_context,
        coverage_bytes,
        expected={key: coverage_context[key] for key in report_evidence.IDENTITY + ("source_system", "source_scope")},
    )
    coverage_receipt = publish(
        coverage_document,
        product_id=product_id,
        base_url="https://gateway.example",
        token="fixture-token",
        client=worker_client,
        report_object=coverage_raw,
    )
    (deployment_receipt,) = publish_native_action(
        native_source.items[5],
        source_connection_id="adp.delivery",
        policy_revision="native-r1",
        base_url="https://gateway.example",
        token="fixture-token",
        product_id=product_id,
        client=worker_client,
    )
    admitted = [
        admission.json()["admission_id"],
        native_receipt["admission_id"],
        report_receipt["admission_id"],
        coverage_receipt["admission_id"],
        deployment_receipt["admission_id"],
    ]
    published = worker_client.post(
        "/internal/v2/datasets/publish",
        json={
            "tenant_id": member.org_id,
            "project_id": project_id,
            "product_id": product_id,
            "admission_ids": admitted,
            "generation": 1,
            "include_history": True,
        },
    )
    assert published.status_code == 200, published.text

    selected = {"source_connection_id": source, "source_system": "github", "source_scope": "42", "native_number": "3"}
    token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
    params = {"product_id": product_id, "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z"}
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "https://reader.example/internal/v2/stories")
    monkeypatch.setenv("INSIGHTS_PIPELINE_CURSOR_SECRET", "fixture-secret")
    original_client = httpx.AsyncClient
    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: original_client(transport=httpx.ASGITransport(app=worker), **kwargs))
    result = await test_client.get(
        f"/engineering-insights/v2/projects/{project_id}/stories/{token}/trace",
        params=params,
        headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"},
    )
    assert result.status_code == 200, result.text
    assert result.json()["dataset_version"] == published.json()["dataset_version"]
    nodes = result.json()["nodes"]
    actual_edges = {(edge["from"]["record_type"], edge["to"]["record_type"], edge["kind"]) for edge in result.json()["edges"]}
    assert ("test_run", "run_test", "run_ref") in actual_edges
    assert ("run_test", "test_result", "run_test_ref") in actual_edges
    assert {item["record_id"] for item in nodes if item["record_type"] == "story_issue"} == {oracle["story_issue"]}
    assert {(item["record_type"], item["record_id"]) for item in nodes if item["record_type"] in ("story_merge", "story_review")} == {
        ("story_merge", oracle["story_merge"]),
        ("story_review", oracle["story_review"]),
    }
    assert [
        (item["payload"]["attempt"], item["payload"]["terminal_receipt"]["outcome"]) for item in nodes if item["record_type"] == "native_run_report"
    ] == [(1, "failed"), (2, "complete")]
    assert [
        (item["attempt"], item["outcome"])
        for item in nodes
        if item["record_type"] == "test_result" and item["run_test_ref"]["record_id"].endswith("/first")
    ] == [(1, "failed"), (2, "passed")]
    assert {item["report"]["sha256"] for item in nodes if item["record_type"] == "source_evidence"} == {
        oracle["junit_sha256"],
        oracle["coverage_sha256"],
    }
    assert [item["coverage"] for item in nodes if item["record_type"] == "source_evidence" and item["coverage"] is not None] == [oracle["coverage"]]
    assert [(item["record_id"], item["deployment_id"], item["outcome"]) for item in nodes if item["record_type"] == "deployment_attempt"] == [
        (oracle["deployment_attempt"], "deploy-1", "unknown")
    ]
    assert [item["native_sha256"] for item in nodes if item["record_type"] == "deployment_attempt"] == [
        hashlib.sha256(json.dumps(native_source.items[5], sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    ]
    assert result.json()["dependencies"] == sorted([source, "adp.delivery"])
    report_node = next(node for node in nodes if node.get("report") and node["report"]["sha256"] == oracle["junit_sha256"])
    record_token = report_node["evidence_token"]
    internal_evidence = TestClient(worker).get(
        f"/internal/v2/stories/{token}/evidence/{record_token}",
        params={**params, "tenant_id": member.org_id, "project_id": project_id, "authority_revision": result.json()["authority_revision"]},
        headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"},
    )
    assert internal_evidence.status_code == 200, internal_evidence.text
    evidence_path = f"/engineering-insights/v2/projects/{project_id}/stories/{token}/evidence/{record_token}"
    evidence = await test_client.get(evidence_path, params=params, headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"})
    assert evidence.status_code == 200, evidence.text
    assert hashlib.sha256(evidence.content).hexdigest() == oracle["junit_sha256"]
    assert evidence.headers["Cache-Control"] == "no-store"
    other = await test_client.get(evidence_path + "other", params=params, headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"})
    assert other.status_code == 403
    assert oracle["junit_sha256"].encode() not in other.content
    page = await test_client.get(
        f"/engineering-insights/v2/projects/{project_id}/stories/{token}/trace",
        params={**params, "limit": 1},
        headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"},
    )
    assert page.status_code == 200, page.text
    cursor = page.json()["next_cursor"]
    assert cursor
    product = await db_session.get(routes.Product, (member.org_id, product_id))
    product.revision += 1
    await db_session.commit()
    stale = await test_client.get(
        f"/engineering-insights/v2/projects/{project_id}/stories/{token}/trace",
        params={**params, "limit": 1, "cursor": cursor},
        headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"},
    )
    assert stale.status_code == 409, stale.text
    assert "nodes" not in stale.text
    binding.status = "revoked"
    await db_session.commit()
    revoked = await test_client.get(evidence_path, params=params, headers={**test_i07_api.HEADERS, "Authorization": "Bearer fixture-token"})
    assert revoked.status_code == 403
    assert hashlib.sha256(revoked.content).hexdigest() != oracle["junit_sha256"]


@pytest.mark.asyncio
async def test_mounted_story_trace_checks_current_product_and_source(test_client, db_session, member, monkeypatch, preparation_selection):
    product_id, project_id, bindings = preparation_selection
    binding = bindings[0]
    binding.native_id = "42"
    credential = await db_session.get(UserCredential, binding.credential_id)
    credential.scopes = {**(credential.scopes or {}), "instance": "https://gitlab-one.example"}
    await db_session.commit()
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "true")
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_READ_URL", "https://reader.example/internal/v2/stories")
    selected = {"source_connection_id": binding.credential_id, "source_system": "gitlab", "source_scope": "42", "native_number": "3"}
    token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
    document = {
        "schema_version": "story-trace/1.0",
        "product_id": product_id,
        "project_id": project_id,
        "dataset_version": "pinned-version",
        "subject_ref": selected,
        "dependencies": [binding.credential_id],
        "dependency_identities": [
            {
                "tenant_id": member.org_id,
                "project_id": project_id,
                "source_connection_id": binding.credential_id,
                "record_type": "repository",
                "record_id": "42",
                "record_revision": "current",
            }
        ],
        "nodes": [
            {
                "tenant_id": member.org_id,
                "project_id": project_id,
                "source_connection_id": binding.credential_id,
                "record_type": "story_issue",
                "record_id": "gitlab:42:story_issue:100",
                "record_revision": "2025-09-01T00:00:00Z",
                "event_time": "2025-09-01T00:00:00Z",
            }
        ],
        "edges": [],
        "freshness": {},
        "gaps": [],
        "accounting_by_currency_and_basis": {},
        "next_cursor": None,
    }
    calls = []
    worker_failure = [None]

    def respond(request):
        calls.append(request)
        if worker_failure[0] is not None:
            status, code = worker_failure[0]
            return httpx.Response(status, json={"detail": code})
        return httpx.Response(200, json=document)

    original = httpx.AsyncClient
    monkeypatch.setattr(routes.httpx, "AsyncClient", lambda **kwargs: original(transport=httpx.MockTransport(respond), **kwargs))
    path = f"/engineering-insights/v2/projects/{project_id}/stories/{token}/trace"
    params = {"product_id": product_id, "start": "2025-09-01T00:00:00Z", "end": "2025-09-22T00:00:00Z"}
    response = await test_client.get(path, params=params, headers=test_i07_api.HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["nodes"] == document["nodes"]
    assert len(calls) == 1
    assert response.headers["Cache-Control"] == "no-store"
    assert calls[0].url.params["repository_instance"] == "https://gitlab-one.example"
    revision = calls[0].url.params["authority_revision"]
    db_session.add_all(
        ChannelTenantMap(
            id=f"unrelated-map-{index}",
            provider="github",
            provider_scope_id=f"other-{index}",
            org_id=member.org_id,
            installation_id=str(1000000 + index),
        )
        for index in range(101)
    )
    await db_session.commit()
    unrelated = await test_client.get(path, params=params, headers=test_i07_api.HEADERS)
    assert unrelated.status_code == 200, unrelated.text
    assert calls[-1].url.params["authority_revision"] == revision
    # Accumulated collector delegations do not authorize this human story read.
    db_session.add_all(
        CredentialServiceDelegation(
            id=f"collector-delegation-{index}",
            tenant_id=member.org_id,
            credential_id=binding.credential_id,
            service_id="collector",
            product_id=product_id,
            project_id=project_id,
            created_by=member.user_id,
            operations=["product:read"],
            sources=[binding.credential_id],
            capabilities=[],
            visibility="restricted",
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
        )
        for index in range(105)
    )
    await db_session.commit()
    unrelated = await test_client.get(path, params=params, headers=test_i07_api.HEADERS)
    assert unrelated.status_code == 200, unrelated.text
    assert calls[-1].url.params["authority_revision"] == revision
    for failure in ((409, "stale_cursor"), (409, "snapshot_pending"), (503, "reader_deadline")):
        worker_failure[0] = failure
        checked = await test_client.get(path, params=params, headers=test_i07_api.HEADERS)
        assert checked.status_code == failure[0]
        assert checked.json() == {"error": {"code": failure[1], "message": "Story trace unavailable"}}
    worker_failure[0] = None

    document["dependencies"].append("adp.delivery")
    assert (await test_client.get(path, params=params, headers=test_i07_api.HEADERS)).status_code == 403
    grant = CredentialServiceDelegation(
        id="trace-native-grant",
        tenant_id=member.org_id,
        credential_id=binding.credential_id,
        service_id="worker",
        product_id=product_id,
        project_id=project_id,
        created_by=member.user_id,
        operations=["product:read"],
        sources=["adp.delivery"],
        capabilities=[],
        visibility="restricted",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    db_session.add(grant)
    await db_session.commit()
    document["nodes"].append(
        {
            **document["nodes"][0],
            "source_connection_id": "adp.delivery",
            "record_type": "native_node",
            "payload": {"repository_connection": {"provider": "gitlab", "instance": "https://other-gitlab.example", "project_id": 42}},
        }
    )
    assert (await test_client.get(path, params=params, headers=test_i07_api.HEADERS)).status_code == 403
    document["nodes"].pop()
    assert (await test_client.get(path, params=params, headers=test_i07_api.HEADERS)).status_code == 200
    grant.revoked_at = datetime.now(UTC)
    await db_session.commit()
    assert (await test_client.get(path, params=params, headers=test_i07_api.HEADERS)).status_code == 403
    released_calls = len(calls)

    binding.status = "revoked"
    await db_session.commit()
    denied = await test_client.get(path, params=params, headers=test_i07_api.HEADERS)
    assert denied.status_code == 403, denied.text
    assert len(calls) == released_calls
    monkeypatch.setenv("INSIGHTS_STORY_TRACE_ENABLED", "false")
    assert (await test_client.get(path, params=params, headers=test_i07_api.HEADERS)).status_code == 503
    assert len(calls) == released_calls
