"""Collection grants require an owned, current source and an admitted cell."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import select

from src.auth.dependencies import get_current_user
from src.products.models import ConnectorCell, ConnectorCollectionGrant, ConnectorPolicyRealm, ProductOperation, ProductSourceBinding
from src.products.source_routes import binding_view
from src.shared.models.vault import UserCredential
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_managed_gitlab_source import managed_gitlab_source, managed_source_setup  # noqa: F401


async def make_registered_selection(test_client, db_session, source_member, *, suffix="", workload_id="registered-worker"):
    headers = HEADERS if not suffix else {"Idempotency-Key": f"run_owned_key_123456{suffix}"}
    created = await test_client.post("/v1/products", json={**REQUEST, "name": f"Example Planner{suffix}"}, headers=headers)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    clock = datetime.now(UTC)
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        service="document",
        credential_type="api_key",
        label=f"synthetic-scope-source{suffix}",
        secret_arn="synthetic-test-ref",
    )
    db_session.add(credential)
    await db_session.flush()
    binding = ProductSourceBinding(
        tenant_id=source_member.org_id,
        project_id=project_id,
        credential_id=credential.id,
        kind="document",
        provider="document",
        namespace="private",
        native_id="document-one",
        desired={},
        observed={"observed_at": clock.isoformat(), "stale_after": (clock + timedelta(minutes=20)).isoformat(), "source_revision": "revision-one"},
        status="healthy",
    )
    db_session.add(binding)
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
    digest = hashlib.sha256(json.dumps(descriptor, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    db_session.add(
        ConnectorPolicyRealm(
            tenant_id=source_member.org_id,
            project_id=project_id,
            id=f"realm-one{suffix}",
            revision=1,
            descriptor_digest=digest,
            descriptor=descriptor,
            source_policy_ref="source-private",
            evidence_policy_ref="evidence-private",
        )
    )
    await db_session.flush()
    db_session.add(
        ConnectorCell(
            tenant_id=source_member.org_id,
            project_id=project_id,
            id=f"cell-one{suffix}",
            realm_id=f"realm-one{suffix}",
            realm_revision=1,
            database_ref=f"controlled-db-ref{suffix}",
            role_ref=f"controlled-role-ref{suffix}",
            object_prefix=f"restricted{suffix}/",
            workload_id=workload_id,
            audience="private",
        )
    )
    await db_session.commit()
    return {
        "path": f"/v1/products/{product_id}/projects/{project_id}/collection-grants",
        "headers": {"Idempotency-Key": f"example_collection_key_123456{suffix}", "If-Profile-Revision": "1"},
        "body": {
            "binding_id": binding.id,
            "binding_generation": 1,
            "binding_revision": 1,
            "cell_id": f"cell-one{suffix}",
            "consumer": workload_id,
            "purpose": "collection",
        },
        "project_id": project_id,
        "tenant_id": source_member.org_id,
    }


@pytest.fixture
async def registered_selection(test_client, db_session, source_member):
    return await make_registered_selection(test_client, db_session, source_member)


@pytest.mark.asyncio
async def test_collection_grant_uses_current_authority_and_server_source(test_client, db_session, registered_selection):
    selection = registered_selection
    created = await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])
    assert created.status_code == 201, created.text
    grant = await db_session.scalar(select(ConnectorCollectionGrant))
    assert grant.id == created.json()["id"]
    assert grant.source_selections == [
        {
            "tenant_id": selection["tenant_id"],
            "project_id": selection["project_id"],
            "source_connection_id": (await db_session.get(ProductSourceBinding, (selection["tenant_id"], grant.binding_id))).credential_id,
            "record_type": "document",
            "record_id": "document-one",
            "record_revision": "revision-one",
        }
    ]
    assert grant.consumer == "registered-worker" and grant.policy_revision == 1
    replay = await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])
    assert replay.status_code == 200 and replay.json() == created.json()
    assert len((await db_session.scalars(select(ConnectorCollectionGrant))).all()) == 1
    assert len((await db_session.scalars(select(ProductOperation).where(ProductOperation.operation == "createCollectionGrant"))).all()) == 1


@pytest.mark.asyncio
async def test_export_grant_requires_distinct_explicit_consent(test_client, db_session, registered_selection):
    selection = registered_selection
    collected = await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])
    assert collected.status_code == 201, collected.text
    export = await test_client.post(
        selection["path"],
        json={**selection["body"], "purpose": "export"},
        headers={**selection["headers"], "Idempotency-Key": "explicit_export_grant_123456"},
    )
    assert export.status_code == 201, export.text
    assert export.json()["id"] != collected.json()["id"]
    grant = await db_session.get(ConnectorCollectionGrant, (selection["tenant_id"], export.json()["id"]))
    assert grant.purpose == "export"
    assert (
        grant.source_selections
        == (await db_session.get(ConnectorCollectionGrant, (selection["tenant_id"], collected.json()["id"]))).source_selections
    )
    forged = await test_client.post(
        selection["path"],
        json={**selection["body"], "purpose": "publish"},
        headers={**selection["headers"], "Idempotency-Key": "forged_export_grant_123456"},
    )
    assert forged.status_code == 422


@pytest.mark.asyncio
async def test_collection_grant_denies_unregistered_selection_and_stale_authority(test_client, db_session, app, source_member, registered_selection):
    selection = registered_selection
    for changed in ({"cell_id": "foreign-cell"}, {"consumer": "unregistered-worker"}, {"database_ref": "injected"}):
        response = await test_client.post(selection["path"], json={**selection["body"], **changed}, headers=selection["headers"])
        assert response.status_code in (404, 422)
    assert (await db_session.scalars(select(ConnectorCollectionGrant))).all() == []

    service = source_member.model_copy(update={"account_type": "service", "auth_source": "iam", "agent_registry_id": "registered-worker"})
    app.dependency_overrides[get_current_user] = lambda: service
    assert (await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])).status_code == 404
    app.dependency_overrides[get_current_user] = lambda: source_member

    second = await test_client.post(
        "/v1/products",
        json={**REQUEST, "name": "Second Project"},
        headers={"Idempotency-Key": "second_product_scope_123456"},
    )
    assert second.status_code == 201
    other_project_path = selection["path"].replace(selection["project_id"], second.json()["project_id"])
    assert (await test_client.post(other_project_path, json=selection["body"], headers=selection["headers"])).status_code == 404

    binding = await db_session.get(ProductSourceBinding, (selection["tenant_id"], selection["body"]["binding_id"]))
    credential = await db_session.get(UserCredential, binding.credential_id)
    credential.expires_at = datetime.now(UTC) - timedelta(minutes=1)
    await db_session.commit()
    assert (await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])).status_code == 404
    credential.expires_at = None
    binding = await db_session.get(ProductSourceBinding, (selection["tenant_id"], selection["body"]["binding_id"]))
    binding.status = "revoked"
    await db_session.commit()
    assert (await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])).status_code == 409
    assert (await db_session.scalars(select(ConnectorCollectionGrant))).all() == []


async def make_native_collection_selection(db_session, source_member, source):
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, source["binding_id"]))
    product = source["product"]
    await db_session.refresh(binding)
    await db_session.refresh(product)
    realm = ConnectorPolicyRealm(
        tenant_id=source_member.org_id,
        project_id=binding.project_id,
        id="native-collection-realm",
        revision=1,
        descriptor_digest="native-test-realm-digest",
        descriptor={},
        source_policy_ref="source-private",
        evidence_policy_ref="evidence-private",
    )
    db_session.add(realm)
    await db_session.flush()
    db_session.add(
        ConnectorCell(
            tenant_id=source_member.org_id,
            project_id=binding.project_id,
            id="native-collection-cell",
            realm_id=realm.id,
            realm_revision=1,
            database_ref="synthetic-native-db",
            role_ref="synthetic-native-role",
            object_prefix="synthetic-native/",
            workload_id="native-collector",
            audience="private",
        )
    )
    await db_session.commit()
    path = source["root"] + "/collection-grants"
    selection = {
        "binding_id": binding.id,
        "binding_generation": binding.generation,
        "binding_revision": binding.revision,
        "cell_id": "native-collection-cell",
        "consumer": "native-collector",
        "purpose": "collection",
    }
    headers = {"Idempotency-Key": "native_collection_grant_123456", "If-Profile-Revision": str(product.revision)}
    assert binding_view(binding, True)["status"] == "healthy"
    return binding, product, path, selection, headers


async def test_managed_native_collection_grant_uses_current_home_and_source(test_client, db_session, source_member, managed_gitlab_source):  # noqa: F811
    source = managed_gitlab_source
    binding, product, path, selection, headers = await make_native_collection_selection(db_session, source_member, source)
    result = await test_client.post(path, json=selection, headers=headers)
    assert result.status_code == 201, result.text
    grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, result.json()["id"]))
    assert grant.binding_generation == binding.generation
    assert grant.source_selections == [
        {
            "tenant_id": source_member.org_id,
            "project_id": binding.project_id,
            "source_connection_id": product.id,
            "record_type": "repository",
            "record_id": "5",
            "record_revision": binding.observed["source_revision"],
        }
    ]
    assert await db_session.scalar(select(UserCredential)) is None
    assert (await test_client.post(path, json=selection, headers=headers)).json() == result.json()
    source["home"].members = {}
    await db_session.commit()
    denied = await test_client.post(path, json=selection, headers={**headers, "Idempotency-Key": "native_collection_grant_123457"})
    assert denied.status_code == 404


@pytest.mark.asyncio
@pytest.mark.parametrize("revision", [None, "retired-home-revision"])
async def test_native_collection_grant_requires_verified_home_revision(
    test_client,
    db_session,
    source_member,
    managed_gitlab_source,  # noqa: F811
    revision,
):
    binding, _, path, selection, headers = await make_native_collection_selection(db_session, source_member, managed_gitlab_source)
    binding.observed = {**binding.observed, "managed_home_revision": revision}
    await db_session.commit()
    denied = await test_client.post(path, json=selection, headers=headers)
    assert denied.status_code == 404, denied.text
    assert (await db_session.scalars(select(ConnectorCollectionGrant))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize("native_id", ["", "0", "05", "-5", "５", "5 ", "9" * 21, "9" * 200])
async def test_malformed_native_collection_ids_deny_before_grant(test_client, db_session, source_member, managed_gitlab_source, native_id):  # noqa: F811
    binding, _, path, selection, headers = await make_native_collection_selection(db_session, source_member, managed_gitlab_source)
    binding.native_id = native_id
    await db_session.commit()
    denied = await test_client.post(path, json=selection, headers=headers)
    assert denied.status_code == 422 and denied.json()["detail"]["code"] == "unsupported_collection_source"
    assert (await db_session.scalars(select(ConnectorCollectionGrant))).all() == []
    assert (await db_session.scalars(select(UserCredential))).all() == []


@pytest.mark.asyncio
async def test_native_replay_and_legacy_compatibility(test_client, db_session, source_member, managed_gitlab_source):  # noqa: F811
    binding, product, path, selection, headers = await make_native_collection_selection(db_session, source_member, managed_gitlab_source)
    without_consent = await test_client.post(path, json={key: value for key, value in selection.items() if key != "purpose"}, headers=headers)
    assert without_consent.status_code == 422
    assert (await db_session.scalars(select(ConnectorCollectionGrant))).all() == []
    first = await test_client.post(path, json=selection, headers=headers)
    replay = await test_client.post(path, json=selection, headers=headers)
    assert first.status_code == 201 and replay.status_code == 200 and first.json()["id"] == replay.json()["id"]
    credential = UserCredential(
        org_id=source_member.org_id,
        user_id=source_member.user_id,
        provider="jenkins",
        service="jenkins",
        credential_type="basic_auth",
        label="synthetic-legacy-consent",
        secret_arn="synthetic-test-ref",
    )
    db_session.add(credential)
    await db_session.flush()
    legacy = ProductSourceBinding(
        tenant_id=source_member.org_id,
        project_id=binding.project_id,
        credential_id=credential.id,
        provider="jenkins",
        kind="ci_job",
        namespace="folder",
        native_id="folder/job",
        desired={},
        observed=binding.observed.copy(),
        status="healthy",
    )
    db_session.add(legacy)
    await db_session.commit()
    legacy_response = await test_client.post(
        path,
        json={**selection, "binding_id": legacy.id, "binding_revision": legacy.revision},
        headers={**headers, "Idempotency-Key": "native_legacy_compatibility_123456"},
    )
    assert legacy_response.status_code == 201, legacy_response.text
    native_grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, first.json()["id"]))
    legacy_grant = await db_session.get(ConnectorCollectionGrant, (source_member.org_id, legacy_response.json()["id"]))
    assert native_grant.source_selections[0]["source_connection_id"] == product.id
    assert legacy_grant.source_selections[0]["source_connection_id"] == credential.id
    assert len((await db_session.scalars(select(UserCredential))).all()) == 1


async def test_managed_profile_source_does_not_issue_background_collection_grant(test_client, db_session, registered_selection):
    from src.gitlab.home_models import ProductGitlabHome

    selection = registered_selection
    product_id = selection["path"].split("/")[3]
    db_session.add(
        ProductGitlabHome(
            tenant_id=selection["tenant_id"],
            product_id=product_id,
            instance_url="https://gitlab.example.test",
            group_id=48,
            full_path="tenant/product",
            status="ready",
            members={},
        )
    )
    await db_session.flush()
    binding = await db_session.get(ProductSourceBinding, (selection["tenant_id"], selection["body"]["binding_id"]))
    binding.credential_id = None
    binding.managed_gitlab_product_id = product_id
    binding.provider, binding.kind, binding.namespace, binding.native_id = "gitlab", "repository", "48", "5"
    await db_session.commit()
    response = await test_client.post(selection["path"], json=selection["body"], headers=selection["headers"])
    assert response.status_code == 404 and response.json()["detail"]["code"] == "not_found"
    assert await db_session.scalar(select(ConnectorCollectionGrant)) is None
