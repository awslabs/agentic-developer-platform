"""Evaluation-only Product retirement retains history and refuses other assets."""

import hashlib
import json
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import func, select

from src.products.evaluation_cleanup import FixtureOwnershipError, retire_run_product
from src.products.models import Product, ProductChange, ProductOperation, ProductProjectBinding, Project
from src.shared.models.organization import Organization, User

RUN = "test-run-0001"
TENANT = "evaluation-tenant"
ACTOR = "fixture-owner"
KEY = "product_eval_create_001"
SOURCE = "a" * 40
PRODUCT = "owned-product-id"
PROJECT = "owned-project-id"


async def fixture(db, *, name=None):
    body = {
        "name": name or f"eval-product-{RUN}",
        "purpose": "Verify Product",
        "intended_users": ["Maintainers"],
        "starting_point": "idea",
        "project": {"mode": "create"},
    }
    now = datetime.now(UTC)
    db.add_all(
        [
            Organization(id=TENANT, name="eval-regression-owned-tenant"),
            Product(
                tenant_id=TENANT,
                id=PRODUCT,
                name=body["name"],
                purpose=body["purpose"],
                intended_users=body["intended_users"],
                owner_user_id=ACTOR,
                starting_point="idea",
                created_by=ACTOR,
            ),
            Project(tenant_id=TENANT, id=PROJECT, name=body["name"], owner_user_id=ACTOR, configuration={}, provenance=[]),
            ProductProjectBinding(
                tenant_id=TENANT, id="owned-binding", product_id=PRODUCT, project_id=PROJECT, provenance={"actor_id": ACTOR, "source": "direct_input"}
            ),
            ProductOperation(
                tenant_id=TENANT,
                id="create-operation",
                product_id=PRODUCT,
                project_id=PROJECT,
                actor_id=ACTOR,
                operation="createProduct",
                key_hash=hashlib.sha256(KEY.encode()).hexdigest(),
                request_hash=hashlib.sha256(json.dumps(body, sort_keys=True, separators=(",", ":")).encode()).hexdigest(),
                request=body,
                expires_at=now + timedelta(days=1),
                receipt={"product_id": PRODUCT, "project_id": PROJECT, "revision": 1},
            ),
            ProductChange(
                tenant_id=TENANT,
                id="first-change",
                product_id=PRODUCT,
                project_id=PROJECT,
                revision=1,
                actor_id=ACTOR,
                operation_id="create-operation",
                changed_paths=["/product", "/project"],
                snapshot={"product": {"name": body["name"]}},
                relationship_versions=[],
            ),
        ]
    )
    await db.commit()
    return {
        "tenant_id": TENANT,
        "actor_id": ACTOR,
        "run_id": RUN,
        "source_revision": SOURCE,
        "idempotency_key": KEY,
        "product_id": PRODUCT,
        "project_id": PROJECT,
    }


@pytest.mark.asyncio
async def test_only_owned_fixture_becomes_invisible_with_immutable_audit(db_session):
    manifest = await fixture(db_session)
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt == {"product_id": PRODUCT, "project_id": PROJECT, "revision": 1, "fixture_removed": True, "run_id": RUN, "cleanup_revision": 2}
    assert await db_session.scalar(select(func.count()).select_from(Product)) == 1
    assert await db_session.scalar(select(func.count()).select_from(ProductChange)) == 2
    original = await db_session.scalar(select(ProductChange).where(ProductChange.id == "first-change"))
    assert original.snapshot == {"product": {"name": f"eval-product-{RUN}"}}
    active = await db_session.scalar(
        select(ProductProjectBinding).where(
            ProductProjectBinding.tenant_id == TENANT,
            ProductProjectBinding.product_id == PRODUCT,
            ProductProjectBinding.valid_to.is_(None),
        )
    )
    assert active is None
    change = await db_session.scalar(select(ProductChange).where(ProductChange.revision == 2))
    assert change.changed_paths == ["/fixture_cleanup"] and change.source_revisions == [SOURCE]
    assert (await retire_run_product(db_session, manifest)) == receipt
    await db_session.commit()
    assert await db_session.scalar(select(func.count()).select_from(ProductChange)) == 2


