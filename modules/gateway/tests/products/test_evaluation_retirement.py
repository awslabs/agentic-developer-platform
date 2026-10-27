"""Exercise the registered owning-service route and real IAM authorization chain."""

import hashlib
import json
from copy import deepcopy
from datetime import timedelta
from types import SimpleNamespace

import pytest
from sqlalchemy import func, select

from src.auth.dependencies import get_current_user
from src.products.evaluation_cleanup_routes import BROWSER_REGISTRY_ID, CAPABILITY, EVALUATOR_REGISTRY_ID, RECOVERY_REGISTRY_ID
from src.products.models import Product, ProductChange, ProductOnboardingSession, ProductOperation, ProductProjectBinding, Project
from src.shared.models.organization import Organization, Team, User
from tests.products.membership import add_team_member

PATH = "/internal/v1/product-evaluation/retire"
RUN = "product-42-1"
SOURCE = "a" * 40
ROLE = "arn:aws:iam::123456789012:role/product-evaluator-retirement"
CALLER = "arn:aws:sts::123456789012:assumed-role/product-evaluator-retirement/evaluation"
HEADERS = {"X-Caller-Identity": CALLER, "X-Adp-Edge-Provenance": "controlled-edge-proof"}


@pytest.fixture
def evaluator(monkeypatch):
    monkeypatch.setenv("ADP_PRODUCT_EVALUATOR_ROLE_ARN", ROLE)
    monkeypatch.setenv("BG_TRUST_APIGW_HEADERS", "true")
    monkeypatch.setenv("BG_APIGW_PROVENANCE_SECRET", "controlled-edge-proof")
    entry = {
        "agent_id": EVALUATOR_REGISTRY_ID,
        "agent_name": "Product fixture evaluator",
        "scope": "internal",
        "org_id": "__platform__",
        "team_id": "evaluators",
        "role_arn": ROLE,
        "credential_scopes": [CAPABILITY],
    }
    monkeypatch.setattr("src.auth.agent_registry.get_agent_registry_service", lambda: SimpleNamespace(get_agent_by_role_arn=lambda role: entry))
    return entry


@pytest.fixture
async def owned(test_client, app, db_session, valid_token_context, evaluator, request):
    owner = valid_token_context
    db_session.add(Organization(id=owner.org_id, name="eval-regression-product-browser"))
    db_session.add(User(id=owner.user_id, org_id=owner.org_id, team_id=owner.team_id, email="owner@example.test", user_kind="human"))
    await add_team_member(db_session, owner)
    await db_session.commit()
    app.dependency_overrides[get_current_user] = lambda: owner
    body = {
        "name": f"eval-product-{RUN}" + getattr(request, "param", ""),
        "purpose": "Verify Product workspace",
        "intended_users": ["Maintainers"],
        "starting_point": "idea",
        "project": {"mode": "create"},
    }
    created = await test_client.post("/v1/products", json=body, headers={"Idempotency-Key": "original_product_key_123"})
    assert created.status_code == 201, created.text
    receipt = created.json()
    other = await test_client.post(
        "/v1/products", json={**body, "name": "Unrelated Product"}, headers={"Idempotency-Key": "unrelated_product_key_123"}
    )
    assert other.status_code == 201, other.text
    return (
        {
            "tenant_id": owner.org_id,
            "actor_id": owner.user_id,
            "run_id": RUN,
            "source_revision": SOURCE,
            "idempotency_key": "original_product_key_123",
            "product_id": receipt["product_id"],
            "project_id": receipt["project_id"],
        },
        receipt,
        other.json(),
    )


