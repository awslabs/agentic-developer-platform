"""Native source bytes stay behind scoped, bounded broker reads."""

import asyncio
import base64
import json
import sys
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from fastapi import HTTPException, Request
from sqlalchemy import select

from src.auth.vault_routes import get_secrets_manager
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.connector_source_broker import gitlab_collection_page, jira_auth, jira_boards, provider_page
from src.products.connector_policy import descriptor_digest
from src.products.models import (
    ConnectorCollectionGrant,
    ConnectorEvidenceDependency,
    ConnectorOperationContext,
    ConnectorPolicyRealm,
    ProductOperation,
    ProductSourceBinding,
)
from src.products.verification import observe_binding
from src.shared.models.vault import ChannelTenantMap, UserCredential
from tests.products.test_collection_jobs import admit, managed_native_collection_job
from tests.products.test_collection_jobs import two_sources as shared_sources
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401

two_sources = shared_sources


async def native_page_context(test_client, db_session, source_member, native_source, monkeypatch, app, *, story_history=False):
    selected = await managed_native_collection_job(test_client, db_session, source_member, native_source, monkeypatch, story_history=story_history)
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
    claimed = await test_client.post(
        f"/internal/v1/collection-jobs/{source_member.org_id}/{selected['job_id']}/claim", json={"claim_key": "fixture_worker_claim_1234"}
    )
    assert claimed.status_code == 200, claimed.text
    context_request = next(item for item in claimed.json()["contexts"] if item["grant_id"] == selected["native_grant"])
    context = await test_client.post("/internal/v1/connector-contexts/resolve", json=context_request)
    assert context.status_code == 201, context.text
    return selected, f"/internal/v1/connector-contexts/{context.json()['handle']}/page?kind=pipeline&page=1&limit=100"


@pytest.mark.asyncio
async def test_managed_gitlab_story_issue_page_uses_selected_numeric_project(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
):
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, story_history=True)
    job = await db_session.get(ProductOperation, (source_member.org_id, selected["job_id"]))
    cutoff, until = job.request["cutoff"], job.created_at.isoformat()
    requests = []
    payload = b'[ { "id": 7, "project_id": 5, "iid": 3, "state": "opened", "updated_at": "2026-10-02T00:00:00Z" } ]'

    async def provider(request):
        requests.append(request)
        if request.url.path.endswith("/issues"):
            return httpx.Response(
                200,
                content=payload,
                headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""},
            )
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    context_path = path.split("/page?")[0]
    before = await test_client.get(context_path)
    assert before.status_code == 200
    assert before.json()["policy_envelope"]["dependency_versions"]
    result = await test_client.get(path.replace("kind=pipeline", "kind=story_issue"))
    assert result.status_code == 200, result.text
    assert base64.b64decode(result.json()["payload"]) == payload
    assert json.loads(base64.b64decode(result.json()["payload"])) == [
        {"id": 7, "project_id": 5, "iid": 3, "state": "opened", "updated_at": "2026-10-02T00:00:00Z"}
    ]
    assert result.json()["complete"] is True
    after = await test_client.get(context_path)
    assert after.status_code == 200
    assert after.json() == before.json()
    assert [request.url.path for request in requests] == [
        "/gitlab/api/v4/projects/5",
        "/gitlab/api/v4/projects/5/issues",
        "/gitlab/api/v4/projects/5",
    ]
    assert requests[1].url.params["order_by"] == "updated_at"
    assert requests[1].url.params["updated_after"] == cutoff
    assert requests[1].url.params["updated_before"] == until
    original = base64.b64decode(result.json()["payload"])
    payload = payload.replace(b'"state": "opened"', b'"state":"opened"')
    replay = await test_client.get(path.replace("kind=pipeline", "kind=story_issue"))
    assert replay.status_code == 200, replay.text
    retained = base64.b64decode(replay.json()["payload"])
    assert retained == payload and retained != original
    assert json.loads(retained) == json.loads(original)
    rows = (await db_session.scalars(select(ConnectorEvidenceDependency))).all()
    assert len(rows) == 2  # The selected repository and its observed issue.
    issue = next(row for row in rows if row.identity["record_type"] == "story_issue")
    derived = await test_client.post(path.split("/page?")[0] + "/derive", json={"root": issue.identity})
    assert derived.status_code == 200, derived.text
    assert derived.json()["policy_envelope"]["audience"] == "private"
    assert set(item["record_type"] for item in derived.json()["policy_envelope"]["dependency_identities"]) == {"repository", "story_issue"}
    issue.state = "revoked"
    await db_session.commit()
    denied = await test_client.get(path.replace("kind=pipeline", "kind=story_issue"))
    assert denied.status_code == 409 and denied.json()["detail"]["code"] == "policy_denied"
    assert (await db_session.get(ConnectorEvidenceDependency, (issue.tenant_id, issue.id), populate_existing=True)).state == "revoked"


@pytest.mark.asyncio
@pytest.mark.parametrize("missing_header", ["X-Next-Page", "X-Page", "X-Per-Page"])
async def test_managed_gitlab_story_issue_refuses_missing_pagination(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    missing_header,
):
    _, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, story_history=True)

    async def provider(request):
        if request.url.path.endswith("/issues"):
            headers = {"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""}
            del headers[missing_header]
            return httpx.Response(200, content=b"[ ]", headers=headers)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    result = await test_client.get(path.replace("kind=pipeline", "kind=story_issue"))
    assert result.status_code == 409, result.text
    assert result.json()["detail"]["code"] == "source_read_unavailable"


@pytest.mark.asyncio
async def test_managed_gitlab_deployments_retain_pages_and_selected_details(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
):
    _, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app)
    deployments = [{"id": 901 + index, "status": "failed"} for index in range(100)]
    first = json.dumps(deployments, separators=(",", ":")).encode()
    second = b'[ { "id": 1001, "status": "success" } ]'
    detail = b'{ "id": 901, "status": "failed", "deployable": {"id": 44} }'
    requests = []

    async def provider(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/deployments"):
            if request.url.params["page"] == "1":
                return httpx.Response(200, content=first, headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": "2"})
            return httpx.Response(200, content=second, headers={"X-Page": "2", "X-Per-Page": "100", "X-Next-Page": ""})
        if request.url.path.endswith("/deployments/901"):
            return httpx.Response(200, content=detail)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    first_page = await test_client.get(path.replace("kind=pipeline", "kind=deployment"))
    next_page = await test_client.get(path.replace("kind=pipeline", "kind=deployment").replace("page=1", "page=2"))
    detail_page = await test_client.get(path.replace("kind=pipeline", "kind=deployment_detail") + "&deployment_id=901")
    assert first_page.status_code == next_page.status_code == detail_page.status_code == 200
    assert base64.b64decode(first_page.json()["payload"]) == first
    assert base64.b64decode(next_page.json()["payload"]) == second
    assert base64.b64decode(detail_page.json()["payload"]) == detail
    assert [first_page.json()["complete"], next_page.json()["complete"], detail_page.json()["complete"]] == [False, True, True]
    assert requests == ["/gitlab/api/v4/projects/5", "/gitlab/api/v4/projects/5/deployments", "/gitlab/api/v4/projects/5"] * 2 + [
        "/gitlab/api/v4/projects/5",
        "/gitlab/api/v4/projects/5/deployments/901",
        "/gitlab/api/v4/projects/5",
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["foreign_detail", "foreign_page", "wrong_deployment", "missing_paging", "revoked_grant"])
async def test_managed_gitlab_deployment_denies_foreign_or_revoked_scope(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    failure,  # noqa: F811
):
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app)
    reads = []

    async def provider(request):
        reads.append(request.url.path)
        if request.url.path.endswith("/deployments"):
            headers = {"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""}
            if failure == "missing_paging":
                del headers["X-Next-Page"]
            return httpx.Response(200, json=[{"id": 901, "project_id": 6 if failure == "foreign_page" else 5}], headers=headers)
        if request.url.path.endswith("/deployments/901"):
            detail = {"id": 902 if failure == "wrong_deployment" else 901}
            if failure == "foreign_detail":
                detail["project_id"] = 6
            return httpx.Response(200, json=detail)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    if failure == "revoked_grant":
        grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, selected["native_grant"]))
        grant.state = "revoked"
        await db_session.commit()
    kind = "deployment_detail" if failure in ("foreign_detail", "wrong_deployment") else "deployment"
    suffix = "&deployment_id=901" if kind == "deployment_detail" else ""
    result = await test_client.get(path.replace("kind=pipeline", "kind=" + kind) + suffix)
    assert result.status_code in (404, 409), result.text
    assert "payload" not in result.text
    if failure == "revoked_grant":
        assert reads == []