@pytest.mark.asyncio
async def test_unknown_response_can_resolve_from_original_key(db_session):
    manifest = await fixture(db_session, name=f"Owned Product {RUN}")
    manifest.pop("product_id")
    manifest.pop("project_id")
    assert (await retire_run_product(db_session, manifest))["product_id"] == PRODUCT


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change,reason",
    [
        ({"tenant_id": "another-tenant"}, "receipt is missing|evaluation workspace"),
        ({"actor_id": "foreign-actor"}, "receipt is missing"),
        ({"idempotency_key": "another_product_key_123"}, "receipt is missing"),
        ({"product_id": "another-product"}, "receipt differs"),
        ({"run_id": "foreign-run-0001"}, "does not match"),
        ({"source_revision": "not-a-sha"}, "pinned run"),
    ],
)
async def test_wrong_owner_scope_or_pinned_run_refuses_mutation(db_session, change, reason):
    manifest = await fixture(db_session)
    manifest.update(change)
    with pytest.raises(FixtureOwnershipError, match=reason):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(Product).where(Product.id == PRODUCT))).archived_at is None


@pytest.mark.asyncio
async def test_reused_provider_project_refuses_cleanup(db_session):
    manifest = await fixture(db_session)
    project = await db_session.scalar(select(Project).where(Project.id == PROJECT))
    project.configuration = {"selected_provider": "shared"}
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="configured or provider"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(ProductProjectBinding))).valid_to is None


@pytest.mark.asyncio
async def test_forged_binding_provenance_refuses_cleanup(db_session):
    manifest = await fixture(db_session)
    binding = await db_session.scalar(select(ProductProjectBinding))
    binding.provenance = {"actor_id": "someone-else", "source": "direct_input"}
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="provenance"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(Product).where(Product.id == PRODUCT))).archived_at is None


@pytest.mark.parametrize("failure", ["missing", "extra_scope", "tenant", "product", "project"])
async def test_product_wide_history_must_still_belong_to_only_the_owned_scope(db_session, failure):
    manifest = await fixture(db_session)
    change = await db_session.scalar(select(ProductChange).where(ProductChange.id == "first-change"))
    snapshot = {"tenant_id": TENANT, "product_id": PRODUCT, "project_id": PROJECT}
    scopes = {PROJECT: snapshot}
    if failure == "extra_scope":
        scopes["shared-project"] = dict(snapshot, project_id="shared-project")
    elif failure != "missing":
        snapshot[f"{failure}_id"] = "foreign"
    change.project_id = None
    change.snapshot = {} if failure == "missing" else {"scope_snapshots": scopes}
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="external or configured history"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(Product).where(Product.id == PRODUCT))).archived_at is None


@pytest.mark.asyncio
async def test_unknown_product_operation_refuses_cleanup(db_session):
    manifest = await fixture(db_session)
    db_session.add(
        ProductOperation(
            tenant_id=TENANT,
            id="external-operation",
            product_id=PRODUCT,
            project_id=PROJECT,
            actor_id=ACTOR,
            operation="provisionResources",
            key_hash="f" * 64,
            request_hash="f" * 64,
            request={},
            expires_at=datetime.now(UTC) + timedelta(days=1),
        )
    )
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="external operation"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(Product).where(Product.id == PRODUCT))).archived_at is None


@pytest.mark.asyncio
async def test_external_history_refuses_cleanup(db_session):
    manifest = await fixture(db_session)
    db_session.add(
        ProductChange(
            tenant_id=TENANT,
            id="foreign-change",
            product_id=PRODUCT,
            project_id=PROJECT,
            revision=2,
            actor_id=ACTOR,
            operation_id="create-operation",
            changed_paths=["/project/provider"],
            snapshot={},
            relationship_versions=[],
        )
    )
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="configured history"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(Product).where(Product.id == PRODUCT))).archived_at is None


@pytest.mark.asyncio
async def test_retired_fixture_is_absent_by_id_list_and_original_create_replay(
    test_client,
    app,
    db_session,
    valid_token_context,
):
    from src.auth.dependencies import get_current_user

    manifest = await fixture(db_session)
    db_session.add(User(id=ACTOR, org_id=TENANT, team_id=valid_token_context.team_id, email="owner@example.test", user_kind="human"))
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: valid_token_context.model_copy(update={"org_id": TENANT, "user_id": ACTOR})
    assert (await test_client.get(f"/v1/products/{PRODUCT}/projects/{PROJECT}")).status_code == 200
    await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert (await test_client.get(f"/v1/products/{PRODUCT}/projects/{PROJECT}")).status_code == 404
    listing = await test_client.get("/v1/products")
    assert listing.status_code == 200 and all(item["id"] != PRODUCT for item in listing.json()["items"])
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.id == "create-operation"))
    replay = await test_client.post("/v1/products", json=operation.request, headers={"Idempotency-Key": KEY})
    assert replay.status_code == 410 and replay.json()["detail"]["code"] == "fixture_removed"