@pytest.mark.asyncio
async def test_owned_retirement_hides_only_fixture_and_retains_receipts_and_history(test_client, db_session, owned):
    manifest, _, other = owned
    original = await db_session.scalar(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
    original_id, snapshot = original.id, deepcopy(original.snapshot)
    operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.product_id == manifest["product_id"]))
    original_receipt = deepcopy(operation.receipt)
    await db_session.rollback()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 200, response.text
    receipt = response.json()
    assert receipt == {**original_receipt, "fixture_removed": True, "run_id": RUN, "cleanup_revision": 2}
    product_path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    for suffix in ("", "/changes", "/revisions/1"):
        assert (await test_client.get(product_path + suffix)).status_code == 404
    assert [item["id"] for item in (await test_client.get("/v1/products")).json()["items"]] == [other["product_id"]]
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).json() == other
    repeat = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert repeat.status_code == 200 and repeat.json() == receipt
    assert await db_session.scalar(select(func.count()).select_from(Product)) == 2
    assert await db_session.scalar(select(func.count()).select_from(Project)) == 2
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation)) == 2
    assert await db_session.scalar(select(func.count()).select_from(ProductChange)) == 3
    assert (await db_session.get(ProductChange, (manifest["tenant_id"], original_id))).snapshot == snapshot
    binding = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.product_id == manifest["product_id"]))
    assert binding.valid_to is not None
    cleanup = await db_session.scalar(select(ProductChange).where(ProductChange.product_id == manifest["product_id"], ProductChange.revision == 2))
    assert cleanup.changed_paths == ["/fixture_cleanup"] and cleanup.source_revisions == [SOURCE]


@pytest.mark.asyncio
async def test_lost_create_response_recovers_from_original_key(test_client, owned):
    manifest, original, _ = owned
    intent = {key: value for key, value in manifest.items() if key not in {"product_id", "project_id"}}
    first = await test_client.post(PATH, json=intent, headers=HEADERS)
    assert first.status_code == 200, first.text
    assert first.json()["product_id"] == original["product_id"]
    repeat = await test_client.post(PATH, json=intent, headers=HEADERS)
    assert repeat.status_code == 200 and repeat.json() == first.json()


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ("-resume_ui", "-resume_cli", "-progress", "-recovery"), indirect=True)
@pytest.mark.parametrize("stage", ("initial", "selected", "later", "not_applicable"))
async def test_v05_retirement_preserves_onboarding_history(test_client, db_session, owned, stage):
    manifest, _, other = owned
    product_path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    started = await test_client.post(
        product_path + "/onboarding-sessions",
        json={},
        headers={"Idempotency-Key": "v05_cleanup_start_123", "If-Profile-Revision": "1"},
    )
    assert started.status_code == 201, started.text
    session_path = product_path + "/onboarding-sessions/" + started.json()["id"]
    actions = []
    if stage != "initial":
        actions.append({"action": "save", "configuration": {"financials": {}}})
    if stage in ("later", "not_applicable"):
        actions.append({"action": "later", "reason": "Deferred for later."})
    if stage == "not_applicable":
        actions.append({"action": "not_applicable", "reason": "No financial plan yet"})
    for revision, body in enumerate(actions, start=1):
        saved = await test_client.put(
            session_path + "/steps/financials",
            json=body,
            headers={"Idempotency-Key": f"v05_cleanup_step_{revision}_123", "If-Profile-Revision": str(revision)},
        )
        assert saved.status_code == 200, saved.text
    changes = {
        change.id: deepcopy(change.snapshot)
        for change in await db_session.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
    }
    operation_count = await db_session.scalar(select(func.count()).select_from(ProductOperation))
    await db_session.rollback()
    retired = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert retired.status_code == 200, retired.text
    assert retired.json()["fixture_removed"] is True
    for target in (product_path, product_path + "/changes", product_path + "/revisions/1", session_path):
        assert (await test_client.get(target)).status_code == 404
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).json() == other
    repeated = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert repeated.status_code == 200 and repeated.json() == retired.json()
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation)) == operation_count
    for change_id, snapshot in changes.items():
        assert (await db_session.get(ProductChange, (manifest["tenant_id"], change_id))).snapshot == snapshot


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ("-recovery",), indirect=True)
@pytest.mark.parametrize(
    "unsafe",
    (
        "pending_operation",
        "provider_operation",
        "foreign_actor",
        "guided_start",
        "other_step",
        "configured_step",
        "session_proposal",
        "waiting_session",
        "configured_financials",
        "other_applicability",
        "governance",
        "shared_project",
    ),
)
async def test_v05_retirement_refuses_external_or_configured_work(test_client, db_session, owned, unsafe):
    manifest, _, other = owned
    product_path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    started = await test_client.post(
        product_path + "/onboarding-sessions",
        json={},
        headers={"Idempotency-Key": "v05_refusal_start_123", "If-Profile-Revision": "1"},
    )
    assert started.status_code == 201, started.text
    session_id = started.json()["id"]
    saved = await test_client.put(
        product_path + f"/onboarding-sessions/{session_id}/steps/financials",
        json={"action": "save", "configuration": {"financials": {}}},
        headers={"Idempotency-Key": "v05_refusal_step_123", "If-Profile-Revision": "1"},
    )
    assert saved.status_code == 200, saved.text
    operation = await db_session.scalar(
        select(ProductOperation).where(
            ProductOperation.product_id == manifest["product_id"],
            ProductOperation.operation == ("startOnboarding" if unsafe == "guided_start" else "updateStep"),
        )
    )
    session = await db_session.get(ProductOnboardingSession, (manifest["tenant_id"], session_id))
    project = await db_session.get(Project, (manifest["tenant_id"], manifest["project_id"]))
    if unsafe == "pending_operation":
        operation.state = "pending"
    elif unsafe == "provider_operation":
        operation.provider_operation_id = "external-operation"
    elif unsafe == "foreign_actor":
        operation.actor_id = "another-actor"
    elif unsafe in ("guided_start", "other_step", "configured_step"):
        changed = deepcopy(operation.request)
        if unsafe == "guided_start":
            changed["request"]["mode"] = "guided"
        elif unsafe == "other_step":
            changed["step_id"] = "advanced"
        else:
            changed["request"]["configuration"]["financials"] = {"release_target_date": "2030-01-01"}
        operation.request = changed
        operation.request_hash = hashlib.sha256(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    elif unsafe == "session_proposal":
        session.proposals = [{"id": "unresolved-proposal"}]
    elif unsafe == "waiting_session":
        session.state = "waiting_external"
    elif unsafe == "configured_financials":
        project.configuration = {"financials": {"budget_policy_ref": {"record_id": "shared-budget"}}}
    elif unsafe == "other_applicability":
        project.configuration = {"applicability": [{"check_id": "advanced", "state": "later", "reason": "Deferred"}]}
    elif unsafe == "governance":
        project.configuration = {"governance": {"execution_policy_ref": {"record_id": "shared-execution"}}}
    else:
        binding = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.product_id == manifest["product_id"]))
        db_session.add(
            ProductProjectBinding(
                tenant_id=manifest["tenant_id"],
                product_id=other["product_id"],
                project_id=manifest["project_id"],
                valid_from=binding.valid_from - timedelta(days=2),
                valid_to=binding.valid_from - timedelta(days=1),
                provenance={"actor_id": manifest["actor_id"], "source": "direct_input"},
            )
        )
    await db_session.commit()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 409, response.text
    assert (await test_client.get(product_path)).status_code == 200
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).status_code == 200


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ("-unreviewed",), indirect=True)
async def test_v05_retirement_refuses_unreviewed_fixture_name(test_client, owned):
    manifest, _, _ = owned
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 409, response.text