@pytest.mark.asyncio
async def test_legacy_gitlab_deployment_uses_pinned_project_and_credential(monkeypatch):
    credential = UserCredential(id="credential", org_id="tenant", provider="gitlab", credential_type="personal_access_token", secret_arn="fixture")
    binding = SimpleNamespace(
        provider="gitlab", native_id="5", namespace="48", tenant_id="tenant", credential_id="credential", observed={"credential_version": "version"}
    )
    monkeypatch.setattr(
        "src.product_onboarding.expanded_provider.material", AsyncMock(return_value=("https://gitlab.example/api/v4", "token", "version"))
    )
    secrets = Mock(current_version_id=Mock(return_value="version"))
    project = {"id": 5, "namespace": {"id": 48, "kind": "group"}, "visibility": "private"}
    payload = b'[ { "id": 901, "status": "failed" } ]'

    def provider(request):
        if request.url.path.endswith("/deployments"):
            return httpx.Response(200, content=payload, headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""})
        if request.url.path.endswith("/deployments/901"):
            return httpx.Response(200, json={"id": 901, "status": "failed"})
        return httpx.Response(200, json=project)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        page = await gitlab_collection_page(binding, credential, secrets, "deployment", 1, 100, client=client)
        detail = await gitlab_collection_page(binding, credential, secrets, "deployment_detail", 1, 100, client=client, deployment_id="901")
    assert base64.b64decode(page["payload"]) == payload
    assert json.loads(base64.b64decode(detail["payload"]))["id"] == 901
    assert page["complete"] and detail["complete"] and page["private"]


@pytest.mark.asyncio
async def test_managed_gitlab_story_event_requires_selected_context_and_verified_parent(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
):
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, story_history=True)
    requests = []

    async def provider(request):
        requests.append(request.url.path)
        if request.url.path.endswith("/issues"):
            return httpx.Response(200, json=[{"id": 7, "project_id": 5, "iid": 3}], headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""})
        if request.url.path.endswith("/issues/3"):
            return httpx.Response(200, json={"id": 7, "project_id": 5, "iid": 3})
        if request.url.path.endswith("/related_merge_requests"):
            return httpx.Response(200, json=[], headers={"X-Next-Page": ""})
        if request.url.path.endswith("/resource_state_events"):
            return httpx.Response(
                200, json=[{"id": 9, "state": "closed", "issue_id": 7}], headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""}
            )
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    root = await test_client.get(path.replace("kind=pipeline", "kind=story_issue"))
    assert root.status_code == 200, root.text
    linked = path.replace("kind=pipeline", "kind=story_event") + "&parent_id=7&parent_number=3&story_id=7&story_number=3"
    denied = await test_client.get(linked.replace("parent_id=7", "parent_id=8"))
    assert denied.status_code in (404, 409), (denied.text, requests)
    result = await test_client.get(linked)
    assert result.status_code == 200, result.text
    assert json.loads(base64.b64decode(result.json()["payload"])) == {"parent_id": "7", "records": [{"id": 9, "state": "closed", "issue_id": 7}]}
    assert requests[-3:] == [
        "/gitlab/api/v4/projects/5/issues/3/related_merge_requests",
        "/gitlab/api/v4/projects/5/issues/3/resource_state_events",
        "/gitlab/api/v4/projects/5",
    ]
    job = await db_session.get(ProductOperation, (source_member.org_id, selected["job_id"]), populate_existing=True)
    assert job.request["story_nested_reserved"] == 60
    reads = len(requests)
    malformed = await test_client.get(linked.replace("parent_id=7", "parent_id=0"))
    assert malformed.status_code == 409
    assert len(requests) == reads


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["non_story_kind", "forged_pipeline", "revoked_grant", "foreign_binding", "foreign_home"])
async def test_story_page_denies_unselected_kind_or_source_before_provider(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    change,
):
    selected, path = await native_page_context(
        test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, story_history=change != "non_story_kind"
    )
    reads = []

    async def provider(request):
        reads.append(request.url.path)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    if change == "forged_pipeline":
        denied_path = path
    else:
        denied_path = path.replace("kind=pipeline", "kind=story_issue")
    if change == "revoked_grant":
        grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, selected["native_grant"]))
        grant.state = "revoked"
    elif change == "foreign_binding":
        selected["binding"].namespace = "49"
    elif change == "foreign_home":
        managed_gitlab_source["home"].group_id = 49
    await db_session.commit()

    denied = await test_client.get(denied_path)
    assert denied.status_code in (404, 409), denied.text
    assert "payload" not in denied.text and reads == []
    child = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.binding_id == selected["binding"].id, ProductOperation.operation == "collectConnectorSource")
    )
    assert child.request.get("read_count", 0) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("reverified", [False, True])
async def test_native_replaced_instance_with_colliding_ids_denies_old_context(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    reverified,
):
    from src.gitlab import managed_source

    source = managed_gitlab_source
    selected, path = await native_page_context(test_client, db_session, source_member, source, monkeypatch, app)
    binding_id = selected["binding"].id
    pinned_revision = selected["binding"].observed["managed_home_revision"]
    replacement = "https://replacement-gitlab.example.test"
    source["home"].instance_url = replacement
    subject, native_user_id = next(iter(source["home"].members.items()))
    await db_session.commit()
    monkeypatch.setattr("src.auth.gitlab_sso._discover_gitlab_url", lambda: replacement)
    requests = []

    async def provider(request):
        requests.append(request.url.path)
        assert request.url.host == "replacement-gitlab.example.test"
        if request.url.path == "/-/adp/cli/token":
            return httpx.Response(
                200,
                json={
                    "access_token": "synthetic-token",
                    "client_id": "native-cli-app",
                    "subject": subject,
                    "user_id": native_user_id,
                    "token_type": "Bearer",
                },
            )
        if request.url.path == "/oauth/revoke":
            return httpx.Response(200, json={})
        if request.url.path.endswith("/pipelines"):
            return httpx.Response(
                200,
                json=[{"id": 901, "project_id": 5}],
                headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""},
            )
        return httpx.Response(200, json=source["repository"])

    monkeypatch.setattr(
        managed_source,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs),
            HTTPError=httpx.HTTPError,
        ),
    )
    current = await managed_source.binding_connection(db_session, source_member, selected["binding"])
    assert current.revision != pinned_revision
    assert current.group_id == source["repository"]["namespace"]["id"] == 48
    if reverified:
        selected["binding"].observed = {**selected["binding"].observed, "managed_home_revision": current.revision}
        await db_session.commit()
    denied = await test_client.get(path)
    assert denied.status_code == 404, denied.text
    assert "payload" not in denied.text and requests == []
    db_session.expire_all()
    child = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.binding_id == binding_id, ProductOperation.operation == "collectConnectorSource")
    )
    assert child.request.get("read_count", 0) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["foreign_home", "foreign_binding", "lost_member", "revoked_grant", "binding_generation"])
async def test_native_authority_changes_during_read(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app, change):  # noqa: F811
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app)
    reads = []

    async def provider(request):
        reads.append(request.url.path)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    if change == "foreign_home":
        managed_gitlab_source["home"].group_id = 49
    elif change == "foreign_binding":
        selected["binding"].namespace = "49"
    elif change == "lost_member":
        managed_gitlab_source["home"].members = {}
    elif change == "binding_generation":
        selected["binding"].generation += 1
    else:
        grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, selected["native_grant"]))
        grant.state = "revoked"
    await db_session.commit()
    denied = await test_client.get(path)
    assert denied.status_code in (404, 409), denied.text
    assert "payload" not in denied.text and reads == []
    child = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.binding_id == selected["binding"].id, ProductOperation.operation == "collectConnectorSource")
    )
    assert child.request.get("read_count", 0) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["home", "grant", "job", "lease", "binding"])
