"""Existing managed GitLab home -> native OAuth -> real Go -> saved Profile."""

import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from urllib.parse import parse_qs

import httpx
import jwt
import pytest
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa
from fastapi import HTTPException
from sqlalchemy import delete, func, select

from src.gitlab import homes, managed_source
from src.gitlab.home_models import ProductGitlabHome
from src.products.models import ConnectorModuleAdmission, Product, ProductProjectBinding, ProductSourceBinding
from src.shared.models.base import utcnow
from src.shared.models.organization import TeamMembership, User
from src.shared.models.vault import UserCredential
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation
from tests.products.test_jenkins_profile import discover, go_profile_process  # noqa: F401 - shared real-process fixture

URL = "https://gitlab.example.test/gitlab"


def test_shared_home_verification_keeps_per_user_operation_authority():
    from src.product_onboarding.discovery import connection_fence

    first = managed_source.ManagedGitlabConnection("product", "tenant", URL, 48, "tenant/product", "members", "alice", 11)
    second = replace(first, subject="bob", native_user_id=12)
    assert first.revision == second.revision
    assert connection_fence(first) != connection_fence(second)
    assert replace(second, membership_digest="revoked").revision != first.revision
    assert replace(second, id="other-product").revision != first.revision


@pytest.fixture
async def managed_source_setup(test_client, db_session, source_member, monkeypatch):
    monkeypatch.setenv("FEATURE_GITLAB_ENABLED", "true")
    monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true")
    monkeypatch.setattr("src.auth.gitlab_sso._discover_gitlab_url", lambda: URL)
    user = await db_session.get(User, source_member.user_id)
    user.cognito_sub = "managed-source-test-subject"
    db_session.add(ConnectorModuleAdmission(tenant_id=source_member.org_id, enabled=True))
    await db_session.commit()
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    root = f"/v1/products/{product_id}/projects/{project_id}"
    product = await db_session.get(Product, (source_member.org_id, product_id))
    members = await homes.desired_members(db_session, product)
    assert len(members) == 1
    subject = next(iter(members))
    home = ProductGitlabHome(
        tenant_id=source_member.org_id,
        product_id=product_id,
        instance_url=URL,
        group_id=48,
        full_path="tenant-example/product-example",
        status="ready",
        checked_at=utcnow(),
        membership_digest=homes.membership_digest(members),
        members={subject: 11},
    )
    db_session.add(home)
    await db_session.commit()
    key = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    pem = key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    monkeypatch.setattr("src.auth.gitlab_sso._load_signing_key", lambda: pem)
    state = {"reads": [], "exchanges": 0, "revocations": 0, "revoke": False, "failure": None}
    repository = {
        "id": 5,
        "name": "Example",
        "path_with_namespace": home.full_path + "/example",
        "default_branch": "main",
        "namespace": {"id": 48, "kind": "group", "full_path": home.full_path},
        "visibility": "private",
    }

    async def provider(request):
        assert request.url.host == "gitlab.example.test"
        if request.url.path == "/gitlab/-/adp/cli/token":
            assert request.method == "POST"
            claims = jwt.decode(json.loads(request.content)["assertion"], key.public_key(), algorithms=["RS256"], audience="adp-gitlab-cli-dev")
            assert claims["sub"] == subject and claims["tenant_id"] == source_member.org_id
            assert claims["purpose"] == "cli_oauth_bootstrap" and claims["exp"] - claims["iat"] == 60
            state["exchanges"] += 1
            return httpx.Response(
                200,
                json={
                    "access_token": "ephemeral-fixture-token",
                    "refresh_token": "fixture-refresh",
                    "client_id": "native-cli-app",
                    "user_id": 11,
                    "subject": subject,
                    "token_type": "Bearer",
                },
            )
        if request.url.path == "/gitlab/oauth/revoke":
            assert request.method == "POST"
            assert parse_qs(request.content.decode()) == {"token": ["ephemeral-fixture-token"], "client_id": ["native-cli-app"]}
            state["revocations"] += 1
            return httpx.Response(200, json={})
        assert request.headers["authorization"] == "Bearer ephemeral-fixture-token"
        assert "private-token" not in request.headers
        if state.get("provider_request"):
            return await state["provider_request"](request)
        assert request.method == "GET"
        state["reads"].append(request.url.path)
        if state.get("during_read"):
            await state["during_read"]()
        if state["failure"] == "provider":
            return httpx.Response(403, text="provider-private-error")
        row = {**repository, "namespace": {"id": 99, "kind": "group"}} if state["failure"] == "foreign" else repository
        if request.url.path == "/gitlab/api/v4/projects/5":
            return httpx.Response(200, json=row)
        if request.url.path == "/gitlab/api/v4/groups/48/subgroups":
            return httpx.Response(200, json=[], headers={"X-Next-Page": ""})
        assert request.url.path == "/gitlab/api/v4/groups/48/projects"
        assert request.url.params["with_shared"] == "false" and request.url.params["include_subgroups"] == "false"
        return httpx.Response(200, json=[row], headers={"X-Next-Page": ""})

    monkeypatch.setattr(
        managed_source,
        "httpx",
        SimpleNamespace(
            AsyncClient=lambda **kwargs: httpx.AsyncClient(transport=httpx.MockTransport(provider), **kwargs),
            HTTPError=httpx.HTTPError,
        ),
    )
    selection = {
        "provider": "gitlab",
        "kind": "repository",
        "namespace": "48",
        "native_id": "5",
        "connection_ref": {"kind": "managed_gitlab", "id": product_id},
    }
    return {"root": root, "product": product, "home": home, "selection": selection, "state": state, "repository": repository}