@pytest.mark.asyncio
@pytest.mark.parametrize("actions", [("edit",), ("archive",), ("archive", "restore")])
async def test_owned_retirement_accepts_product_wide_history(test_client, db_session, owned, actions):
    manifest, _, other = owned
    product_path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    for revision, action in enumerate(actions, start=1):
        headers = {"Idempotency-Key": f"owned_fixture_{action}_{revision}", "If-Profile-Revision": str(revision)}
        if action == "edit":
            response = await test_client.patch(product_path, json={"purpose": "Edited in browser"}, headers=headers)
        else:
            response = await test_client.post(product_path + "/lifecycle", json={"action": action, "reason": "Owned evaluation"}, headers=headers)
        assert response.status_code == 200, response.text
    changes = (
        await db_session.scalars(
            select(ProductChange).where(
                ProductChange.product_id == manifest["product_id"],
                ProductChange.revision > 1,
            )
        )
    ).all()
    assert len(changes) == len(actions) and all(change.project_id is None for change in changes)
    snapshots = {change.id: deepcopy(change.snapshot) for change in changes}
    await db_session.rollback()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 200, response.text
    assert response.json()["cleanup_revision"] == len(actions) + 2
    repeat = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert repeat.status_code == 200 and repeat.json() == response.json()
    for suffix in ("", "/changes", "/revisions/1", "/revisions/2"):
        assert (await test_client.get(product_path + suffix)).status_code == 404
    for change_id, snapshot in snapshots.items():
        assert (await db_session.get(ProductChange, (manifest["tenant_id"], change_id))).snapshot == snapshot
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).json() == other


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["actor_id", "project_id", "operation_id"])
async def test_product_wide_history_still_requires_owned_operation(test_client, db_session, owned, field):
    manifest, _, other = owned
    product_path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    edited = await test_client.patch(
        product_path,
        json={"purpose": "Edited in browser"},
        headers={
            "Idempotency-Key": "owned_fixture_edit_1",
            "If-Profile-Revision": "1",
        },
    )
    assert edited.status_code == 200, edited.text
    change = await db_session.scalar(
        select(ProductChange).where(
            ProductChange.product_id == manifest["product_id"],
            ProductChange.revision == 2,
        )
    )
    assert change.project_id is None
    foreign_operation = await db_session.scalar(select(ProductOperation).where(ProductOperation.product_id == other["product_id"]))
    values = {"actor_id": "another-person", "project_id": other["project_id"], "operation_id": foreign_operation.id}
    setattr(change, field, values[field])
    await db_session.commit()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 409, response.text
    assert (await db_session.scalar(select(Product).where(Product.id == manifest["product_id"]))).archived_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "registry_id,setting,role_name",
    [
        (RECOVERY_REGISTRY_ID, "ADP_PRODUCT_RECOVERY_ROLE_ARN", "product-recovery-retirement"),
        (BROWSER_REGISTRY_ID, "ADP_PRODUCT_BROWSER_RETIREMENT_ROLE_ARN", "product-browser-retirement"),
    ],
)
@pytest.mark.parametrize("failure", [None, "evaluator-role", "evaluator-registry", "wrong-account", "forged-edge", "unconfigured"])
async def test_separate_retirement_requires_its_exact_protected_identity(
    test_client,
    db_session,
    owned,
    evaluator,
    monkeypatch,
    failure,
    registry_id,
    setting,
    role_name,
):
    manifest, _, _ = owned
    selected_role = "arn:aws:iam::123456789012:role/" + role_name
    monkeypatch.setenv(setting, selected_role)
    evaluator.update(agent_id=registry_id, role_arn=selected_role)
    headers = {**HEADERS, "X-Caller-Identity": "arn:aws:sts::123456789012:assumed-role/" + role_name + "/retirement"}
    if failure == "evaluator-role":
        headers["X-Caller-Identity"] = CALLER
    elif failure == "evaluator-registry":
        evaluator["agent_id"] = EVALUATOR_REGISTRY_ID
    elif failure == "wrong-account":
        headers["X-Caller-Identity"] = headers["X-Caller-Identity"].replace("123456789012", "000000000000")
    elif failure == "forged-edge":
        headers["X-Adp-Edge-Provenance"] = "forged-proof"
    elif failure == "unconfigured":
        monkeypatch.delenv(setting)
    intent = {key: value for key, value in manifest.items() if key not in {"product_id", "project_id"}}
    response = await test_client.post(PATH, json=intent, headers=headers)
    if failure is not None:
        assert response.status_code == 403, response.text
        assert (await db_session.scalar(select(Product).where(Product.id == manifest["product_id"]))).archived_at is None
    else:
        assert response.status_code == 200, response.text
        assert response.json()["product_id"] == manifest["product_id"] and response.json()["fixture_removed"] is True
        repeat = await test_client.post(PATH, json=intent, headers=headers)
        assert repeat.status_code == 200 and repeat.json() == response.json()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "changed",
    [
        {"actor_id": "other-person"},
        {"tenant_id": "other-tenant"},
        {"run_id": "product-43-1"},
        {"idempotency_key": "other_product_key_123"},
        {"product_id": "other-product"},
        {"project_id": "other-project"},
    ],
)
async def test_wrong_owner_or_original_intent_cannot_retire(test_client, db_session, owned, changed):
    manifest, _, _ = owned
    response = await test_client.post(PATH, json={**manifest, **changed}, headers=HEADERS)
    assert response.status_code == 409, response.text
    assert await db_session.scalar(select(func.count()).select_from(ProductChange)) == 2
    assert (await db_session.scalar(select(Product).where(Product.id == manifest["product_id"]))).archived_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["configured", "reassigned-team", "cleared-team", "rebound", "foreign-history"])