async def test_native_revocation_during_read_has_no_checkpoint(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    change,
):
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app)
    binding_id = selected["binding"].id
    arrived, proceed = asyncio.Event(), asyncio.Event()
    reads = []

    async def provider(request):
        reads.append(request.url.path)
        if request.url.path.endswith("/pipelines"):
            arrived.set()
            await asyncio.wait_for(proceed.wait(), 5)
            return httpx.Response(200, json=[{"id": 71, "project_id": 5}], headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""})
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    pending = asyncio.create_task(test_client.get(path))
    try:
        await asyncio.wait_for(arrived.wait(), 5)
        if change == "home":
            managed_gitlab_source["home"].membership_digest = "retired-generation"
        elif change == "grant":
            grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, selected["native_grant"]))
            grant.state = "revoked"
        elif change == "binding":
            selected["binding"].generation += 1
        elif change == "lease":
            child = await db_session.scalar(
                select(ProductOperation).where(ProductOperation.binding_id == binding_id, ProductOperation.operation == "collectConnectorSource")
            )
            child.attempt_count += 1
        else:
            job = await db_session.get(ProductOperation, (source_member.org_id, selected["job_id"]))
            job.state = "cancelled"
        await db_session.commit()
    finally:
        proceed.set()
    denied = await pending
    assert denied.status_code in (404, 409), denied.text
    assert "payload" not in denied.text and reads == ["/gitlab/api/v4/projects/5", "/gitlab/api/v4/projects/5/pipelines", "/gitlab/api/v4/projects/5"]
    db_session.expire_all()
    child = await db_session.scalar(
        select(ProductOperation).where(ProductOperation.binding_id == binding_id, ProductOperation.operation == "collectConnectorSource")
    )
    assert child.request.get("read_count", 0) == 0


@pytest.mark.asyncio
async def test_jira_fixed_scope_bytes_and_incomplete_page_denial():
    credential = UserCredential(id="credential", org_id="tenant", provider="jira", service="jira", credential_type="basic_auth", secret_arn="fixture")
    secrets = Mock(
        get_secret=Mock(return_value=json.dumps({"url": "https://fixture.atlassian.net", "email": "fixture@example.test", "token": "fixture-only"}))
    )
    binding = SimpleNamespace(provider="jira", native_id="91", namespace="https://fixture.atlassian.net")
    payload = b'{ "startAt":0,"total":1,"issues":[{"id":"7"}] }'
    seen = []

    def transport(request):
        seen.append(request)
        assert str(request.url).startswith("https://fixture.atlassian.net/rest/agile/1.0/board/91/issue?")
        return httpx.Response(200, content=payload)

    async with httpx.AsyncClient(transport=httpx.MockTransport(transport)) as client:
        result = await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
        assert base64.b64decode(result["payload"]) == payload
        assert result["complete"] is True and result["private"] is False
        payload = b'{"startAt":0,"total":200,"issues":[{"id":"7"}]}'
        with pytest.raises(HTTPException):
            await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
        binding.namespace = "https://other.atlassian.net"
        with pytest.raises(HTTPException):
            await provider_page(binding, credential, secrets, "issue", 1, 100, client=client)
    assert len(seen) == 2
    for endpoint in (
        "http://fixture.atlassian.net",
        "https://127.0.0.1",
        "https://fixture.atlassian.net.evil.test",
        "https://fixture.atlassian.net/path",
    ):
        secrets.get_secret.return_value = json.dumps({"url": endpoint, "email": "fixture@example.test", "token": "fixture-only"})
        with pytest.raises(HTTPException) as failure:
            await jira_auth(credential, secrets)
        assert "fixture-only" not in str(failure.value.detail)


@pytest.mark.asyncio
@pytest.mark.asyncio
@pytest.mark.parametrize("name", [None, "", "  "])
async def test_jira_enumeration_refuses_unnamed_board(name):
    credential = UserCredential(id="credential", org_id="tenant", provider="jira", service="jira", credential_type="basic_auth", secret_arn="fixture")
    secrets = Mock(
        get_secret=Mock(return_value=json.dumps({"url": "https://fixture.atlassian.net", "email": "fixture@example.test", "token": "fixture-only"}))
    )
    board = {"id": 91}
    if name is not None:
        board["name"] = name
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"values": [board], "isLast": True, "startAt": 0}))
    ) as client:
        with pytest.raises(HTTPException) as refused:
            await jira_boards(credential, secrets, client=client)
    assert refused.value.status_code == 409 and refused.value.detail == {"code": "source_read_unavailable"}


async def test_jira_enumeration_and_verification_use_native_board(monkeypatch):
    credential = UserCredential(id="credential", org_id="tenant", provider="jira", service="jira", credential_type="basic_auth", secret_arn="fixture")
    secrets = Mock(
        get_secret=Mock(return_value=json.dumps({"url": "https://fixture.atlassian.net", "email": "fixture@example.test", "token": "fixture-only"}))
    )
    native = {"id": 91, "name": "Board"}
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(200, json={"values": [native], "isLast": True, "startAt": 0}))
    ) as client:
        rows, cursor, coverage = await jira_boards(credential, secrets, client=client)
    assert (rows[0]["native_id"], cursor, coverage) == ("91", None, "complete")
    observed = AsyncMock(return_value=(rows, None, "complete"))
    monkeypatch.setattr("src.internal.connector_source_broker.jira_boards", observed)
    binding = SimpleNamespace(
        provider="jira", kind="tracker", credential_id=credential.id, tenant_id="tenant", native_id="91", namespace="https://fixture.atlassian.net"
    )
    result = await observe_binding(binding, credential)
    assert result["status"] == "healthy" and result["observed"]["source_revision"] == rows[0]["source_revision"]
    credential.org_id = "foreign-tenant"
    assert (await observe_binding(binding, credential))["status"] != "healthy"
    assert observed.await_count == 1


@pytest.mark.asyncio
async def test_github_installation_identity_and_redirect_denial():
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value={"id": 42, "owner": {"id": 27}, "private": False}),
        get_installation_token=AsyncMock(return_value="fixture-only"),
    )
    payload = b'[ {"id":7} ]'
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload))) as client:
        result = await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
        assert base64.b64decode(result["payload"]) == payload and result["complete"] is True
        github.get_installation_repository.return_value["owner"]["id"] = 99
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
    github.get_installation_repository.return_value["owner"]["id"] = 27
    github.get_installation_repository.side_effect = [
        {"id": 42, "owner": {"id": 27}, "private": False},
        {"id": 42, "owner": {"id": 27}, "private": True},
    ]
    async with httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, content=payload))) as client:
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)
    github.get_installation_repository.side_effect = None
    async with httpx.AsyncClient(
        transport=httpx.MockTransport(lambda request: httpx.Response(302, headers={"location": "https://evil.test"}))
    ) as client:
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "issue", 1, 100, client=client, github_client=github)


@pytest.mark.asyncio
async def test_story_issue_page_retains_native_github_issue_bytes_and_incomplete_cap():
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27}, "private": False}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=repository),
        get_installation_token=AsyncMock(return_value="fixture-only"),
    )
    requests = []

    payload = b'[ {"id":7,"number":3}, {"id":8,"number":4,"pull_request":{}} ]'

    def provider(request):
        requests.append(request)
        return httpx.Response(200, content=payload, headers={"link": '<next>; rel="next"'})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        window = {"cutoff": "2026-10-01T00:00:00+00:00", "until": "2026-10-02T00:00:00+00:00"}
        result = await provider_page(binding, connection, None, "story_issue", 5, 2, client=client, github_client=github, window=window)
        assert base64.b64decode(result["payload"]) == payload
        assert result["complete"] is False
        assert requests[0].url.params["state"] == "all"
        assert requests[0].url.params["sort"] == "updated"
        assert requests[0].url.params["direction"] == "asc"
        assert requests[0].url.params["page"] == "5"
        assert requests[0].url.params["since"] == window["cutoff"]
        github.get_installation_repository.return_value = {**repository, "owner": {"id": 99}}
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "story_issue", 1, 2, client=client, github_client=github)
        assert len(requests) == 1


