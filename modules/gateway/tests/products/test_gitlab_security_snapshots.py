"""Immutable GitLab capture and the existing Product/delegation boundaries."""

import base64
import hashlib
import io
import json
import zipfile
from contextlib import asynccontextmanager
from datetime import timedelta
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException

from src.gitlab.managed_source import ManagedGitlabConnection
from src.products import gitlab_snapshots as snapshots
from src.products.source_routes import BindingInput, allowed_source_ref
from src.products.source_snapshots import SourceSnapshotRequest
from src.shared.models.base import utcnow
from tests.products.test_managed_gitlab_source import managed_source_setup  # noqa: F401

COMMIT = "a" * 40
CONTENT = b"print('application')\n"
BLOB = hashlib.sha1(b"blob " + str(len(CONTENT)).encode() + b"\0" + CONTENT, usedforsecurity=False).hexdigest()


@pytest.fixture
def source(monkeypatch):
    connection = ManagedGitlabConnection(
        "product-one", "tenant-one", "https://gitlab.test/gitlab", 15, "tenant/product", "membership", "owner-sub", 7
    )
    binding = SimpleNamespace(
        id="binding-one",
        tenant_id="tenant-one",
        project_id="project-one",
        kind="repository",
        provider="gitlab",
        installation_id=None,
        credential_id=None,
        managed_gitlab_product_id="product-one",
        native_id="123",
        namespace="15",
        desired={"source_revision": COMMIT},
        observed={"source_revision": COMMIT},
    )
    ref = dict(
        tenant_id=binding.tenant_id,
        project_id=binding.project_id,
        source_connection_id=connection.id,
        record_type="repository_commit",
        record_id=binding.native_id,
        record_revision=COMMIT,
    )
    request = SourceSnapshotRequest(
        delegation_id="grant",
        delegation_revision=1,
        source_ref=ref,
        exclusions=[],
        max_bytes=65536,
        max_files=100,
        retain_until=utcnow() + timedelta(hours=1),
    )
    state = {"requests": [], "revocations": 0, "failure": None}

    def provider(req):
        state["requests"].append(req)
        assert req.method == "GET" and req.headers["authorization"] == "Bearer fixture"
        path = req.url.path
        if path.endswith("/projects/123"):
            return httpx.Response(
                200,
                json={
                    "id": 124 if state["failure"] == "foreign" else 123,
                    "namespace": {"id": 15, "kind": "group"},
                    "path_with_namespace": "tenant/product/repository",
                },
            )
        if "/commits/" in path:
            return httpx.Response(200, json={"id": "b" * 40 if state["failure"] == "commit" else COMMIT})
        if path.endswith("/tree"):
            assert req.url.params["ref"] == COMMIT
            tree = [{"id": BLOB, "path": "app.py", "type": "blob", "mode": "100644"}]
            if state["failure"] == "traversal":
                tree[0]["path"] = "../app.py"
            if state["failure"] == "symlink":
                tree[0]["mode"] = "120000"
            if state["failure"] == "duplicate":
                tree *= 2
            return httpx.Response(200, json=tree, headers={} if state["failure"] == "pagination" else {"X-Next-Page": ""})
        if "/blobs/" in path or "/files/" in path:
            data = b"tampered" if state["failure"] == "blob" else CONTENT
            identity = {"sha": BLOB} if "/blobs/" in path else {"blob_id": BLOB, "file_path": "ARCHITECTURE.md", "commit_id": COMMIT}
            if state["failure"] == "wrong_digest_field":
                identity = {"id": BLOB}
            return httpx.Response(
                200,
                json={
                    **identity,
                    "size": len(CONTENT),
                    "encoding": "base64",
                    "content": base64.b64encode(data).decode(),
                },
            )
        raise AssertionError(path)

    @asynccontextmanager
    async def native(connection_value):
        assert connection_value == connection
        try:
            async with httpx.AsyncClient(transport=httpx.MockTransport(provider)) as client:
                yield client, {"Authorization": "Bearer fixture"}
        finally:
            state["revocations"] += 1

    monkeypatch.setattr(snapshots, "native_oauth", native)
    return binding, connection, request, state


async def test_repository_capture_seals_original_commit_and_blobs(source):
    binding, connection, request, state = source
    content, manifest, count, media = await snapshots.capture(binding, connection, request)
    assert count == 1 and media == "application/zip"
    with zipfile.ZipFile(io.BytesIO(content)) as archive:
        assert archive.namelist() == ["app.py"]
        assert archive.read("app.py") == CONTENT
    assert json.loads(manifest)["files"] == [
        {
            "path": "app.py",
            "source_ref": request.source_ref.model_dump(),
            "source_revision": COMMIT,
            "bytes": len(CONTENT),
            "sha256": hashlib.sha256(CONTENT).hexdigest(),
        }
    ]
    assert state["revocations"] == 1


