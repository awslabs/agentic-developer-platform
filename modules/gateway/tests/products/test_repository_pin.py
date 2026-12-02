"""Repository repins preserve identity and require fresh provider and owner authority."""

from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import func, select

from src.auth.dependencies import get_current_user
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, ProductSourceBinding, Project
from src.products.repository_pin import OPERATION, repin, router
from src.products.source_routes import connection_access
from src.products.verification_operations import run_verification
from src.shared.models.base import utcnow
from src.shared.models.vault import ChannelTenantMap, CredentialServiceDelegation
from tests.products.test_i01 import HEADERS, REQUEST
from tests.products.test_i08_api import mutation

OLD, NEW, LATER = "a" * 40, "b" * 40, "c" * 40
KEY = "repin_repository_123456"


def observation(binding, revision=None):
    now = utcnow()
    return {
        "coverage": "complete",
        "status": "healthy",
        "observed": {
            "observed_at": now.isoformat(),
            "stale_after": (now + timedelta(minutes=15)).isoformat(),
            "source_revision": revision or binding.desired["source_revision"],
            "namespace": binding.namespace,
            "native_id": binding.native_id,
        },
    }


@pytest.fixture
async def repository(test_client, db_session, source_member, monkeypatch, app):
    app.include_router(router)
    monkeypatch.setattr("src.products.source_routes.assert_installation_owned_by", AsyncMock())
    created = await test_client.post("/v1/products", json=REQUEST, headers=HEADERS)
    assert created.status_code == 201, created.text
    product_id, project_id = created.json()["product_id"], created.json()["project_id"]
    connection = ChannelTenantMap(
        id="repository-pin-installation",
        org_id=source_member.org_id,
        provider="github",
        provider_scope_id="27",
        installation_id="17",
        ownership_disputed=False,
    )
    db_session.add(connection)
    await db_session.commit()
    collection = f"/v1/products/{product_id}/projects/{project_id}/bindings"
    selection = {
        "kind": "repository",
        "provider": "github",
        "namespace": "27",
        "native_id": "35",
        "connection_ref": {"kind": "github_installation", "id": connection.id},
        "source_revision": OLD,
    }
    bound = await test_client.post(collection, json=selection, headers=mutation(1, "create_repository_123456"))
    assert bound.status_code == 201, bound.text
    binding_id = bound.json()["id"]
    binding = await db_session.get(ProductSourceBinding, (source_member.org_id, binding_id))
    binding.status, binding.observed = "healthy", observation(binding)["observed"]
    await db_session.commit()
    calls = []

    async def verify(candidate, installation):
        calls.append((deepcopy(candidate.desired), installation.installation_id))
        current = await db_session.get(ProductSourceBinding, (source_member.org_id, binding_id), populate_existing=True)
        # Provider reads must precede the proposed pin's durable write.
        assert current.desired["source_revision"] != candidate.desired["source_revision"]
        return observation(candidate)

    monkeypatch.setattr("src.products.repository_pin.observe_binding", verify)
    return SimpleNamespace(
        actor=source_member,
        product_id=product_id,
        project_id=project_id,
        binding_id=binding_id,
        connection_id=connection.id,
        selection=selection,
        path=f"{collection}/{binding_id}/revision",
        calls=calls,
    )


async def pin(client, repository, *, revision=2, source=NEW, key=KEY):
    return await client.patch(repository.path, json={"source_revision": source}, headers=mutation(revision, key))


async def persisted(db, repository):
    db.expire_all()
    return await db.get(ProductSourceBinding, (repository.actor.org_id, repository.binding_id))


async def assert_not_applied(db, repository):
    assert (await persisted(db, repository)).desired["source_revision"] == OLD
    assert await db.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == OPERATION)) == 0


async def grant(db, repository, *, source_id="35", source_type="repository_commit", parent=None, expired=False, revoked=False):
    row = CredentialServiceDelegation(
        tenant_id=repository.actor.org_id,
        installation_id=repository.connection_id,
        service_id="selected-worker",
        product_id=repository.product_id,
        project_id=repository.project_id,
        created_by=repository.actor.user_id,
        operations=["source:read"],
        capabilities=["repository:read"],
        sources=[
            {
                "tenant_id": repository.actor.org_id,
                "project_id": repository.project_id,
                "source_connection_id": repository.connection_id,
                "record_type": source_type,
                "record_id": source_id,
                "record_revision": OLD,
            }
        ],
        visibility="product",
        parent_delegation_id=parent,
        expires_at=utcnow() + timedelta(hours=-1 if expired else 1),
        revoked_at=utcnow() if revoked else None,
    )
    db.add(row)
    await db.commit()
    return row.id