@pytest.mark.asyncio
async def test_story_issue_page_rejects_foreign_gitlab_project(monkeypatch):
    monkeypatch.setattr(
        "src.product_onboarding.expanded_provider.material",
        AsyncMock(return_value=("https://gitlab.example.test/api/v4", "fixture-only", "revision")),
    )
    credential = SimpleNamespace(id="credential", org_id="tenant", secret_arn="fixture")
    binding = SimpleNamespace(
        provider="gitlab",
        native_id="42",
        namespace="27",
        tenant_id="tenant",
        credential_id="credential",
        observed={"credential_version": "revision"},
    )
    secrets = SimpleNamespace(current_version_id=Mock(return_value="revision"))
    requests = []

    def provider(request):
        requests.append(request)
        if request.url.path.endswith("/issues"):
            return httpx.Response(200, json=[{"id": 7, "project_id": 42, "iid": 3}], headers={"x-page": "5", "x-per-page": "1", "x-next-page": "6"})
        return httpx.Response(200, json={"id": 42, "namespace": {"kind": "group", "id": 27}, "visibility": "private"})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        window = {"cutoff": "2026-10-01T00:00:00+00:00", "until": "2026-10-02T00:00:00+00:00"}
        result = await gitlab_collection_page(binding, credential, secrets, "story_issue", 5, 1, client=client, window=window)
        assert json.loads(base64.b64decode(result["payload"])) == [{"id": 7, "project_id": 42, "iid": 3}]
        assert result["complete"] is False and result["private"] is False
        assert requests[1].url.params["order_by"] == "updated_at"
        assert requests[1].url.path == "/api/v4/projects/42/issues"
        assert requests[1].url.params["updated_after"] == window["cutoff"]
        assert requests[1].url.params["updated_before"] == window["until"]

    def foreign(request):
        if request.url.path.endswith("/issues"):
            return httpx.Response(200, json=[{"id": 7, "project_id": 43, "iid": 3}], headers={"x-page": "1", "x-per-page": "1", "x-next-page": ""})
        return provider(request)

    async with httpx.AsyncClient(transport=httpx.MockTransport(foreign)) as client:
        with pytest.raises(HTTPException) as refused:
            await gitlab_collection_page(binding, credential, secrets, "story_issue", 1, 1, client=client)
        assert refused.value.detail == {"code": "source_read_unavailable"}


@pytest.mark.asyncio
async def test_github_story_linked_pages_keep_native_reviews_and_merged_sha():
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27}, "private": True}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=repository), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    parent = ("101", "3", "101", "3")
    merge = ("201", "4", "101", "3")
    pull = {
        "id": 201,
        "number": 4,
        "state": "closed",
        "head": {"sha": "a" * 40},
        "merge_commit_sha": "b" * 40,
        "merged_at": "2026-11-21T14:03:00Z",
        "base": {"repo": {"id": 42}},
    }
    timeline = [
        {"id": 301, "event": "closed", "created_at": "2026-10-01T00:00:00Z"},
        {"id": 302, "event": "reopened", "created_at": "2026-10-02T00:00:00Z"},
        {"id": 303, "event": "cross-referenced", "source": {"issue": {"number": 4, "pull_request": {}, "repository": {"id": 42}}}},
    ]
    reviews = (
        b'[ {"id":401,"state":"APPROVED","commit_id":"' + b"a" * 40 + b'","submitted_at":"2026-11-20T00:00:00Z"},'
        b' {"id": 402,"state":"APPROVED","commit_id":"' + b"a" * 40 + b'","submitted_at":"2026-11-21T00:00:00Z"} ]'
    )
    paths = []
    root_is_pull = False

    def provider(request):
        paths.append(request.url.path)
        if request.url.path.endswith("/issues/3"):
            return httpx.Response(200, json={"id": 101, "number": 3, **({"pull_request": {}} if root_is_pull else {})})
        if request.url.path.endswith("/issues/3/timeline"):
            return httpx.Response(200, json=timeline)
        if request.url.path.endswith("/pulls/4"):
            return httpx.Response(200, json=pull)
        if request.url.path.endswith("/pulls/4/reviews"):
            return httpx.Response(200, content=reviews)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        for kind, selected, expected in (("story_event", parent, 2), ("story_merge", parent, 1), ("story_review", merge, 2)):
            page = await provider_page(binding, connection, None, kind, 1, 100, client=client, github_client=github, parent=selected)
            assert page["complete"] is True
            assert page["private"] is False
            assert len(json.loads(base64.b64decode(page["payload"]))["records"]) == expected
            if kind == "story_review":
                assert b'{"id": 402' in base64.b64decode(page["payload"])
        assert all(path.startswith("/repositories/42/") for path in paths)
        with pytest.raises(HTTPException):
            await provider_page(
                binding, connection, None, "story_review", 1, 100, client=client, github_client=github, parent=("999", "4", "101", "3")
            )
        root_is_pull = True
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "story_event", 1, 100, client=client, github_client=github, parent=parent)


@pytest.mark.asyncio
async def test_gitlab_story_linked_pages_keep_issue_and_merge_request_scope(monkeypatch):
    monkeypatch.setattr(
        "src.product_onboarding.expanded_provider.material",
        AsyncMock(return_value=("https://gitlab.example.test/api/v4", "fixture-only", "revision")),
    )
    credential = SimpleNamespace(id="credential", org_id="tenant", secret_arn="fixture")
    binding = SimpleNamespace(
        provider="gitlab", native_id="42", namespace="27", tenant_id="tenant", credential_id="credential", observed={"credential_version": "revision"}
    )
    secrets = SimpleNamespace(current_version_id=Mock(return_value="revision"))
    parent = ("101", "3", "101", "3")
    merge = ("201", "4", "101", "3")
    headers = {"x-page": "1", "x-per-page": "100", "x-next-page": ""}

    def provider(request):
        path = request.url.path
        if path.endswith("/user"):
            return httpx.Response(200, json={"id": 27})
        if path.endswith("/projects/42"):
            return httpx.Response(200, json={"id": 42, "namespace": {"kind": "group", "id": 27}, "visibility": "private"})
        if path.endswith("/issues/3"):
            return httpx.Response(200, json={"id": 101, "iid": 3, "project_id": 42})
        if path.endswith("/related_merge_requests"):
            return httpx.Response(
                200,
                json=[
                    {
                        "id": 201,
                        "iid": 4,
                        "project_id": 42,
                        "state": "merged",
                        "sha": "a" * 40,
                        "merge_commit_sha": "b" * 40,
                        "merged_at": "2026-11-21T14:03:00Z",
                    }
                ],
                headers=headers,
            )
        if path.endswith("/resource_state_events"):
            return httpx.Response(200, json=[{"id": 301, "state": "closed", "issue_id": 101}], headers=headers)
        if path.endswith("/merge_requests/4"):
            return httpx.Response(
                200,
                json={
                    "id": 201,
                    "iid": 4,
                    "project_id": 42,
                    "state": "merged",
                    "sha": "a" * 40,
                    "merge_commit_sha": "b" * 40,
                    "merged_at": "2026-11-21T14:03:00Z",
                },
            )
        if path.endswith("/merge_requests/4/notes"):
            return httpx.Response(200, json=[{"id": 401, "noteable_id": 201, "body": "Approved"}], headers=headers)
        return httpx.Response(404)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        for kind, selected in (("story_event", parent), ("story_merge", parent), ("story_note", merge)):
            page = await gitlab_collection_page(binding, credential, secrets, kind, 1, 100, client=client, parent=selected)
            assert page["complete"] is True
            assert page["private"] is False
            assert len(json.loads(base64.b64decode(page["payload"]))["records"]) == 1
        with pytest.raises(HTTPException):
            await gitlab_collection_page(binding, credential, secrets, "story_note", 1, 100, client=client, parent=("201", "4", "999", "3"))


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["foreign_tenant", "foreign_connection", "foreign_owner"])
async def test_github_app_broker_denies_cross_tenant_or_owner_before_token(boundary):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    github = SimpleNamespace(get_installation_repository=AsyncMock(), get_installation_token=AsyncMock())
    if boundary == "foreign_tenant":
        binding.tenant_id = "foreign-tenant"
    elif boundary == "foreign_connection":
        connection.org_id = "foreign-tenant"
    else:
        binding.namespace = "28"
    reads = []

    def provider(request):
        reads.append(request.url)
        return httpx.Response(200, json={})

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(HTTPException) as exc:
            await provider_page(binding, connection, None, "workflow_run", 1, 10, client=client, github_client=github)
    assert exc.value.status_code == 409
    github.get_installation_repository.assert_not_awaited()
    github.get_installation_token.assert_not_awaited()
    assert reads == []