@pytest.mark.asyncio
async def test_real_api_archive_restore_then_retirement_keeps_audit(test_client, app, db_session, valid_token_context):
    from src.auth.dependencies import get_current_user

    manifest = await fixture(db_session)
    db_session.add(User(id=ACTOR, org_id=TENANT, team_id=valid_token_context.team_id, email="owner@example.test", user_kind="human"))
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: valid_token_context.model_copy(update={"org_id": TENANT, "user_id": ACTOR})
    path = f"/v1/products/{PRODUCT}/projects/{PROJECT}"
    edit = await test_client.patch(
        path,
        json={"name": f"eval-product-{RUN}-edited", "purpose": "Updated"},
        headers={"Idempotency-Key": "product-edit-archive-test", "If-Profile-Revision": "1"},
    )
    assert edit.status_code == 200, edit.text
    for action, revision in (("archive", 2), ("restore", 3)):
        result = await test_client.post(
            f"{path}/lifecycle",
            json={"action": action, "reason": "Evaluation"},
            headers={"Idempotency-Key": f"product-{action}-owned-test", "If-Profile-Revision": str(revision)},
        )
        assert result.status_code == 200, result.text
    assert (await test_client.get(f"{path}/changes")).status_code == 200
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt["revision"] == 1 and receipt["cleanup_revision"] == 5
    for target in (path, f"{path}/changes", f"{path}/revisions/1"):
        response = await test_client.get(target)
        assert response.status_code == 404, response.text
    listing = await test_client.get("/v1/products")
    assert listing.status_code == 200 and all(item["id"] != PRODUCT for item in listing.json()["items"])
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.id == "create-operation"))
    replay = await test_client.post("/v1/products", json=operation.request, headers={"Idempotency-Key": KEY})
    assert replay.status_code == 410 and replay.json()["detail"]["code"] == "fixture_removed"
    changes = (await db_session.scalars(select(ProductChange).where(ProductChange.product_id == PRODUCT))).all()
    assert [change.revision for change in changes] == [1, 2, 3, 4, 5]
    assert changes[-1].changed_paths == ["/fixture_cleanup"]
    assert changes[0].snapshot == {"product": {"name": f"eval-product-{RUN}"}}


@pytest.mark.asyncio
async def test_interrupted_after_real_archive_retires_only_the_owned_fixture(test_client, app, db_session, valid_token_context):
    from src.auth.dependencies import get_current_user

    manifest = await fixture(db_session)
    db_session.add(User(id=ACTOR, org_id=TENANT, team_id=valid_token_context.team_id, email="owner@example.test", user_kind="human"))
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: valid_token_context.model_copy(update={"org_id": TENANT, "user_id": ACTOR})
    path = f"/v1/products/{PRODUCT}/projects/{PROJECT}"
    archived = await test_client.post(
        f"{path}/lifecycle",
        json={"action": "archive", "reason": "Evaluation"},
        headers={"Idempotency-Key": "product-archive-interrupted", "If-Profile-Revision": "1"},
    )
    assert archived.status_code == 200, archived.text
    assert archived.json()["archived_at"]
    receipt = await retire_run_product(db_session, manifest)
    await db_session.commit()
    assert receipt["cleanup_revision"] == 3
    for target in (path, f"{path}/changes", f"{path}/revisions/1"):
        assert (await test_client.get(target)).status_code == 404
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.id == "create-operation"))
    replay = await test_client.post("/v1/products", json=operation.request, headers={"Idempotency-Key": KEY})
    assert replay.status_code == 410 and replay.json()["detail"]["code"] == "fixture_removed"
    changes = (await db_session.scalars(select(ProductChange).where(ProductChange.product_id == PRODUCT))).all()
    assert [change.revision for change in changes] == [1, 2, 3]
    assert changes[0].snapshot == {"product": {"name": f"eval-product-{RUN}"}}
    assert changes[-1].changed_paths == ["/fixture_cleanup"]
    assert await retire_run_product(db_session, manifest) == receipt


@pytest.mark.asyncio
async def test_unrecorded_archive_state_cannot_be_reclassified_as_owned_cleanup(db_session):
    manifest = await fixture(db_session)
    product = await db_session.scalar(select(Product).where(Product.id == PRODUCT))
    product.archived_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(FixtureOwnershipError, match="archive|unexpected"):
        await retire_run_product(db_session, manifest)
    await db_session.rollback()
    assert (await db_session.scalar(select(ProductProjectBinding))).valid_to is None
