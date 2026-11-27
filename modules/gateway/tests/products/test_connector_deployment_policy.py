"""Deployment policy uses both broker snapshots, preserving bytes and restrictions."""

import base64
import hashlib
import json

import httpx
import pytest
from sqlalchemy import select

from src.internal.connector_deployment_policy import compact_native_json, deployment_observation_identity
from src.products.connector_policy import descriptor_digest
from src.products.models import ConnectorCollectionGrant, ConnectorEvidenceDependency
from tests.products.test_collection_broker import native_page_context
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401


@pytest.fixture
def source():
    return dict(
        tenant_id="tenant", project_id="project", source_connection_id="gitlab", record_type="repository", record_id="5", record_revision="selected"
    )


def test_exact_deployment_observation_uses_distinct_listing_and_detail(source):
    listing = b'{ "id":901, "status":"running", "ratio":1.00, "name":"<build>&" }'
    detail = b'{"id":901,"status":"failed","message":"line\\ntext"}'
    expected = (
        b'{"provider":"gitlab","source_native_id":"5","source_repository_url":null,'
        b'"deployment":{"id":901,"status":"running","ratio":1.00,"name":"\\u003cbuild\\u003e\\u0026"},'
        b'"status":{"id":901,"status":"failed","message":"line\\ntext"}}'
    )
    revision = hashlib.sha256(expected).hexdigest()
    assert deployment_observation_identity(source, listing, detail) == {
        **source,
        "record_type": "deployment_observation",
        "record_id": f"901:901:{revision[:16]}",
        "record_revision": revision,
    }
    assert deployment_observation_identity(source, detail, detail)["record_revision"] != revision


@pytest.mark.parametrize(
    "raw,expected",
    [
        (' { "a":"café\u2028\u2029", "b":1e+03 } ', b'{"a":"caf\xc3\xa9\\u2028\\u2029","b":1e+03}'),
        (r'{ "a":"\\\"&", "b":"\\u003c" }', rb'{"a":"\\\"\u0026","b":"\\u003c"}'),
    ],
)
def test_raw_json_compaction_preserves_number_and_escape_spelling(raw, expected):
    assert compact_native_json(raw.encode()) == expected


@pytest.mark.parametrize(
    "detail",
    [
        {"id": 902, "status": "failed"},
        {"id": True, "status": "failed"},
        {"id": 901, "project_id": 6, "status": "failed"},
        {"id": 901, "status": ""},
        {"id": 901, "status": False},
        [],
    ],
)
def test_foreign_or_malformed_deployment_detail_is_refused(source, detail):
    with pytest.raises(ValueError):
        deployment_observation_identity(source, b'{"id":901}', json.dumps(detail).encode())


@pytest.mark.asyncio
@pytest.mark.parametrize("revocation", ["observation", "source", "successor"])
async def test_broker_pairs_verified_pages_and_preserves_policy_revocation(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    monkeypatch,
    app,
    revocation,  # noqa: F811
):
    selected, path = await native_page_context(test_client, db_session, source_member, managed_gitlab_source, monkeypatch, app)
    listing = b'{"id":901,"status":"running","name":"<deploy>&"}'
    detail = b'{"id":901,"status":"failed","deployable":{"id":44}}'
    grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, selected["native_grant"]))
    source = grant.source_selections[0]
    root = deployment_observation_identity(source, listing, detail)
    current_listing = listing

    async def provider(request):
        if request.url.path.endswith("/deployments"):
            return httpx.Response(200, content=b"[" + current_listing + b"]", headers={"X-Page": "1", "X-Per-Page": "100", "X-Next-Page": ""})
        if request.url.path.endswith("/deployments/901"):
            return httpx.Response(200, content=detail)
        return httpx.Response(200, json=managed_gitlab_source["repository"])

    managed_gitlab_source["state"]["provider_request"] = provider
    list_path = path.replace("kind=pipeline", "kind=deployment")
    detail_path = path.replace("kind=pipeline", "kind=deployment_detail") + "&deployment_id=901"
    context = path.split("/page?")[0]
    # A detail alone gives no authority for a caller-invented listing/detail pair.
    assert (await test_client.get(detail_path)).status_code == 200
    assert (await test_client.post(context + "/derive", json={"root": root})).status_code == 409
    first = await test_client.get(list_path)
    assert first.status_code == 200, first.text
    assert base64.b64decode(first.json()["payload"]) == b"[" + listing + b"]"
    result = await test_client.get(detail_path)
    assert result.status_code == 200, result.text
    derived = await test_client.post(context + "/derive", json={"root": root})
    assert derived.status_code == 200, derived.text
    assert source in derived.json()["policy_envelope"]["dependency_identities"]
    assert derived.json()["policy_envelope"]["audience"] == "private"
    observation = await db_session.scalar(
        select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(root))
    )
    assert observation.depends_on == [source]
    unobserved = deployment_observation_identity(source, detail, detail)
    assert (await test_client.post(context + "/derive", json={"root": unobserved})).status_code == 409
    # A later page must not rewrite the first observation's immutable identity.
    if revocation == "successor":
        current_listing = b'{"id":901,"status":"pending"}'
        assert (await test_client.get(list_path)).status_code == 200
        assert (await test_client.get(detail_path)).status_code == 200
        successor = deployment_observation_identity(source, current_listing, detail)
        assert (await test_client.post(context + "/derive", json={"root": successor})).status_code == 200
        assert (await test_client.post(context + "/derive", json={"root": root})).status_code == 200
        return
    target = (
        observation
        if revocation == "observation"
        else await db_session.scalar(
            select(ConnectorEvidenceDependency).where(ConnectorEvidenceDependency.identity_hash == descriptor_digest(source))
        )
    )
    target.state = "revoked"
    await db_session.commit()
    denied = await test_client.get(detail_path)
    assert denied.status_code == 409, denied.text
    assert (await test_client.post(context + "/derive", json={"root": root})).status_code == 409
    await db_session.refresh(target)
    assert target.state == "revoked"