@pytest.mark.asyncio
@pytest.mark.parametrize("limit,attempt_count", [(10, 2), (1, 5)])
async def test_github_actions_read_uses_only_selected_repository_and_attempts(limit, attempt_count):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    selected = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": False}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=selected), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    root = "/repos/example-org/ci-repo/actions/runs"
    calls = []

    def provider(request):
        calls.append((request.url.path, dict(request.url.params)))
        assert request.url.host == "api.github.com" and request.headers["Authorization"] == "Bearer fixture-only"
        path = request.url.path
        if path == root:
            assert dict(request.url.params) == {"per_page": str(limit), "page": "1"}
            return httpx.Response(200, json={"total_count": 1, "workflow_runs": [{"id": 91, "run_attempt": attempt_count, "repository": {"id": 42}}]})
        if path in [root + f"/91/attempts/{a}" for a in range(1, attempt_count + 1)]:
            attempt = int(path[-1])
            return httpx.Response(200, json={"id": 91, "run_attempt": attempt, "repository": {"id": 42}, "name": "CI", "status": "completed"})
        if path in [root + f"/91/attempts/{a}/jobs" for a in range(1, attempt_count + 1)]:
            attempt = int(path.split("/")[-2])
            assert dict(request.url.params) == {"per_page": "100", "page": "1"}
            return httpx.Response(200, json={"total_count": 1, "jobs": [{"id": attempt + 100, "run_id": 91, "run_attempt": attempt}]})
        raise AssertionError(f"unexpected provider URL: {request.url}")

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        result = await provider_page(binding, connection, None, "workflow_run", 1, limit, client=client, github_client=github)
        runs = json.loads(base64.b64decode(result["payload"]))["workflow_runs"]
        assert result["complete"] and runs[0]["attempts"][0]["jobs"][0]["id"] == 101
        assert [path for path, _ in calls] == [root] + [
            path for a in range(1, attempt_count + 1) for path in (root + f"/91/attempts/{a}", root + f"/91/attempts/{a}/jobs")
        ]
        assert "fixture-only" not in result["payload"]
        binding.native_id = "43"
        with pytest.raises(HTTPException):
            await provider_page(binding, connection, None, "workflow_run", 1, limit, client=client, github_client=github)
        assert len(calls) == 1 + 2 * attempt_count


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["foreign_run", "foreign_attempt", "too_many_jobs", "missing_permission", "unsafe_name", "changed_repository"])
async def test_github_actions_incomplete_or_unauthorized_page_is_never_returned(failure):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    selected = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": False}
    if failure == "unsafe_name":
        selected["name"] = "other/repo"
    current = dict(selected)
    if failure == "changed_repository":
        current["full_name"] = "example-org/renamed"
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(side_effect=[selected, current]), get_installation_token=AsyncMock(return_value="fixture-only")
    )

    def provider(request):
        if failure == "missing_permission":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if request.url.path.endswith("/jobs"):
            return httpx.Response(200, json={"total_count": 101 if failure == "too_many_jobs" else 0, "jobs": []})
        if "/attempts/" in request.url.path:
            return httpx.Response(200, json={"id": 91, "run_attempt": 1, "repository": {"id": 43 if failure == "foreign_attempt" else 42}})
        return httpx.Response(
            200,
            json={"total_count": 1, "workflow_runs": [{"id": 91, "run_attempt": 1, "repository": {"id": 43 if failure == "foreign_run" else 42}}]},
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(HTTPException) as exc:
            await provider_page(binding, connection, None, "workflow_run", 1, 10, client=client, github_client=github)
    assert exc.value.status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure,expected",
    [
        ("missing_permission", "actions_permission_missing"),
        ("rate_limit", "source_retryable"),
        ("secondary_rate_limit", "source_retryable"),
        ("network", "source_retryable"),
        ("call_limit", "collection_incomplete"),
        ("byte_limit", "collection_incomplete"),
        ("deadline", "collection_incomplete"),
        ("stream_timeout", "collection_incomplete"),
    ],
)
async def test_github_actions_nested_reads_share_one_bounded_budget(monkeypatch, failure, expected):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": False}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=repository), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    root = "/repos/example-org/ci-repo/actions/runs"
    calls = []
    if failure == "deadline":
        clock = iter((0, 0, 31))
        monkeypatch.setattr("src.internal.connector_source_broker.time", SimpleNamespace(monotonic=lambda: next(clock)))
    elif failure == "stream_timeout":
        clock = iter((0, 29.99))
        monkeypatch.setattr("src.internal.connector_source_broker.time", SimpleNamespace(monotonic=lambda: next(clock)))

    def provider(request):
        calls.append(request.url.path)
        assert request.url.host == "api.github.com"
        if failure == "missing_permission":
            return httpx.Response(403, json={"message": "Resource not accessible by integration"})
        if failure == "rate_limit":
            return httpx.Response(429, headers={"Retry-After": "30"})
        if failure == "secondary_rate_limit":
            return httpx.Response(403, json={"message": "You have exceeded a secondary rate limit"})
        if failure == "network":
            raise httpx.ConnectError("unavailable")
        if request.url.path == root:
            count = 3 if failure == "call_limit" else 1
            return httpx.Response(
                200,
                json={
                    "total_count": count,
                    "workflow_runs": [{"id": 91 + index, "run_attempt": 1, "repository": {"id": 42}} for index in range(count)],
                },
            )
        run_id = int(request.url.path.removeprefix(root + "/").split("/")[0])
        if request.url.path.endswith("/jobs"):
            jobs = [{"id": 501, "run_id": run_id, "run_attempt": 1}]
            if failure == "byte_limit":
                jobs[0]["name"] = "x" * (5 * 1024 * 1024)
            return httpx.Response(200, json={"total_count": 1, "jobs": jobs})
        detail = {"id": run_id, "run_attempt": 1, "repository": {"id": 42}}
        if failure == "byte_limit":
            detail["name"] = "x" * (5 * 1024 * 1024)
        return httpx.Response(200, json=detail)

    async def slow_provider(request):
        calls.append(request.url.path)
        await asyncio.sleep(0.05)
        return httpx.Response(200, json={"total_count": 0, "workflow_runs": []})

    async with httpx.AsyncClient(transport=httpx.MockTransport(slow_provider if failure == "stream_timeout" else provider)) as client:
        with pytest.raises(HTTPException) as exc:
            await provider_page(binding, connection, None, "workflow_run", 1, 10, client=client, github_client=github)
    assert exc.value.status_code == 409 and exc.value.detail == {"code": expected}
    if failure == "call_limit":
        assert len(calls) == 5 and calls[-1] == root + "/92/attempts/1/jobs"
    elif failure == "deadline":
        assert calls == [root]
    elif failure == "byte_limit":
        assert calls == [root, root + "/91/attempts/1", root + "/91/attempts/1/jobs"]
    else:
        assert calls == [root]


@pytest.mark.asyncio
async def test_broker_read_budget_and_current_authority(test_client, db_session, app, two_sources, monkeypatch):
    _, _, claim = await admit(test_client, two_sources)
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim["contexts"][0])
    assert resolved.status_code == 201, resolved.text
    handle = resolved.json()["handle"]
    native = b'{ "id":42 }'
    provider = AsyncMock(return_value={"payload": base64.b64encode(native).decode(), "complete": True, "private": False})
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    app.dependency_overrides[get_secrets_manager] = lambda: None
    path = f"/internal/v1/connector-contexts/{handle}/page?kind=issue&page=1&limit=100"
    for _ in range(5):
        response = await test_client.get(path)
        assert response.status_code == 200, response.text
        assert base64.b64decode(response.json()["payload"]) == native
    exhausted = await test_client.get(path)
    assert exhausted.status_code == 409 and provider.await_count == 5


