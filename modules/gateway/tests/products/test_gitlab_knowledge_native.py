"""Native Product GitLab grant -> OAuth -> pinned archive; no worker token."""

import base64
import io
import zipfile
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from sqlalchemy import delete

from src.knowledge import gitlab_source
from src.shared.models.organization import TeamMembership
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401


async def test_native_knowledge_archive_uses_existing_home_and_revokes_tokens(managed_gitlab_source, db_session, source_member):  # noqa: F811
    fixture = managed_gitlab_source
    source = fixture["product"]
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("coach-sha/README.md", "Native Product knowledge")

    async def provider(request):
        if request.url.path.endswith("/repository/commits/main"):
            return httpx.Response(200, json={"id": "a" * 40})
        if request.url.path.endswith("/repository/archive.zip"):
            assert request.url.params["sha"] == "a" * 40
            return httpx.Response(200, content=archive.getvalue())
        if request.url.path.endswith("/projects/5"):
            return httpx.Response(200, json=fixture["repository"])
        raise AssertionError(str(request.url))

    fixture["state"]["provider_request"] = provider
    grant = await gitlab_source.grant(db_session, source_member.org_id, source.id, fixture["binding_id"], source_member.user_id)
    assert grant["provider"] == "gitlab"
    assert grant["source_revision"] == "a" * 40
    assert not any("token" in key for key in grant)
    authority = SimpleNamespace(tenant_id=source_member.org_id, product_id=source.id, product_source=grant, source_ref=grant["source_ref"])
    result = await gitlab_source.archive(db_session, authority, grant["source_revision"])
    assert base64.b64decode(result["archive"]) == archive.getvalue()
    assert fixture["state"]["exchanges"] == fixture["state"]["revocations"]
    before = fixture["state"]["exchanges"]
    await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    await db_session.commit()
    with pytest.raises(HTTPException):
        await gitlab_source.archive(db_session, authority, grant["source_revision"])
    assert fixture["state"]["exchanges"] == before


async def test_external_knowledge_uses_owned_connection_and_rechecks_approval(
    managed_gitlab_source,  # noqa: F811
    db_session,
    source_member,
    monkeypatch,
):
    from unittest.mock import AsyncMock

    from src.gitlab import service
    from src.products.models import ProductSourceBinding
    from src.shared.models.vault import UserCredential

    fixture = managed_gitlab_source
    product = fixture["product"]
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, fixture["binding_id"]))
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        service="gitlab",
        credential_type="api_key",
        label="Existing external GitLab",
        secret_arn="fixture-secret",
        provider="gitlab",
    )
    db_session.add(credential)
    await db_session.flush()
    binding.managed_gitlab_product_id = None
    binding.credential_id = credential.id
    binding.namespace = "external/nested/coach"
    await db_session.commit()
    instance = "https://gitlab.external.test"
    association = {"active": True, "owner": source_member.user_id, "repo": binding.namespace, "instance": instance, "revision": "v1"}
    monkeypatch.setattr(service, "provider", AsyncMock(return_value=({"id": "external", "url": instance}, {"projects": {"external:5": association}})))
    roots = [SimpleNamespace(source="gitlab", instance=instance, project_id=5, tenant_id=source_member.org_id, repo=binding.namespace)]
    monkeypatch.setattr(service, "root_bindings", lambda: roots)
    secret_reads = []

    def secret(arn):
        secret_reads.append(arn)
        return "fixture-private-token"

    monkeypatch.setattr("src.shared.services.secrets_manager.SecretsManagerHelper", lambda: SimpleNamespace(get_secret=secret))
    archive = io.BytesIO()
    with zipfile.ZipFile(archive, "w") as output:
        output.writestr("coach-sha/README.md", "External Product knowledge")

    async def provider(request):
        assert request.url.host == "gitlab.external.test"
        assert request.headers["private-token"] == "fixture-private-token"
        if request.url.path.endswith("/repository/commits/main"):
            return httpx.Response(200, json={"id": "b" * 40})
        if request.url.path.endswith("/repository/archive.zip"):
            assert request.url.params["sha"] == "b" * 40
            return httpx.Response(200, content=archive.getvalue())
        assert request.url.path.endswith("/projects/5")
        return httpx.Response(200, json={"id": 5, "path_with_namespace": binding.namespace, "default_branch": "main"})

    monkeypatch.setattr(
        gitlab_source,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs),
            HTTPError=httpx.HTTPError,
        ),
    )
    grant = await gitlab_source.grant(db_session, source_member.org_id, product.id, binding.id, source_member.user_id)
    authority = SimpleNamespace(tenant_id=source_member.org_id, product_id=product.id, product_source=grant, source_ref=grant["source_ref"])
    result = await gitlab_source.archive(db_session, authority, grant["source_revision"])
    assert base64.b64decode(result["archive"]) == archive.getvalue()
    assert "fixture-private-token" not in str(grant) + str(result)
    reads = len(secret_reads)
    association["revision"] = "v2"
    with pytest.raises(HTTPException):
        await gitlab_source.archive(db_session, authority, grant["source_revision"])
    association["revision"] = "v1"
    roots.clear()
    with pytest.raises(HTTPException):
        await gitlab_source.archive(db_session, authority, grant["source_revision"])
    assert len(secret_reads) == reads