async def test_shared_or_configured_fixture_is_not_retired(test_client, db_session, owned, kind):
    manifest, _, other = owned
    if kind == "configured":
        project = await db_session.scalar(select(Project).where(Project.id == manifest["project_id"]))
        project.configuration = {"provider": "shared"}
    elif kind in {"reassigned-team", "cleared-team"}:
        product = await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))
        original = await db_session.scalar(select(ProductChange).where(ProductChange.product_id == product.id, ProductChange.revision == 1))
        assert product.team_id == original.snapshot["product"]["team_id"]
        if kind == "reassigned-team":
            db_session.add(Team(id="different-team", org_id=manifest["tenant_id"], department_id="fixture-department", name="Another team"))
        product.team_id = "different-team" if kind == "reassigned-team" else None
    elif kind == "rebound":
        binding = await db_session.scalar(select(ProductProjectBinding).where(ProductProjectBinding.product_id == manifest["product_id"]))
        binding.valid_to = binding.valid_from + timedelta(seconds=1)
        await db_session.flush()
        db_session.add(
            ProductProjectBinding(
                tenant_id=manifest["tenant_id"],
                product_id=other["product_id"],
                project_id=manifest["project_id"],
                valid_from=binding.valid_to + timedelta(seconds=1),
                provenance={"actor_id": manifest["actor_id"], "source": "direct_input"},
            )
        )
    else:
        change = await db_session.scalar(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
        change.actor_id = "another-person"
    await db_session.commit()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 409, response.text
    assert (await db_session.scalar(select(Product).where(Product.id == manifest["product_id"]))).archived_at is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "failure",
    [
        "no-iam",
        "forged-edge",
        "wrong-scope",
        "missing-capability",
        "wrong-registry-id",
        "wrong-role",
        "wrong-account",
        "unconfigured",
    ],
)
async def test_real_authorization_chain_refuses_unentitled_cleanup(test_client, db_session, owned, evaluator, monkeypatch, failure):
    manifest, _, _ = owned
    headers = dict(HEADERS)
    if failure == "no-iam":
        headers = {"Authorization": "Bearer ordinary-token"}
    elif failure == "forged-edge":
        headers["X-Adp-Edge-Provenance"] = "forged-proof"
    elif failure == "wrong-scope":
        evaluator["scope"] = "tenant"
    elif failure == "missing-capability":
        evaluator["credential_scopes"] = []
    elif failure == "wrong-registry-id":
        evaluator["agent_id"] = "another-evaluator"
    elif failure == "wrong-role":
        headers["X-Caller-Identity"] = CALLER.replace("product-evaluator-retirement", "other-role")
    elif failure == "wrong-account":
        headers["X-Caller-Identity"] = CALLER.replace("123456789012", "000000000000")
    else:
        monkeypatch.delenv("ADP_PRODUCT_EVALUATOR_ROLE_ARN")
    response = await test_client.post(PATH, json=manifest, headers=headers)
    assert response.status_code == 403, response.text
    assert await db_session.scalar(select(func.count()).select_from(ProductChange)) == 2
    assert (await db_session.scalar(select(Product).where(Product.id == manifest["product_id"]))).archived_at is None