@pytest.mark.asyncio
@pytest.mark.parametrize("limit", [1, 10])
async def test_actions_page_route_reuses_selected_source_and_shared_budget(test_client, db_session, app, two_sources, monkeypatch, limit):
    _, _, claim = await admit(test_client, two_sources)
    github = next(context for context in claim["contexts"] if context["grant_id"] == two_sources["body"]["grant_ids"][1])
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=github)
    assert resolved.status_code == 201, resolved.text
    handle = resolved.json()["handle"]
    provider = AsyncMock(return_value={"payload": base64.b64encode(b'{"workflow_runs":[]}').decode(), "complete": True, "private": False})
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    app.dependency_overrides[get_secrets_manager] = lambda: None
    prefix = f"/internal/v1/connector-contexts/{handle}/page?kind=workflow_run&page=1&limit="
    invalid = await test_client.get(prefix + "100")
    assert invalid.status_code == 409 and provider.await_count == 0
    for _ in range(5):
        page = await test_client.get(prefix + str(limit))
        assert page.status_code == 200, page.text
    assert (await test_client.get(prefix + str(limit))).status_code == 409
    assert provider.await_count == 5
    assert all(call.args[2:5] == (None, "workflow_run", 1) and call.args[5] == limit for call in provider.await_args_list)


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["flag_off", "revoked_grant", "foreign_repository", "foreign_cell"])
async def test_actions_page_route_refuses_inactive_or_foreign_authority(test_client, db_session, app, two_sources, monkeypatch, boundary):
    _, _, claim = await admit(test_client, two_sources)
    github = next(context for context in claim["contexts"] if context["grant_id"] == two_sources["body"]["grant_ids"][1])
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=github)
    assert resolved.status_code == 201, resolved.text
    provider = AsyncMock(return_value={"payload": base64.b64encode(b'{"workflow_runs":[]}').decode(), "complete": True, "private": False})
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    app.dependency_overrides[get_secrets_manager] = lambda: None
    path = f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page?kind=workflow_run&page=1&limit=10"
    if boundary == "flag_off":
        monkeypatch.setenv("DEVLAKE_COLLECTION_ENABLED", "false")
    elif boundary == "revoked_grant":
        grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], github["grant_id"]))
        grant.state = "revoked"
        await db_session.commit()
    elif boundary == "foreign_repository":
        grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], github["grant_id"]))
        binding = await db_session.get(ProductSourceBinding, (two_sources["tenant"], grant.binding_id))
        binding.native_id = "43"
        await db_session.commit()
    else:
        context = await db_session.scalar(select(ConnectorOperationContext).where(ConnectorOperationContext.id == resolved.json()["handle"]))
        context.cell_id = "foreign-cell"
        await db_session.commit()
    response = await test_client.get(path)
    assert response.status_code in (403, 404, 409, 503)
    provider.assert_not_awaited()


@pytest.mark.asyncio
async def test_github_deployment_pages_preserve_native_observations():
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": True}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=repository), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    repo_url = "https://api.github.com/repos/example-org/ci-repo"
    deployment_url = repo_url + "/deployments/91"
    deployments = [{"id": 91, "repository_url": repo_url, "environment": "development", "created_at": "2026-10-02T00:00:00Z"}]
    statuses = [
        {"id": 101, "deployment_url": deployment_url, "state": "failure", "created_at": "2026-10-02T00:01:00Z"},
        {"id": 102, "deployment_url": deployment_url, "state": "success", "created_at": "2026-10-02T00:02:00Z"},
    ]
    requests = []

    def provider(request):
        requests.append(request)
        if request.url.path == "/repositories/42/deployments":
            return httpx.Response(200, json=deployments)
        if request.url.path == "/repos/example-org/ci-repo/deployments/91":
            return httpx.Response(200, json=deployments[0])
        assert request.url.path == "/repos/example-org/ci-repo/deployments/91/statuses"
        return httpx.Response(200, json=statuses)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        listed = await provider_page(binding, connection, None, "deployment", 1, 10, client=client, github_client=github)
        observed = await provider_page(binding, connection, None, "deployment_status", 1, 10, client=client, github_client=github, deployment_id="91")
    assert json.loads(base64.b64decode(listed["payload"])) == deployments
    assert json.loads(base64.b64decode(observed["payload"])) == statuses
    assert listed["private"] is True and listed["complete"] is True
    assert observed["private"] is True and observed["complete"] is True
    assert dict(requests[0].url.params) == {"per_page": "10", "page": "1"}
    assert dict(requests[2].url.params) == {"per_page": "10", "page": "1"}
    assert github.get_installation_repository.await_count == 4


@pytest.mark.asyncio
async def test_github_deployment_broker_envelope_normalizes_without_forging_repository():
    sys.path.insert(0, str(Path(__file__).resolve().parents[3]))
    from insights.adapters import deployment_evidence, repository_deployments

    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": True}
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(return_value=repository), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    repository_url = "https://api.github.com/repos/example-org/ci-repo"
    deployment = {
        "id": 91,
        "repository_url": repository_url,
        "url": repository_url + "/deployments/91",
        "environment": "development",
        "created_at": "2026-11-01T10:00:00Z",
    }
    status = {"id": 101, "deployment_url": deployment["url"], "state": "failure", "created_at": "2026-11-01T10:02:00Z"}
    raw_deployment = (
        b'[ { "id": 91, "repository_url": "https://api.github.com/repos/example-org/ci-repo",'
        b' "url": "https://api.github.com/repos/example-org/ci-repo/deployments/91",'
        b' "environment": "development", "created_at": "2026-11-01T10:00:00Z" } ]'
    )
    raw_status = json.dumps([status], separators=(",", ":")).encode()

    def provider(request):
        if request.url.path == "/repositories/42/deployments":
            return httpx.Response(200, content=raw_deployment)
        if request.url.path.endswith("/statuses"):
            return httpx.Response(200, content=raw_status)
        return httpx.Response(200, json=deployment)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        listed = await provider_page(binding, connection, None, "deployment", 1, 10, client=client, github_client=github)
        statuses = await provider_page(binding, connection, None, "deployment_status", 1, 10, client=client, github_client=github, deployment_id="91")
    assert base64.b64decode(listed["payload"]) == raw_deployment
    assert base64.b64decode(statuses["payload"]) == raw_status
    assert listed["source_native_id"] == statuses["source_native_id"] == "42"
    assert listed["source_repository_url"] == statuses["source_repository_url"] == repository_url
    context = {
        "provider": "github",
        "source_native_id": listed["source_native_id"],
        "source_repository_url": listed["source_repository_url"],
        "tenant_id": "tenant",
        "project_id": "project",
        "product_id": "product",
        "source_connection_id": "github-app",
        "policy_revision": "policy-1",
        "observed_at": "2026-11-01T10:10:00Z",
    }
    (document,) = repository_deployments.repository_documents(json.loads(raw_deployment)[0], json.loads(raw_status)[0], **context)
    (normalized,) = deployment_evidence.normalize(document, tenant_id="tenant", project_id="project", source_connection_id="github-app")
    assert (
        normalized["deployment_id"],
        normalized["native_status_id"],
        normalized["outcome"],
        normalized["target_verified_outcome"],
        normalized["source_native_id"],
        normalized["source_repository_url"],
    ) == ("91", "101", "failed", "unknown", "42", repository_url)
    assert "target_verification_missing" in normalized["gaps"]
    with pytest.raises(ValueError, match="foreign repository"):
        repository_deployments.repository_documents(
            {**deployment, "repository_url": "https://api.github.com/repos/foreign/ci-repo"}, status, **context
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["foreign_deployment", "foreign_status", "duplicate_status", "oversized_status", "changed_repository"])
async def test_github_deployment_pages_deny_foreign_or_incomplete_reads(failure):
    connection = ChannelTenantMap(provider="github", installation_id="17", provider_scope_id="27", org_id="tenant")
    binding = SimpleNamespace(provider="github", native_id="42", namespace="27", tenant_id="tenant")
    repository = {"id": 42, "owner": {"id": 27, "login": "example-org"}, "name": "ci-repo", "full_name": "example-org/ci-repo", "private": False}
    changed = {**repository, "id": 43} if failure == "changed_repository" else repository
    github = SimpleNamespace(
        get_installation_repository=AsyncMock(side_effect=[repository, changed]), get_installation_token=AsyncMock(return_value="fixture-only")
    )
    deployment_url = "https://api.github.com/repos/example-org/ci-repo/deployments/91"
    deployment = {"id": 91, "repository_url": "https://api.github.com/repos/example-org/ci-repo", "created_at": "2026-10-02T00:00:00Z"}
    if failure == "foreign_deployment":
        deployment["repository_url"] = "https://api.github.com/repos/foreign/ci-repo"
    status = {"id": 101, "deployment_url": deployment_url, "state": "failure", "created_at": "2026-10-02T00:01:00Z"}
    if failure == "foreign_status":
        status["deployment_url"] += "0"
    if failure == "oversized_status":
        status["description"] = "x" * (8 * 1024 * 1024)

    def provider(request):
        if request.url.path.endswith("/statuses"):
            return httpx.Response(200, json=[status, status] if failure == "duplicate_status" else [status])
        return httpx.Response(200, json=deployment)

    async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
        with pytest.raises(HTTPException) as denied:
            await provider_page(binding, connection, None, "deployment_status", 1, 10, client=client, github_client=github, deployment_id="91")
    assert denied.value.status_code == 409
    assert denied.value.detail["code"] == "source_read_unavailable"