@pytest.fixture
async def managed_gitlab_source(managed_source_setup, test_client):
    """Supply the existing Go callback harness with a managed GitLab selection."""
    source = managed_source_setup
    created = await test_client.post(source["root"] + "/bindings", json=source["selection"], headers=mutation(1, "managed_gitlab_bind_1234"))
    assert created.status_code == 201, created.text
    source["binding_id"] = created.json()["id"]
    verified = await test_client.post(source["root"] + f"/bindings/{source['binding_id']}/verify", headers=mutation(2, "managed_gitlab_verify_1234"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    session = await test_client.post(source["root"] + "/onboarding-sessions", json={}, headers=mutation(2, "managed_gitlab_session_1234"))
    assert session.status_code == 201, session.text
    source["session_id"] = session.json()["id"]
    return source


@pytest.fixture
def go_profile_source(managed_gitlab_source):
    return managed_gitlab_source


async def test_managed_home_is_available_without_vault_setup(managed_source_setup, test_client, db_session):
    source = managed_source_setup
    result = await test_client.get(source["root"] + "/sources")
    assert result.status_code == 200, result.text
    assert result.json()["items"] == [
        {
            "connection_ref": source["selection"]["connection_ref"],
            "provider": "gitlab",
            "label": "Product GitLab home",
            "health": "healthy",
            "capabilities": ["repository"],
            "coverage": "unavailable",
        }
    ]
    listed = await test_client.get(source["root"] + "/sources", params={"connection_kind": "managed_gitlab", "connection_id": source["product"].id})
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["resources"][0]["native_id"] == "5"
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1
    assert await db_session.scalar(select(func.count()).select_from(UserCredential)) == 0
    assert "ephemeral-fixture-token" not in listed.text and "fixture-refresh" not in listed.text


async def test_fresh_native_binding_can_be_listed_and_verified(managed_source_setup, test_client, db_session, source_member):
    source = managed_source_setup
    created = await test_client.post(source["root"] + "/bindings", json=source["selection"], headers=mutation(1, "fresh_native_bind_1234"))
    assert created.status_code == 201, created.text
    binding_id = created.json()["id"]
    assert created.json()["status"] == "unverified"
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, binding_id))
    assert not (binding.observed or {}).get("managed_home_revision")

    listed = await test_client.get(source["root"] + "/bindings")
    assert listed.status_code == 200, listed.text
    assert len(listed.json()["items"]) == 1
    item = listed.json()["items"][0]
    assert item["id"] == binding_id
    assert item["status"] == "unverified"
    assert item["selection"] == source["selection"]
    assert source["state"]["exchanges"] == 0

    verified = await test_client.post(source["root"] + f"/bindings/{binding_id}/verify", headers=mutation(2, "fresh_native_verify_1234"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    listed = await test_client.get(source["root"] + "/bindings")
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["status"] == "healthy"
    assert listed.json()["items"][0]["selection"] == source["selection"]
    await db_session.refresh(binding)
    connection = await managed_source.binding_connection(db_session, source_member, binding)
    assert binding.observed["managed_home_revision"] == connection.revision
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1

    source["home"].checked_at = utcnow() - timedelta(minutes=4)
    await db_session.commit()
    restricted = await test_client.get(source["root"] + "/bindings")
    assert restricted.status_code == 200, restricted.text
    assert restricted.json()["items"][0]["status"] == "restricted"
    assert "selection" not in restricted.json()["items"][0]
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1


async def test_existing_repository_ci_settings_do_not_prevent_link_or_verification(managed_source_setup, test_client):
    source = managed_source_setup
    source["repository"].update(
        auto_devops_enabled=True,
        shared_runners_enabled=True,
        group_runners_enabled=False,
        builds_access_level="enabled",
        ci_config_path=".gitlab-ci.yml",
    )
    expected = dict(source["repository"])
    created = await test_client.post(source["root"] + "/bindings", json=source["selection"], headers=mutation(1, "existing_ci_bind_1234"))
    assert created.status_code == 201, created.text
    verified = await test_client.post(
        source["root"] + f"/bindings/{created.json()['id']}/verify", headers=mutation(2, "existing_ci_verify_1234")
    )
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    listed = await test_client.get(source["root"] + "/bindings")
    assert listed.status_code == 200 and listed.json()["items"][0]["status"] == "healthy"
    assert source["repository"] == expected
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1


@pytest.mark.parametrize("connector_mode", ["absent", "disabled", "tenant_disabled"])
async def test_native_profile_works_without_devlake_admission(
    managed_source_setup, test_client, db_session, source_member, monkeypatch, connector_mode
):
    source = managed_source_setup
    admission = await db_session.get(ConnectorModuleAdmission, source_member.org_id)
    if connector_mode == "absent":
        monkeypatch.delenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", raising=False)
        await db_session.delete(admission)
    else:
        monkeypatch.setenv("FEATURE_DEVLAKE_CONNECTORS_ENABLED", "true" if connector_mode == "tenant_disabled" else "false")
        admission.enabled = False
    await db_session.commit()

    listed = await test_client.get(source["root"] + "/sources", params={"connection_kind": "managed_gitlab", "connection_id": source["product"].id})
    assert listed.status_code == 200, listed.text
    assert listed.json()["items"][0]["resources"][0]["native_id"] == "5"
    created = await test_client.post(source["root"] + "/bindings", json=source["selection"], headers=mutation(1, "native_without_devlake_bind"))
    assert created.status_code == 201, created.text
    binding_id = created.json()["id"]
    verified = await test_client.post(source["root"] + f"/bindings/{binding_id}/verify", headers=mutation(2, "native_without_devlake_verify"))
    assert verified.status_code == 202 and verified.json()["status"] == "succeeded", verified.text
    bindings = (await test_client.get(source["root"] + "/bindings")).json()["items"]
    assert bindings[0]["status"] == "healthy"
    assert await db_session.scalar(select(func.count()).select_from(UserCredential)) == 0

    # The optional enrichment path must remain off, without an extra provider read.
    session = await test_client.post(source["root"] + "/onboarding-sessions", json={}, headers=mutation(2, "native_without_devlake_session"))
    assert session.status_code == 201, session.text
    before = (source["state"]["exchanges"], list(source["state"]["reads"]))
    discovery = await test_client.post(
        source["root"] + f"/onboarding-sessions/{session.json()['id']}/discoveries",
        json={"binding_ids": [binding_id], "adapter": "devlake"},
        headers=mutation(2, "disabled_devlake_discovery"),
    )
    assert discovery.status_code == 503 and discovery.json()["detail"]["code"] == "feature_disabled", discovery.text
    assert (source["state"]["exchanges"], source["state"]["reads"]) == before
    assert source["state"]["exchanges"] == source["state"]["revocations"]


async def test_managed_selection_verifies_and_retries_without_duplicate(managed_gitlab_source, test_client, db_session):
    source = managed_gitlab_source
    duplicate = await test_client.post(source["root"] + "/bindings", json=source["selection"], headers=mutation(2, "managed_gitlab_retry_1234"))
    assert duplicate.status_code == 200 and duplicate.json()["id"] == source["binding_id"], duplicate.text
    bindings = (await test_client.get(source["root"] + "/bindings")).json()["items"]
    assert bindings[0]["status"] == "healthy" and bindings[0]["selection"] == source["selection"]
    assert await db_session.scalar(select(func.count()).select_from(ProductSourceBinding)) == 1
    assert await db_session.scalar(select(func.count()).select_from(UserCredential)) == 0


@pytest.mark.parametrize("change", ["namespace", "home", "provider"])
async def test_managed_binding_rejects_substitution_before_oauth(managed_source_setup, test_client, change):
    source = managed_source_setup
    selection = dict(source["selection"])
    if change == "namespace":
        selection["namespace"] = "99"
    elif change == "home":
        selection["connection_ref"] = {"kind": "managed_gitlab", "id": "foreign-product"}
    else:
        selection["provider"] = "github"
    response = await test_client.post(source["root"] + "/bindings", json=selection, headers=mutation(1, "managed_invalid_bind_1234"))
    assert response.status_code in (404, 422), response.text
    assert source["state"]["exchanges"] == 0


@pytest.mark.parametrize("change", ["membership", "archive", "stale", "relation", "flag", "tenant"])
async def test_managed_home_revocation_denies_reads(managed_gitlab_source, test_client, db_session, source_member, monkeypatch, change):
    source = managed_gitlab_source
    if change == "membership":
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    elif change == "archive":
        source["product"].archived_at = utcnow()
    elif change == "stale":
        source["home"].checked_at = utcnow() - timedelta(minutes=4)
    elif change == "relation":
        relation = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.product_id == source["product"].id))
        relation.valid_to = utcnow()
    elif change == "flag":
        monkeypatch.setenv("FEATURE_GITLAB_ENABLED", "false")
    await db_session.commit()
    actor = source_member.model_copy(update={"org_id": "foreign-tenant"}) if change == "tenant" else source_member
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, source["binding_id"]))
    assert await managed_source.binding_connection(db_session, actor, binding) is None
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1