@pytest.mark.parametrize("failure", ["foreign", "commit", "blob", "wrong_digest_field", "traversal", "symlink", "duplicate", "pagination"])
async def test_capture_rejects_foreign_or_incomplete_provider_content(source, failure):
    binding, connection, request, state = source
    state["failure"] = failure
    with pytest.raises(HTTPException):
        await snapshots.capture(binding, connection, request)
    assert state["revocations"] == 1


async def test_capture_honors_size_count_and_exclusions(source):
    binding, connection, request, state = source
    with pytest.raises(HTTPException):
        await snapshots.capture(binding, connection, request.model_copy(update={"max_bytes": 1}))
    state["requests"].clear()
    with pytest.raises(HTTPException, match="empty_source_selection"):
        await snapshots.capture(binding, connection, request.model_copy(update={"exclusions": ["app.py"]}))
    assert not any("/blobs/" in req.url.path for req in state["requests"])


async def test_document_capture_uses_pinned_commit_and_blob_revision(source):
    binding, connection, request, state = source
    binding.kind, binding.native_id = "document", "123:ARCHITECTURE.md"
    ref = request.source_ref.model_copy(update={"record_id": binding.native_id, "record_type": "document", "record_revision": BLOB})
    request = request.model_copy(update={"source_ref": ref})
    content, manifest, count, media = await snapshots.capture(binding, connection, request)
    assert content == CONTENT and count == 1 and media == "text/markdown"
    assert json.loads(manifest)["source_ref"]["record_revision"] == BLOB
    assert next(req for req in state["requests"] if "/files/" in req.url.path).url.params["ref"] == COMMIT
    with pytest.raises(HTTPException):
        await snapshots.capture(binding, connection, request.model_copy(update={"source_ref": ref.model_copy(update={"record_revision": "c" * 40})}))


def test_managed_document_selection_requires_explicit_commit():
    body = {
        "provider": "gitlab",
        "kind": "document",
        "connection_ref": {"kind": "managed_gitlab", "id": "product"},
        "namespace": "15",
        "native_id": "123:ARCHITECTURE.md",
    }
    with pytest.raises(ValueError):
        BindingInput.model_validate(body)
    assert BindingInput.model_validate({**body, "source_revision": COMMIT}).source_revision == COMMIT


def test_delegated_source_matches_managed_connection_and_exact_revision(source):
    binding, _, request, _ = source
    grant = SimpleNamespace(tenant_id=binding.tenant_id, project_id=binding.project_id, sources=[request.source_ref.model_dump()], execution_scope={})
    assert allowed_source_ref(grant, binding) == request.source_ref.model_dump()
    binding.managed_gitlab_product_id = "other-product"
    assert allowed_source_ref(grant, binding) is None


async def test_snapshot_resolution_rejects_absent_expired_and_wrong_service_grants(source, monkeypatch):
    binding, _, request, _ = source
    from src.l5_service_identity import worker_id

    async def unexpected(*args, **kwargs):
        raise AssertionError("Invalid delegation must not resolve an owner connection")

    monkeypatch.setattr("src.products.source_routes.connection_access", unexpected)
    assert await snapshots.capture_connection(None, binding) is None
    grant = SimpleNamespace(service_id=worker_id("security"), revoked_at=None, expires_at=utcnow() - timedelta(seconds=1))
    assert await snapshots.capture_connection(None, binding, grant=grant) is None
    grant.service_id = worker_id("devops")
    assert await snapshots.capture_connection(None, binding, grant=grant) is None


@pytest.mark.parametrize("service,capabilities", [("security", ["code_vulnerabilities"]), ("devops", ["release_readiness"])])
async def test_delegated_capture_requires_current_parent_and_exact_source(source, monkeypatch, service, capabilities):
    binding, connection, request, _ = source
    from src.l5_service_identity import worker_id

    current = {"allowed": True, "owners": []}

    async def parent(db, grant):
        return current["allowed"]

    async def owner_connection(db, actor, selected):
        assert selected is binding and actor.account_type == "human"
        assert actor.org_id == binding.tenant_id and not actor.is_admin
        current["owners"].append(actor.user_id)
        return connection

    monkeypatch.setattr("src.shared.identity.product_scope.current_l5_parent", parent)
    monkeypatch.setattr("src.products.source_routes.connection_access", owner_connection)
    grant = SimpleNamespace(
        service_id=worker_id(service),
        capabilities=capabilities,
        revoked_at=None,
        expires_at=utcnow() + timedelta(hours=1),
        operations=["source:read", "source:pin"],
        product_id=connection.id,
        tenant_id=binding.tenant_id,
        project_id=binding.project_id,
        created_by="consenting-owner",
        sources=[request.source_ref.model_dump()],
        execution_scope={},
    )
    selected = await snapshots.capture_connection(None, binding, grant=grant)
    assert selected is connection
    assert (await snapshots.capture(binding, selected, request))[2] == 1
    current["allowed"] = False
    assert await snapshots.capture_connection(None, binding, grant=grant) is None
    current["allowed"] = True
    grant.sources[0]["record_revision"] = "b" * 40
    assert await snapshots.capture_connection(None, binding, grant=grant) is None
    grant.sources = [request.source_ref.model_dump()]
    grant.revoked_at = utcnow()
    assert await snapshots.capture_connection(None, binding, grant=grant) is None
    assert current["owners"] == ["consenting-owner"]