@pytest.mark.asyncio
async def test_github_deployment_route_rejects_revocation_and_unbound_status(test_client, db_session, app, two_sources, monkeypatch):
    _, _, claim = await admit(test_client, two_sources)
    github = next(context for context in claim["contexts"] if context["grant_id"] == two_sources["body"]["grant_ids"][1])
    resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=github)
    assert resolved.status_code == 201, resolved.text
    provider = AsyncMock(return_value={"payload": base64.b64encode(b"[]").decode(), "complete": True, "private": False})
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    app.dependency_overrides[get_secrets_manager] = lambda: None
    prefix = f"/internal/v1/connector-contexts/{resolved.json()['handle']}/page?kind=deployment_status&page=1&limit=10"
    for suffix in ("", "&deployment_id=0", "&deployment_id=91&parent_id=7"):
        denied = await test_client.get(prefix + suffix)
        assert denied.status_code == 409
    provider.assert_not_awaited()
    grant = await db_session.get(ConnectorCollectionGrant, (two_sources["tenant"], github["grant_id"]))
    grant.state = "revoked"
    await db_session.commit()
    denied = await test_client.get(prefix + "&deployment_id=91")
    assert denied.status_code in (403, 404, 409, 503)
    provider.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method,tool", [("service_account", "getJiraBoardConfig"), ("forge_app", "jira:board")])
async def test_shared_jira_board_uses_pinned_system_adapter(monkeypatch, method, tool):
    credential = SimpleNamespace(id="credential", org_id="tenant")
    binding = SimpleNamespace(
        provider="atlassian-mcp",
        kind="tracker",
        credential_id=credential.id,
        tenant_id="tenant",
        native_id="100:91",
        namespace="site-id",
        desired={
            "jira_project_id": "100",
            "jira_project_key": "APP",
            "board_id": 91,
            "board_type": "scrum",
            "share_with_product": True,
            "product_id": "product",
        },
    )
    system = SimpleNamespace(
        revision="revision-one",
        site_id="site-id",
        connection_method=method,
        schemas={tool: {}},
    )
    current = AsyncMock(side_effect=[(credential, system), (credential, system)])
    adapter = AsyncMock(
        return_value={
            "upstream_tool": tool,
            "data": {"id": 91, "type": "scrum", "name": "Pinned board", "location": {"projectId": 100, "projectKey": "APP"}},
        }
    )
    monkeypatch.setattr("src.internal.connector_source_broker.current_system", current)
    monkeypatch.setattr("src.internal.connector_source_broker.adapter_read", adapter)
    db = SimpleNamespace(expire_all=Mock())
    page = await provider_page(binding, credential, None, "board", 1, 100, db=db, product_id="product")
    assert json.loads(base64.b64decode(page["payload"])) == {
        "id": 91,
        "name": "Pinned board",
        "type": "scrum",
        "location": {"projectId": 100, "projectKey": "APP"},
    }
    assert page["complete"] is True
    assert current.await_count == 2 and db.expire_all.call_count == 1
    current.assert_any_await(db, "credential", "tenant", "product", lock=True)
    adapter.assert_awaited_once_with(system, "board", {"boardId": 91}, timeout=20)


@pytest.mark.asyncio
@pytest.mark.parametrize("method,tool", [("service_account", "getJiraBoardConfig"), ("forge_app", "jira:board")])
@pytest.mark.parametrize(
    "failure",
    [
        "missing_product",
        "wrong_tenant",
        "foreign_board",
        "foreign_project",
        "unshared",
        "wrong_product",
        "wrong_kind",
        "issue",
        "wrong_page",
        "wrong_site",
        "unsupported_method",
        "missing_capability",
        "wrong_result",
        "wrong_tool",
        "missing_tool",
        "foreign_location",
        "foreign_key",
        "missing_location",
        "boolean_project",
        "missing_name",
        "blank_name",
        "changed_revision",
        "changed_site",
        "changed_method",
        "changed_capability",
        "adapter_denied",
    ],
)
async def test_shared_jira_board_refuses_unbound_or_changed_work(monkeypatch, failure, method, tool):
    credential = SimpleNamespace(id="credential", org_id="tenant")
    binding = SimpleNamespace(
        provider="atlassian-mcp",
        kind="tracker",
        credential_id=credential.id,
        tenant_id="tenant",
        native_id="100:91",
        namespace="site-id",
        desired={
            "jira_project_id": "100",
            "jira_project_key": "APP",
            "board_id": 91,
            "board_type": "scrum",
            "share_with_product": True,
            "product_id": "product",
        },
    )
    system = SimpleNamespace(
        revision="revision-one",
        site_id="site-id",
        connection_method=method,
        schemas={tool: {}},
    )
    after = SimpleNamespace(**vars(system))
    db = SimpleNamespace(expire_all=Mock())
    adapter = AsyncMock(
        return_value={
            "upstream_tool": tool,
            "data": {"id": 91, "type": "scrum", "name": "Pinned board", "location": {"projectId": 100, "projectKey": "APP"}},
        }
    )
    current = AsyncMock(side_effect=[(credential, system), (credential, after)])
    monkeypatch.setattr("src.internal.connector_source_broker.current_system", current)
    monkeypatch.setattr("src.internal.connector_source_broker.adapter_read", adapter)
    product_id = "product"
    kind = "board"
    page = 1
    if failure == "missing_product":
        product_id = None
    elif failure == "wrong_tenant":
        credential.org_id = "foreign"
    elif failure == "foreign_board":
        binding.desired["board_id"] = 92
    elif failure == "foreign_project":
        binding.desired["jira_project_id"] = "200"
    elif failure == "unshared":
        binding.desired["share_with_product"] = False
    elif failure == "wrong_product":
        binding.desired["product_id"] = "foreign"
    elif failure == "wrong_kind":
        binding.kind = "repository"
    elif failure == "issue":
        kind = "issue"
    elif failure == "wrong_page":
        page = 2
    elif failure == "wrong_site":
        system.site_id = "foreign"
    elif failure == "unsupported_method":
        system.connection_method = "forge"
    elif failure == "missing_capability":
        system.schemas = {}
    elif failure == "wrong_result":
        adapter.return_value = {"upstream_tool": tool, "data": {"id": 92, "type": "scrum"}}
    elif failure == "wrong_tool":
        adapter.return_value["upstream_tool"] = "getJiraBoardIssueData"
    elif failure == "missing_tool":
        del adapter.return_value["upstream_tool"]
    elif failure == "foreign_location":
        adapter.return_value["data"]["location"]["projectId"] = 200
    elif failure == "foreign_key":
        adapter.return_value["data"]["location"]["projectKey"] = "OTHER"
    elif failure == "missing_location":
        del adapter.return_value["data"]["location"]
    elif failure == "boolean_project":
        adapter.return_value["data"]["location"]["projectId"] = True
    elif failure == "missing_name":
        del adapter.return_value["data"]["name"]
    elif failure == "blank_name":
        adapter.return_value["data"]["name"] = "  "
    elif failure == "changed_revision":
        after.revision = "revision-two"
    elif failure == "changed_site":
        after.site_id = "foreign"
    elif failure == "changed_method":
        after.connection_method = "forge_app" if method == "service_account" else "service_account"
    elif failure == "changed_capability":
        after.schemas = {}
    else:
        adapter.side_effect = HTTPException(403, detail={"error": "adapter_denied"})
    with pytest.raises(HTTPException) as refused:
        await provider_page(binding, credential, None, kind, page, 100, db=db, product_id=product_id)
    assert refused.value.status_code == 409 and refused.value.detail == {"code": "source_read_unavailable"}
    preflight = {"missing_product", "wrong_tenant", "foreign_board", "foreign_project", "unshared", "wrong_product", "wrong_kind", "wrong_page"}
    if failure in preflight:
        adapter.assert_not_awaited()
        current.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("method,tool", [("service_account", "getJiraBoardIssueData"), ("forge_app", "jira:issues")])