@pytest.mark.parametrize("failure", ["provider", "foreign"])
async def test_native_read_rejects_failure_and_wrong_group_and_revokes(managed_source_setup, db_session, source_member, failure):
    source = managed_source_setup
    connection = await managed_source.resolve(db_session, source_member, source["product"].id)
    source["state"]["failure"] = failure
    with pytest.raises(HTTPException):
        await managed_source.read(connection, "GET", "projects/5", {})
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 1


@pytest.mark.usefixtures("go_profile_process")
async def test_managed_gitlab_real_go_enrichment(managed_gitlab_source, test_client, db_session):
    source = managed_gitlab_source
    result = await discover(test_client, source, "managed_gitlab_go_1234")
    assert result["state"] == "succeeded" and result["coverage"] == "complete", result
    assert [(r["kind"], r["namespace"], r["native_id"], r["full_name"]) for r in result["resources"]] == [
        ("repository", "48", "5", "tenant-example/product-example/example")
    ]
    saved = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/source-enrichment",
        json={"operation_id": result["id"]},
        headers=mutation(2, "managed_gitlab_apply_1234"),
    )
    assert saved.status_code == 200, saved.text
    profile = await test_client.get(source["root"])
    assert profile.status_code == 200, profile.text
    references = profile.json()["configuration"]["basic"]["repositories"]
    assert len(references) == 1 and references[0]["record_id"] == "5"
    assert references[0]["source_connection_id"] == source["product"].id
    assert await db_session.scalar(select(func.count()).select_from(UserCredential)) == 0
    assert source["state"]["exchanges"] == source["state"]["revocations"]
    assert "/internal/v1/profile-discovery/provider-page" in source["state"]["callbacks"]
    assert "ephemeral-fixture-token" not in saved.text + profile.text


@pytest.mark.usefixtures("go_profile_process")
async def test_managed_gitlab_go_discards_read_after_membership_revocation(managed_gitlab_source, test_client, db_session, source_member):
    source = managed_gitlab_source

    async def revoke():
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
        await db_session.commit()

    source["state"]["during_read"] = revoke
    response = await test_client.post(
        source["root"] + f"/onboarding-sessions/{source['session_id']}/discoveries",
        json={"binding_ids": [source["binding_id"]], "adapter": "devlake"},
        headers=mutation(2, "managed_gitlab_revoke_inflight"),
    )
    assert response.status_code == 404, response.text
    assert "resources" not in response.json()
    assert source["state"]["exchanges"] == source["state"]["revocations"] == 2
    assert source["state"]["reads"][-1] == "/gitlab/api/v4/groups/48/subgroups"