@pytest.mark.asyncio
async def test_protected_route_refuses_connected_mode_without_owned_scope(test_client, owned):
    manifest, _, _ = owned
    response = await test_client.post(PATH, json={**manifest, "scope_fixture_mode": "connected_scope"}, headers=HEADERS)
    assert response.status_code == 409
    assert "ownership" in response.json()["detail"].lower()
    invalid = await test_client.post(PATH, json={**manifest, "scope_fixture_mode": "unsupported"}, headers=HEADERS)
    assert invalid.status_code == 422


async def connect_owned_fixture(db, manifest):
    tenant = await db.get(Organization, manifest["tenant_id"])
    tenant.name = "Connected customer workspace"
    owner = await db.get(User, manifest["actor_id"])
    owner.role = "member"
    owner.cognito_username = "eval-regression-owner"
    owner.cognito_sub = "owned-subject"
    owner.team_id = "evaluation-team"
    db.add_all(
        [
            Team(id="evaluation-team", org_id=manifest["tenant_id"], department_id="evaluation-department", name="Evaluation team"),
            User(
                id="evaluation-editor",
                org_id=manifest["tenant_id"],
                team_id="evaluation-team",
                email="editor@example.test",
                role="member",
                user_kind="human",
                cognito_username="eval-regression-editor",
                cognito_sub="editor-subject",
            ),
        ]
    )
    await db.commit()
    manifest.update(scope_fixture_mode="connected_scope", fixture_editor_id="evaluation-editor")