async def test_repin_verifies_exact_sha_then_preserves_identity_configuration_and_history(test_client, db_session, repository):
    history = {row.id: deepcopy(row.snapshot) for row in (await db_session.scalars(select(ProductChange))).all()}
    project = await db_session.get(Project, (repository.actor.org_id, repository.project_id))
    configuration = deepcopy(project.configuration)
    original = await persisted(db_session, repository)
    identity = (original.id, original.installation_id, original.namespace, original.native_id)
    generation, revision = original.generation, original.revision
    result = await pin(test_client, repository)
    assert result.status_code == 200, result.text
    receipt = result.json()
    binding = await persisted(db_session, repository)
    assert (binding.id, binding.installation_id, binding.namespace, binding.native_id) == identity
    assert binding.generation == generation + 1 and binding.revision == revision + 1
    assert binding.desired == {**repository.selection, "source_revision": NEW}
    assert binding.observed["source_revision"] == NEW and binding.status == "healthy" and binding.unlinked_at is None
    assert receipt["profile_revision"] == 3 and result.headers["Profile-Revision"] == "3"
    assert receipt["binding"]["id"] == repository.binding_id
    assert result.headers["Cache-Control"] == "no-store"
    assert repository.calls == [({**repository.selection, "source_revision": NEW}, "17")]
    project = await db_session.get(Project, (repository.actor.org_id, repository.project_id))
    assert project.configuration == configuration
    for change in (await db_session.scalars(select(ProductChange))).all():
        if change.id in history:
            assert change.snapshot == history[change.id]
        else:
            assert change.revision == 3 and change.operation_id == receipt["operation_id"]
            assert change.source_revisions[0]["record_revision"] == NEW
            assert change.snapshot["source_binding"] == receipt["binding"]


async def test_replay_returns_original_receipt_after_later_repin(test_client, db_session, repository):
    first = await pin(test_client, repository)
    second = await pin(test_client, repository, revision=3, source=LATER, key="repin_repository_later")
    assert first.status_code == second.status_code == 200
    replay = await pin(test_client, repository)
    assert replay.status_code == 200 and replay.json() == first.json()
    assert replay.headers["Profile-Revision"] == "3"
    assert second.json()["profile_revision"] == 4
    assert (await persisted(db_session, repository)).desired["source_revision"] == LATER
    assert len(repository.calls) == 2
    conflict = await pin(test_client, repository, source=LATER)
    assert conflict.status_code == 409 and conflict.json()["detail"]["code"] == "idempotency_conflict"


@pytest.mark.parametrize("source", ["main", "a" * 39, "A" * 40, " " + NEW, NEW + "\n", "c" * 64])
async def test_rejects_non_exact_sha(test_client, db_session, repository, source):
    result = await pin(test_client, repository, source=source)
    assert result.status_code == 422
    await assert_not_applied(db_session, repository)
    assert repository.calls == []


async def test_preconditions_require_fresh_profile(test_client, db_session, repository):
    missing = await test_client.patch(repository.path, json={"source_revision": NEW})
    assert missing.status_code == 428
    stale = await pin(test_client, repository, revision=1)
    assert stale.status_code == 412 and stale.json()["detail"]["code"] == "stale_revision"
    await assert_not_applied(db_session, repository)
    assert not repository.calls


@pytest.mark.parametrize("failure", ["denied", "unavailable", "revision", "namespace", "native_id", "stale"])
async def test_provider_failure_never_commits_an_unverified_pin(test_client, db_session, repository, monkeypatch, failure):
    async def verify(candidate, installation):
        result = observation(candidate)
        if failure in {"denied", "unavailable"}:
            result["coverage"] = failure
        elif failure == "revision":
            result["observed"]["source_revision"] = OLD
        elif failure == "stale":
            result["observed"]["stale_after"] = (utcnow() - timedelta(minutes=1)).isoformat()
        else:
            result["observed"][failure] = "foreign"
        return result

    monkeypatch.setattr("src.products.repository_pin.observe_binding", verify)
    result = await pin(test_client, repository)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "repository_revision_unverified"
    await assert_not_applied(db_session, repository)
    product = await db_session.get(Product, (repository.actor.org_id, repository.product_id))
    assert product.revision == 2


@pytest.mark.parametrize(
    "change",
    [
        "product_revision",
        "binding_generation",
        "binding_pin",
        "connection_scope",
        "connection_installation",
        "connection_revoked",
        "relationship",
        "owner",
    ],
)
async def test_rechecks_authority_after_provider_read(test_client, db_session, repository, monkeypatch, change):
    async def verify(candidate, installation):
        if change.startswith("product") or change == "owner":
            row = await db_session.get(Product, (repository.actor.org_id, repository.product_id), populate_existing=True)
            if change == "owner":
                row.owner_user_id = "another-owner"
            else:
                row.revision += 1
        elif change.startswith("binding"):
            row = await persisted(db_session, repository)
            if change == "binding_pin":
                row.desired = {**row.desired, "source_revision": LATER}
            else:
                row.generation += 1
        elif change == "relationship":
            row = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.project_id == repository.project_id))
            row.relationship_revision += 1
        else:
            row = await db_session.get(ChannelTenantMap, repository.connection_id, populate_existing=True)
            if change == "connection_revoked":
                row.ownership_disputed = True
            elif change == "connection_scope":
                row.provider_scope_id = "different-scope"
            else:
                row.installation_id = "100"
        await db_session.commit()
        return observation(candidate)

    monkeypatch.setattr("src.products.repository_pin.observe_binding", verify)
    result = await pin(test_client, repository)
    assert result.status_code in (403, 404, 409, 412), result.text
    binding = await persisted(db_session, repository)
    assert binding.desired["source_revision"] == (LATER if change == "binding_pin" else OLD)
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == OPERATION)) == 0


