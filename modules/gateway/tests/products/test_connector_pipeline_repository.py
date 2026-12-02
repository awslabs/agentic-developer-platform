"""Broker-observed repository revisions remain bound to the selected source."""

import base64
import json
from unittest.mock import AsyncMock

import httpx
import pytest
from sqlalchemy import select

from src.internal.connector_pipeline_policy import pipeline_identities
from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorEvidenceDependency
from tests.products.test_collection_jobs import admit, two_sources  # noqa: F401


@pytest.fixture
def repository_context():
    source = {
        "tenant_id": "tenant-one",
        "project_id": "project-one",
        "source_connection_id": "opaque-github",
        "record_type": "repository",
        "record_id": "42",
        "record_revision": "source-revision",
    }
    return {"provider": "github", "source_selections": [source]}


@pytest.mark.asyncio
@pytest.mark.parametrize("malformed", [False, True])
async def test_repository_page_registers_exact_export_revision_and_retains_revocation(
    test_client,
    db_session,
    two_sources,  # noqa: F811
    app,
    monkeypatch,
    malformed,
):
    from src.auth.vault_routes import get_secrets_manager
    from src.internal import connector_source_broker as broker
    from src.products.models import ConnectorCollectionGrant, ProductSourceBinding

    selected = {**two_sources, "body": {**two_sources["body"], "grant_ids": two_sources["body"]["grant_ids"][1:]}}
    grant = await db_session.get(ConnectorCollectionGrant, (selected["tenant"], selected["body"]["grant_ids"][0]))
    source = grant.source_selections[0]
    binding = await db_session.get(ProductSourceBinding, (selected["tenant"], grant.binding_id))
    repository = {"id": int(binding.native_id), "owner": {"id": int(binding.namespace)}, "private": False, "updated_at": "2026-01-02T03:04:05Z"}
    root = {**source, "record_revision": repository["updated_at"]}
    assert root != source
    github = AsyncMock()
    github.get_installation_repository.return_value = repository
    github.get_installation_token.return_value = "synthetic-token"
    actual_provider = broker.provider_page

    def upstream(request):
        assert request.url.path == "/repositories/" + source["record_id"]
        return httpx.Response(200, json=[] if malformed else repository)

    async with httpx.AsyncClient(transport=httpx.MockTransport(upstream)) as client:

        async def provider(*args, **kwargs):
            return await actual_provider(*args, **kwargs, client=client, github_client=github)

        monkeypatch.setattr(broker, "provider_page", provider)
        app.dependency_overrides[get_secrets_manager] = lambda: None
        _, _, claim = await admit(test_client, selected)
        resolved = await test_client.post("/internal/v1/connector-contexts/resolve", json=claim["contexts"][0])
        assert resolved.status_code == 201, resolved.text
        endpoint = f"/internal/v1/connector-contexts/{resolved.json()['handle']}"
        result = await test_client.get(endpoint + "/page", params={"kind": "repository", "page": 1, "limit": 100})
        if malformed:
            assert result.status_code == 409 and result.json()["detail"]["code"] == "source_read_unavailable", result.text
            assert (
                await db_session.scalar(
                    select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(root))
                )
                is None
            )
            return
        assert result.status_code == 200, result.text
        derived = await test_client.post(endpoint + "/derive", json={"root": root})
        assert derived.status_code == 200, derived.text
        assert source in derived.json()["policy_envelope"]["dependency_identities"]
        alias = await db_session.scalar(
            select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(root))
        )
        assert alias.depends_on == [source]
        alias.state = "revoked"
        await db_session.commit()
        reread = await test_client.get(endpoint + "/page", params={"kind": "repository", "page": 1, "limit": 100})
        assert reread.status_code == 409 and reread.json()["detail"]["code"] == "policy_denied"
        assert (await test_client.post(endpoint + "/derive", json={"root": root})).status_code == 409


@pytest.mark.asyncio
@pytest.mark.parametrize("row", [{"id": 43}, {"id": True}, {"id": "42"}, [], {"id": 42, "updated_at": "invalid"}])
async def test_repository_identity_rejects_foreign_or_malformed_response(repository_context, row):
    current = repository_context
    payload = base64.b64encode(json.dumps(row).encode()).decode()
    with pytest.raises(ValueError):
        pipeline_identities(current, "repository", {"payload": payload}, 100, None)


@pytest.mark.asyncio
async def test_repository_matching_source_revision_has_no_self_dependency(repository_context):
    current = repository_context
    row = {"id": 42, "updated_at": "2026-01-02T03:04:05Z"}
    source = {**current["source_selections"][0], "record_revision": row["updated_at"]}
    current = {**current, "source_selections": [source]}
    payload = base64.b64encode(json.dumps(row).encode()).decode()
    assert pipeline_identities(current, "repository", {"payload": payload}, 100, None) == [(source, [])]