async def test_gitlab_capture_rejects_broader_devops_capability_grant(source):
    from src.l5_service_identity import worker_id

    binding, _, _, _ = source
    for capabilities in (["investigation"], ["release_readiness", "investigation"], []):
        grant = SimpleNamespace(service_id=worker_id("devops"), capabilities=capabilities)
        assert await snapshots.capture_connection(None, binding, grant=grant) is None


def test_gitlab_base_capture_requires_exact_consented_base_and_current_head(source):
    from src.l5_service_identity import worker_id
    from src.products.source_routes import source_ref_authorized

    binding, _, request, _ = source
    head = request.source_ref.model_dump()
    base = {**head, "record_revision": "b" * 40}
    grant = SimpleNamespace(tenant_id=binding.tenant_id, project_id=binding.project_id,
                            service_id=worker_id("devops"), capabilities=["release_readiness"],
                            sources=[base, head], execution_scope={"sources": [base, head]})
    assert source_ref_authorized(grant, binding, base)
    assert not source_ref_authorized(grant, binding, {**base, "record_revision": "c" * 40})
    grant.execution_scope = {"sources": [head]}
    assert not source_ref_authorized(grant, binding, base)
    grant.execution_scope = {"sources": [base, head]}
    binding.observed = {"source_revision": "d" * 40}
    assert not source_ref_authorized(grant, binding, base)


async def test_managed_document_binding_checks_native_content_and_revoked_home(managed_source_setup, test_client, db_session, source_member):  # noqa: F811
    from src.gitlab.managed_source import binding_connection
    from src.products.models import ProductSourceBinding
    from tests.products.test_i08_api import mutation

    fixture = managed_source_setup

    async def provider(request):
        if request.url.path.endswith("/projects/5"):
            return httpx.Response(200, json=fixture["repository"])
        if "/commits/" in request.url.path:
            return httpx.Response(200, json={"id": COMMIT})
        assert request.url.path.endswith("/repository/files/ARCHITECTURE.md")
        assert request.url.params["ref"] == COMMIT
        return httpx.Response(
            200,
            json={
                "file_path": "ARCHITECTURE.md",
                "commit_id": COMMIT,
                "blob_id": BLOB,
                "encoding": "base64",
                "size": len(CONTENT),
                "content": base64.b64encode(CONTENT).decode(),
            },
        )

    fixture["state"]["provider_request"] = provider
    created = await test_client.post(
        fixture["root"] + "/bindings",
        json={**fixture["selection"], "kind": "document", "native_id": "5:ARCHITECTURE.md", "source_revision": COMMIT},
        headers=mutation(1, "gitlab_document_bind_1234"),
    )
    assert created.status_code == 201, created.text
    verified = await test_client.post(
        fixture["root"] + "/bindings/" + created.json()["id"] + "/verify",
        headers=mutation(2, "gitlab_document_verify_1234"),
    )
    assert verified.status_code == 202, verified.text
    assert verified.json()["status"] == "succeeded", verified.text
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, created.json()["id"]))
    assert binding.observed["source_revision"] == BLOB
    assert await binding_connection(db_session, source_member, binding) is not None
    fixture["home"].members = {}
    await db_session.commit()
    assert await binding_connection(db_session, source_member, binding) is None
    assert fixture["state"]["exchanges"] == fixture["state"]["revocations"] == 1


async def test_managed_repository_pin_uses_live_commit_and_preserves_profile_scope(managed_source_setup, test_client):  # noqa: F811
    from tests.products.test_i08_api import mutation

    fixture = managed_source_setup
    created = await test_client.post(fixture["root"] + "/bindings", json=fixture["selection"], headers=mutation(1, "gitlab_scan_bind_1234"))
    assert created.status_code == 201, created.text
    binding_id = created.json()["id"]

    async def provider(request):
        assert request.method == "GET"
        if request.url.path.endswith("/projects/5"):
            return httpx.Response(200, json=fixture["repository"])
        assert request.url.path.endswith("/repository/commits/" + COMMIT)
        return httpx.Response(200, json={"id": COMMIT})

    fixture["state"]["provider_request"] = provider
    response = await test_client.patch(
        fixture["root"] + f"/bindings/{binding_id}/revision", json={"source_revision": COMMIT}, headers=mutation(2, "gitlab_scan_repin_1234")
    )
    assert response.status_code == 200, response.text
    assert response.json()["binding"]["source_revision"] == COMMIT
    assert response.json()["binding"]["selection"]["connection_ref"] == fixture["selection"]["connection_ref"]
    assert fixture["state"]["exchanges"] == fixture["state"]["revocations"] == 1