@pytest.mark.parametrize(
    "scope", ["non_owner", "service", "foreign_tenant", "foreign_product", "foreign_project", "unlinked", "archived", "unsupported"]
)
async def test_only_current_human_owner_can_repin(test_client, db_session, repository, app, scope):
    if scope in {"service", "foreign_tenant"}:
        changes = {"account_type": "service"} if scope == "service" else {"org_id": "foreign-tenant"}
        app.dependency_overrides[get_current_user] = lambda: repository.actor.model_copy(update=changes)
    elif scope in {"foreign_product", "foreign_project"}:
        repository.path = repository.path.replace(repository.product_id if scope == "foreign_product" else repository.project_id, "foreign")
    elif scope in {"non_owner", "archived"}:
        product = await db_session.get(Product, (repository.actor.org_id, repository.product_id))
        if scope == "non_owner":
            product.owner_user_id = "another-owner"
        else:
            product.archived_at = utcnow()
        await db_session.commit()
    else:
        binding = await persisted(db_session, repository)
        if scope == "unlinked":
            binding.status, binding.unlinked_at = "unlinked", utcnow()
        else:
            binding.kind = "tracker"
        await db_session.commit()
    result = await pin(test_client, repository)
    assert result.status_code in (403, 404, 409, 422), result.text
    await assert_not_applied(db_session, repository)
    assert not repository.calls


@pytest.mark.parametrize("during_read", [False, True])
@pytest.mark.parametrize("source_type", ["repository", "repository_commit"])
async def test_active_source_grant_blocks_without_revocation(test_client, db_session, repository, monkeypatch, during_read, source_type):
    ids = []
    if during_read:

        async def verify(candidate, installation):
            ids.append(await grant(db_session, repository, source_type=source_type))
            return observation(candidate)

        monkeypatch.setattr("src.products.repository_pin.observe_binding", verify)
    else:
        ids.append(await grant(db_session, repository, source_type=source_type))
    result = await pin(test_client, repository)
    assert result.status_code == 409 and result.json()["detail"]["code"] == "source_grant_active"
    await assert_not_applied(db_session, repository)
    assert (await db_session.get(CredentialServiceDelegation, ids[0])).revoked_at is None


@pytest.mark.parametrize("parent_state", ["revoked", "expired"])
async def test_dead_parent_child_does_not_block_or_get_mutated(test_client, db_session, repository, parent_state):
    parent_id = await grant(db_session, repository, revoked=parent_state == "revoked", expired=parent_state == "expired")
    child_id = await grant(db_session, repository, parent=parent_id)
    unrelated_id = await grant(db_session, repository, source_id="other-repository")
    result = await pin(test_client, repository)
    assert result.status_code == 200, result.text
    db_session.expire_all()
    for row_id in (child_id, unrelated_id):
        row = await db_session.get(CredentialServiceDelegation, row_id)
        assert row.revoked_at is None and row.revision == 1
    child = await db_session.get(CredentialServiceDelegation, child_id)
    assert child.sources[0]["record_revision"] == OLD and child.parent_delegation_id == parent_id


async def test_old_inflight_verifier_cannot_overwrite_new_revision(test_client, db_session, repository):
    binding = await persisted(db_session, repository)
    operation = ProductOperation(
        tenant_id=repository.actor.org_id,
        actor_id=repository.actor.user_id,
        operation="verifyBinding",
        product_id=repository.product_id,
        project_id=repository.project_id,
        binding_id=repository.binding_id,
        binding_generation=binding.generation,
        expected_revision=2,
        state="pending",
        request={},
        key_hash="1" * 64,
        request_hash="2" * 64,
        expires_at=utcnow() + timedelta(hours=1),
    )
    db_session.add(operation)
    await db_session.commit()

    async def old_observation(candidate, installation):
        result = await pin(test_client, repository)
        assert result.status_code == 200, result.text
        return observation(candidate, OLD)

    result = await run_verification(db_session, repository.actor, operation, binding, old_observation, connection_access)
    assert result["status"] == "cancelled"
    current = await persisted(db_session, repository)
    assert current.desired["source_revision"] == current.observed["source_revision"] == NEW


async def test_receipt_replay_rechecks_connection_access(test_client, db_session, repository):
    assert (await pin(test_client, repository)).status_code == 200
    connection = await db_session.get(ChannelTenantMap, repository.connection_id, populate_existing=True)
    connection.ownership_disputed = True
    await db_session.commit()
    replay = await pin(test_client, repository)
    assert replay.status_code == 404


async def test_internal_callable_rejects_bool_revision(db_session, repository):
    from fastapi import HTTPException

    with pytest.raises(HTTPException) as error:
        await repin(
            db_session,
            repository.actor,
            product_id=repository.product_id,
            project_id=repository.project_id,
            binding_id=repository.binding_id,
            source_revision=NEW,
            expected_revision=True,
            idempotency_key=KEY,
        )
    assert error.value.status_code == 422