async def test_shared_jira_issue_pages_retain_scope_and_opaque_continuation(monkeypatch, method, tool):
    credential = SimpleNamespace(id="credential", org_id="tenant")
    binding = SimpleNamespace(
        provider="atlassian-mcp",
        kind="tracker",
        credential_id="credential",
        tenant_id="tenant",
        native_id="100:91",
        namespace="site-id",
        desired={
            "jira_project_id": "100",
            "jira_project_key": "APP",
            "board_id": 91,
            "board_type": "scrum",
            "share_with_product": True,
            "product_id": "product",
        },
    )
    system = SimpleNamespace(revision="rev", site_id="site-id", connection_method=method, schemas={tool: {}})
    current = AsyncMock(return_value=(credential, system))
    adapter = AsyncMock(
        side_effect=[
            {
                "upstream_tool": tool,
                "data": {
                    "issues": [{"id": "7", "fields": {"project": {"id": "100"}}}],
                    "nextPageToken": "opaque-token",
                    "isLast": False,
                },
            },
            {"upstream_tool": tool, "data": {"issues": [{"id": "8", "fields": {"project": {"id": "100"}}}], "isLast": True}},
        ]
    )
    monkeypatch.setattr("src.internal.connector_source_broker.current_system", current)
    monkeypatch.setattr("src.internal.connector_source_broker.adapter_read", adapter)
    db = SimpleNamespace(expire_all=Mock())
    first = await provider_page(binding, credential, None, "issue", 1, 100, db=db, product_id="product")
    second = await provider_page(binding, credential, None, "issue", 2, 100, db=db, product_id="product", page_token=first["next_token"])
    assert not first["complete"] and second["complete"]
    assert first["connection_revision"] == second["connection_revision"] == "rev"
    assert "opaque-token" not in base64.b64decode(first["payload"]).decode()
    assert adapter.await_args_list[0].args[2]["boardId"] == 91
    assert adapter.await_args_list[0].args[2]["jql"] == "project IN (100) ORDER BY Rank ASC"
    assert adapter.await_args_list[1].args[2]["nextPageToken"] == "opaque-token"
    assert current.await_count == 4

    adapter.side_effect = None
    adapter.return_value = {"upstream_tool": "searchJiraIssuesUsingJql", "data": {"issues": []}}
    with pytest.raises(HTTPException) as refused:
        await provider_page(binding, credential, None, "issue", 1, 100, db=db, product_id="product")
    assert refused.value.detail == {"code": "source_read_unavailable"}


@pytest.mark.asyncio
@pytest.mark.parametrize("method,tool", [("service_account", "getJiraBoardIssueData"), ("forge_app", "jira:issues")])
@pytest.mark.parametrize(
    "data,token",
    [
        ({"issues": [{"id": "7", "fields": {"project": {"id": "101"}}}]}, None),
        ({"issues": [{"id": "7", "fields": {"project": {"id": "100", "key": "OTHER"}}}]}, None),
        ({"issues": [], "nextPageToken": "replayed"}, "replayed"),
        ({"issues": [], "isLast": False}, None),
        ({"issues": [], "nextPageToken": "x" * 2049}, None),
        ({"issues": [{"id": "bad", "fields": {"project": {"id": "100"}}}]}, None),
        ({"issues": [], "isLast": "false"}, None),
        ({"issues": [], "nextPageToken": "opaque"}, None),
        (None, None),
    ],
)
async def test_shared_jira_issue_pages_refuse_foreign_or_replayed_data(monkeypatch, data, token, method, tool):
    credential = SimpleNamespace(id="credential", org_id="tenant")
    binding = SimpleNamespace(
        provider="atlassian-mcp",
        kind="tracker",
        credential_id="credential",
        tenant_id="tenant",
        native_id="100:91",
        namespace="site-id",
        desired={
            "jira_project_id": "100",
            "jira_project_key": "APP",
            "board_id": 91,
            "board_type": "scrum",
            "share_with_product": True,
            "product_id": "product",
        },
    )
    system = SimpleNamespace(revision="rev", site_id="site-id", connection_method=method, schemas={tool: {}})
    adapter = AsyncMock(return_value={"upstream_tool": tool, "data": data} if data is not None else None)
    monkeypatch.setattr("src.internal.connector_source_broker.current_system", AsyncMock(return_value=(credential, system)))
    monkeypatch.setattr("src.internal.connector_source_broker.adapter_read", adapter)
    with pytest.raises(HTTPException) as refused:
        await provider_page(
            binding, credential, None, "issue", 2 if token else 1, 100, db=SimpleNamespace(expire_all=Mock()), product_id="product", page_token=token
        )
    assert refused.value.status_code == 409 and refused.value.detail == {"code": "source_read_unavailable"}
    adapter.assert_awaited_once()


@pytest.mark.asyncio
async def test_shared_jira_issue_route_persists_private_cursor_and_denies_replay(test_client, db_session, two_sources, monkeypatch):
    from sqlalchemy import select

    from src.products.models import ProductOperation, ProductSourceBinding

    await admit(test_client, two_sources)
    children = (await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "collectConnectorSource"))).all()
    binding = await db_session.scalar(select(ProductSourceBinding).where(ProductSourceBinding.credential_id == two_sources["credential"].id))
    child = next(child for child in children if child.binding_id == binding.id)
    child_id = child.id
    binding.provider = "atlassian-mcp"
    await db_session.commit()
    context = {
        "tenant_id": two_sources["tenant"],
        "operation_id": child_id,
        "binding_id": binding.id,
        "purpose": "collection",
        "provider": binding.provider,
    }
    monkeypatch.setattr("src.internal.connector_source_broker.read_context", AsyncMock(return_value=context))
    payload = base64.b64encode(b'{"issues":[]}').decode()
    provider = AsyncMock(
        side_effect=[
            {"payload": payload, "complete": False, "private": False, "next_token": "opaque-token", "connection_revision": "rev"},
            {"payload": payload, "complete": True, "private": False, "next_token": None, "connection_revision": "rotated"},
            {"payload": payload, "complete": False, "private": False, "next_token": "next-token", "connection_revision": "rev"},
            {"payload": payload, "complete": False, "private": False, "next_token": "opaque-token", "connection_revision": "rev"},
            {"payload": payload, "complete": True, "private": False, "next_token": None, "connection_revision": "rev"},
        ]
    )
    monkeypatch.setattr("src.internal.connector_source_broker.provider_page", provider)
    path = "/internal/v1/connector-contexts/fixture/page?kind=issue&limit=100&page="
    first = await test_client.get(path + "1")
    assert first.status_code == 200, first.text
    assert "opaque-token" not in first.text and "rev" not in first.text
    db_session.expire_all()
    for repeated in ("1", "3"):
        denied = await test_client.get(path + repeated)
        assert denied.status_code == 409 and provider.await_count == 1
    rotated = await test_client.get(path + "2")
    assert rotated.status_code == 409 and provider.await_count == 2
    second = await test_client.get(path + "2")
    assert second.status_code == 200, second.text
    assert provider.await_args_list[1].kwargs["page_token"] == "opaque-token"
    assert provider.await_args_list[2].kwargs["page_token"] == "opaque-token"
    assert (await test_client.get(path + "2")).status_code == 409
    assert (await test_client.get(path + "3")).status_code == 409
    completed = await test_client.get(path + "3")
    assert completed.status_code == 200, completed.text
    assert provider.await_args_list[4].kwargs["page_token"] == "next-token"
    db_session.expire_all()
    saved = await db_session.get(ProductOperation, (two_sources["tenant"], child_id))
    assert saved.request["read_count"] == 3 and saved.request["jira_next_token"] is None