@pytest.mark.asyncio
@pytest.mark.parametrize("connected", [False, True])
@pytest.mark.parametrize("owned", ["-v11_idea", "-v11_existing_assets", "-v11_running_product", "-v11_resume", "-v11_release"], indirect=True)
async def test_workspace_retirement_preserves_real_edits_and_session(test_client, db_session, owned, connected):
    manifest, initial, other = owned
    if connected:
        await connect_owned_fixture(db_session, manifest)
    path = f"/v1/products/{manifest['product_id']}/projects/{manifest['project_id']}"
    suffix = initial["product"]["name"].split("-v11_", 1)[1]
    revision = initial["revision"]
    if suffix in ("existing_assets", "running_product"):
        updated = await test_client.patch(
            path,
            json={"starting_point": suffix},
            headers={
                "Idempotency-Key": "workspace_starting_point_123",
                "If-Profile-Revision": str(revision),
            },
        )
        assert updated.status_code == 200, updated.text
        revision = updated.json()["revision"]
    started = await test_client.post(
        path + "/onboarding-sessions",
        json={},
        headers={
            "Idempotency-Key": "workspace_start_session_123",
            "If-Profile-Revision": str(revision),
        },
    )
    assert started.status_code == 201, started.text
    for width in (390, 1440):
        updated = await test_client.patch(
            path,
            json={"purpose": f"Workspace edit at {width}px"},
            headers={
                "Idempotency-Key": f"workspace_edit_{width}_123",
                "If-Profile-Revision": str(revision),
            },
        )
        assert updated.status_code == 200, updated.text
        revision = updated.json()["revision"]
    history = {
        c.id: deepcopy(c.snapshot) for c in await db_session.scalars(select(ProductChange).where(ProductChange.product_id == manifest["product_id"]))
    }
    await db_session.rollback()
    retired = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert retired.status_code == 200, retired.text
    assert retired.json()["fixture_removed"] is True
    assert (await test_client.post(PATH, json=manifest, headers=HEADERS)).json() == retired.json()
    for target in (path, path + "/changes", path + "/onboarding-sessions/" + started.json()["id"]):
        assert (await test_client.get(target)).status_code == 404
    assert (await test_client.get(f"/v1/products/{other['product_id']}/projects/{other['project_id']}")).json() == other
    for key, snapshot in history.items():
        assert (await db_session.get(ProductChange, (manifest["tenant_id"], key))).snapshot == snapshot
    if connected:
        assert (await db_session.get(User, "evaluation-editor")).team_id == "evaluation-team"
        assert (await db_session.get(Organization, manifest["tenant_id"])).name == "Connected customer workspace"


@pytest.mark.asyncio
@pytest.mark.parametrize("owned", ["-v11_resume"], indirect=True)
@pytest.mark.parametrize("fault", ["missing_editor", "admin_editor", "other_team", "wrong_owner", "other_scope", "wrong_mode"])
async def test_single_project_connected_retirement_refuses_unowned_identity(test_client, db_session, owned, fault):
    manifest, _, other = owned
    await connect_owned_fixture(db_session, manifest)
    if fault == "missing_editor":
        manifest.pop("fixture_editor_id")
    elif fault == "admin_editor":
        (await db_session.get(User, "evaluation-editor")).role = "org_admin"
    elif fault == "other_team":
        (await db_session.get(User, "evaluation-editor")).team_id = "another-team"
    elif fault == "wrong_owner":
        (await db_session.get(User, manifest["actor_id"])).cognito_username = "customer-owner"
    elif fault == "other_scope":
        manifest["scope"] = {"editor_id": "evaluation-editor", "project_id": other["project_id"]}
    else:
        manifest.pop("scope_fixture_mode")
    await db_session.commit()
    response = await test_client.post(PATH, json=manifest, headers=HEADERS)
    assert response.status_code == 409, response.text
    assert (await db_session.get(Product, (manifest["tenant_id"], manifest["product_id"]))).archived_at is None
