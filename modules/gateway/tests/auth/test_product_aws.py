"""Exercise shared AWS setup and real broker authorization with STS at the boundary."""

import asyncio
import json
import sys
from contextlib import aclosing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import Request
from sqlalchemy import delete, select

from src.auth.aws_connection_authority import connection_binding
from src.auth.middleware import get_current_user_context
from src.auth.product_aws_routes import router as product_router
from src.auth.vault_service import _visible_credential_filter
from src.internal import assume_role_routes
from src.internal.auth_deps import verify_internal_or_irsa
from src.internal.credential_binding import BindingResult
from src.internal.sts_assume_service import AssumeRoleResult, STSAssumeError
from src.products.models import Product, ProductProjectBinding, Project, ProjectRun
from src.shared.database import get_db
from src.shared.models.audit import AuditLog
from src.shared.models.organization import TeamMembership, User
from src.shared.models.vault import UserCredential
from src.shared.services.credential_resolver import CredentialNotFoundError, CredentialResolver
from tests.auth.test_aws_connect import (  # noqa: F401
    ALICE,
    ALICE_DB_ID,
    BOB,
    BOB_DB_ID,
    _moto_s3,
    app_and_client,
    load_credential,
    mock_sm,
)
from tests.cli.test_superplane_existing_registration import isolated


def in_db(app, callback):
    async def run():
        async with aclosing(app.dependency_overrides[get_db]()) as sessions:
            async for db in sessions:
                result = await callback(db)
                await db.commit()
                return result

    return asyncio.run(run())


@pytest.fixture
def shared(app_and_client, mock_sm, monkeypatch):  # noqa: F811 — reuse the mounted personal-connection fixtures
    monkeypatch.setenv("ADP_GATEWAY_ACCOUNT_ID", "999999999999")
    monkeypatch.setenv("ADP_GATEWAY_ROLE_ARN", "arn:aws:iam::999999999999:role/adp-gateway")
    app, client = app_and_client
    app.include_router(product_router)
    app.include_router(assume_role_routes.router)
    app.dependency_overrides[get_current_user_context] = lambda: ALICE
    app.dependency_overrides[assume_role_routes.get_secrets_manager] = lambda: mock_sm

    async def seed(db):
        for user_id in (ALICE_DB_ID, BOB_DB_ID):
            db.add(TeamMembership(user_id=user_id, org_id=ALICE.org_id, team_id=ALICE.team_id))
        bob = await db.get(User, BOB_DB_ID)
        bob.team_id = "another-primary-team"
        for product, project in (("product-a", "base-a"), ("product-b", "base-b")):
            db.add(
                Product(
                    id=product,
                    tenant_id=ALICE.org_id,
                    name=product,
                    purpose="Test",
                    intended_users=[],
                    owner_user_id=ALICE_DB_ID,
                    team_id=ALICE.team_id,
                    starting_point="new",
                    created_by=ALICE_DB_ID,
                )
            )
            db.add(Project(id=project, tenant_id=ALICE.org_id, name="Base", owner_user_id=ALICE_DB_ID))
            await db.flush()
            db.add(ProductProjectBinding(tenant_id=ALICE.org_id, product_id=product, project_id=project, is_base=True, provenance={}))
        db.add(
            ProjectRun(
                tenant_id=ALICE.org_id,
                product_id="product-a",
                project_id="base-a",
                run_id="run-a",
                owner_user_id=ALICE_DB_ID,
                relationship_revision=1,
            )
        )

    in_db(app, seed)
    calls = []

    def assume(**kwargs):
        calls.append(kwargs)
        return AssumeRoleResult(
            "temporary-access",
            "temporary-secret",
            "temporary-token",
            (datetime.now(UTC) + timedelta(minutes=15)).isoformat(),
            "us-east-1",
            "product-aws",
            assumed_role_arn=f"arn:aws:sts::123456789012:assumed-role/{kwargs['role_arn'].rsplit('/', 1)[-1]}/verification",
        )

    monkeypatch.setattr("src.auth.aws_connect_routes.assume_role", assume)
    monkeypatch.setattr("src.auth.aws_connect_routes.require_external_id_enforcement", lambda **kwargs: None)
    monkeypatch.setattr("src.auth.product_aws_verification.verify_product_trust", lambda **kwargs: None)
    monkeypatch.setattr(assume_role_routes, "assume_role", assume)
    return app, client, calls


def create(client, product="product-a", verify=True):
    result = client.post("/auth/credentials/aws/connect", json={"nickname": "test", "account_id": "123456789012", "product_id": product})
    assert result.status_code == 201, result.text
    credential = result.json()["credential_id"]
    if verify:
        response = client.post("/auth/credentials/aws/verify", json={"credential_id": credential, "product_id": product})
        assert response.status_code == 200, response.text
        assert response.json()["status"] == "verified", response.text
    return credential, result.json()


@pytest.fixture
def registration_domain(monkeypatch):
    domain = Path(__file__).resolve().parents[3] / "domain-apps/superplane"
    for relative in ("src/superplane-api", "auth", "contracts", "executor", "."):
        monkeypatch.syspath_prepend(str(domain / relative))
    monkeypatch.syspath_prepend(str(domain.parents[1] / "harness/jobs"))
    monkeypatch.setenv("DATABASE_URL", "postgresql+asyncpg://localhost/superplane_offline_test")
    monkeypatch.setenv("SUPERPLANE_DATABASE_ALLOW_UNVERIFIED_LOCAL_TLS", "true")
    loaded = set(sys.modules)
    try:
        yield
    finally:
        for name in set(sys.modules) - loaded:
            if name.split(".")[0] in {
                "app",
                "superplane_auth",
                "superplane_contracts",
                "superplane_executor",
                "workspace_provisioning",
                "harness_jobs",
            }:
                sys.modules.pop(name, None)


@pytest.mark.usefixtures(isolated.__name__, "registration_domain")
def test_cli_registration_reaches_product_session_through_gateway_without_false_ready(shared, monkeypatch):
    import uuid
    from types import SimpleNamespace

    import httpx
    from fastapi import FastAPI
    from httpx import ASGITransport

    from src.auth.dependencies import get_current_user
    from src.domain_proxy import superplane as proxy
    from src.products.routes import router as products_router
    from tests.cli.test_superplane_existing_registration import cli

    gateway, client, assumes = shared
    credential_id, _ = create(client)
    assumes.clear()
    gateway.include_router(products_router)
    gateway.include_router(proxy.router)
    gateway.dependency_overrides[get_current_user] = lambda: ALICE
    monkeypatch.setattr(proxy, "enabled", lambda: True)
    monkeypatch.setattr(
        proxy,
        "registration",
        lambda: {"namespace": "superplane", "release_id": "a" * 64},
    )

    from app.config import settings as domain_settings
    from app.middleware.auth import get_current_org
    from app.routers import onboarding
    from app.services import existing_cluster_registration, existing_cluster_target, registration_authority

    domain = FastAPI()
    domain.include_router(onboarding.router)
    domain.dependency_overrides[get_current_org] = lambda: uuid.uuid4()

    @domain.middleware("http")
    async def verified_caller(request, call_next):
        request.state.caller = SimpleNamespace(principal=SimpleNamespace(account_type="human"))
        return await call_next(request)

    async def authorized(*_):
        return None

    async def pinned(_, __, body):
        return body

    class OfflineSession:
        async def __aenter__(self):
            return self

        async def __aexit__(self, *_):
            return None

    inspections = []

    async def inspected(body, connection, session):
        inspections.append((body.project_id, connection["id"], session["access_key_id"]))
        assert session["secret_access_key"] == "temporary-secret"
        return {"namespace_uid": "existing-uid"}

    monkeypatch.setattr(
        onboarding,
        "policy_for",
        lambda *_: SimpleNamespace(
            permitted_target_accounts={"123456789012"},
            permitted_regions={"us-east-1"},
        ),
    )
    monkeypatch.setattr(onboarding, "async_session_factory", OfflineSession)
    monkeypatch.setattr(registration_authority, "require_registration_authority", authorized)
    monkeypatch.setattr(existing_cluster_registration, "pinned_registration_request", pinned)
    monkeypatch.setattr(existing_cluster_target, "inspect_existing_target", inspected)
    monkeypatch.setattr(domain_settings, "adp_gateway_public_url", "https://gateway.example.invalid")

    outbound = []
    original_client = httpx.AsyncClient

    async def relay(request):
        outbound.append((request.method, request.url.path, request.headers.get("authorization")))
        target = gateway if request.url.host == "gateway.example.invalid" else domain
        async with original_client(transport=ASGITransport(app=target)) as connection:
            response = await connection.request(
                request.method,
                str(request.url),
                headers=request.headers,
                content=request.content,
            )
        return httpx.Response(response.status_code, headers=response.headers, content=response.content)

    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **options: original_client(transport=httpx.MockTransport(relay), **options),
    )

    class GatewayApi:
        base = "https://gateway.example.invalid/api"
        submissions = []

        def request(self, method, path, body=None, **kwargs):
            self.submissions.append((method, path, body))
            response = client.request(
                method,
                path,
                json=body,
                headers={"Authorization": "Bearer " + kwargs["token"]},
            )
            result = response.json()
            if response.status_code >= 400:
                detail = result.get("detail", {})
                raise cli.CliError(
                    "Registration refused",
                    detail.get("code", "registration_unavailable"),
                    status_code=response.status_code,
                    server_message=detail.get("message"),
                )
            return result

    from tests.cli.test_superplane_existing_registration import ARGS, OPERATION

    args = cli.parser().parse_args(
        [
            *ARGS,
            "--product",
            "product-a",
            "--credential-reference",
            credential_id,
            "--operation-id",
            OPERATION,
            "--yes",
        ]
    )
    api = GatewayApi()
    with pytest.raises(cli.CliError, match="execution binding is not installed"):
        cli.run(args, api)
    with pytest.raises(cli.CliError, match="execution binding is not installed"):
        cli.run(args, api)
    assert len(assumes) == 2
    assert len(inspections) == 2
    assert all(
        method == "POST"
        and path == "/superplane/v1/workspaces/register-existing-cluster"
        and body["operation_id"] == OPERATION
        and body["credential_reference_id"] == credential_id
        for method, path, body in api.submissions
    )
    assert cli.create_recoveries()[OPERATION].get("phase") is None
    assert all(credential == credential_id for _, credential, _ in inspections)
    assert all(call["project_id"] == "base-a" for call in assumes)
    assert [path for _, path, _ in outbound].count(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/session") == 2
    assert {bearer for _, _, bearer in outbound} == {"Bearer " + cli.common.access_token()}
    assert "temporary-secret" not in str(cli.create_recoveries())

    before = len(outbound)
    before_submissions = len(api.submissions)
    dry_run = cli.parser().parse_args([*ARGS, "--dry-run", "--json"])
    assert cli.run(dry_run, api)["detail"]["performed"] == "nothing"
    assert len(outbound) == before
    assert len(api.submissions) == before_submissions

    async def revoke(db):
        await db.execute(delete(TeamMembership).where(TeamMembership.user_id == ALICE_DB_ID))

    in_db(gateway, revoke)
    with pytest.raises(cli.CliError) as denied:
        cli.run(args, api)
    assert denied.value.status_code == 404
    assert len(assumes) == 2
    assert len(inspections) == 2
    assert cli.create_recoveries()[OPERATION].get("phase") is None


def test_setup_is_product_owned_and_personal_fallback_cannot_find_it(shared):
    app, client, _ = shared
    credential_id, setup = create(client)
    credential = load_credential(app, credential_id)
    assert credential.owner_scope == "product" and credential.user_id is None
    assert "aws_role_product_v1.yaml" in setup["launch_url"]
    assert "param_ProductId=product-a" in setup["launch_url"]
    assert "UserSessionTag" not in setup["launch_url"]

    async def check(db):
        with pytest.raises(CredentialNotFoundError):
            await CredentialResolver(db).resolve(org_id=ALICE.org_id, user_id=ALICE_DB_ID, service="aws", label="test")
        from sqlalchemy import or_

        caller = ALICE.model_copy(update={"user_id": ALICE_DB_ID})
        assert not (await db.scalars(select(UserCredential).where(or_(*_visible_credential_filter(caller))))).all()

    in_db(app, check)


def test_teammate_gets_attributed_session_with_current_membership_and_base_project(shared):
    app, client, calls = shared
    credential_id, _ = create(client)
    app.dependency_overrides[get_current_user_context] = lambda: BOB
    result = client.post(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/session", json={})
    assert result.status_code == 200, result.text
    assert result.headers["cache-control"] == "no-store"
    assert result.json()["access_key_id"] == "temporary-access"
    assert calls[-1]["user_id"] == BOB_DB_ID
    assert calls[-1]["product_id"] == "product-a"
    assert calls[-1]["project_id"] == "base-a"

    async def audit(db):
        row = (await db.scalars(select(AuditLog).where(AuditLog.event_type == "vault_aws_role_assumed"))).one()
        assert row.details["authorized_user_id"] == BOB_DB_ID
        assert row.details["product_id"] == "product-a"
        assert "temporary-secret" not in json.dumps(row.details)

    in_db(app, audit)


@pytest.mark.parametrize("change", ["removed_member", "wrong_product", "wrong_project", "expired", "agent_disabled"])
def test_human_scope_and_revocation(shared, change):
    app, client, calls = shared
    credential_id, _ = create(client)
    app.dependency_overrides[get_current_user_context] = lambda: BOB

    async def mutate(db):
        if change == "removed_member":
            await db.execute(delete(TeamMembership).where(TeamMembership.user_id == BOB_DB_ID))
        if change == "expired":
            row = await db.get(UserCredential, credential_id)
            row.expires_at = datetime.now(UTC) - timedelta(seconds=1)
        if change == "agent_disabled":
            row = await db.get(UserCredential, credential_id)
            row.agent_consent = False

    in_db(app, mutate)
    calls.clear()
    product = "product-b" if change == "wrong_product" else "product-a"
    result = client.post(
        f"/auth/credentials/aws/product/{product}/connections/{credential_id}/session",
        json={"project_id": "base-b"} if change == "wrong_project" else {},
    )
    if change == "agent_disabled":
        assert result.status_code == 200  # Agent consent does not revoke teammates.
    else:
        assert result.status_code in (403, 404, 409), result.text
        assert calls == []


@pytest.mark.parametrize("change", [None, "matching_flow", "wrong_flow", "other_product", "missing_run", "agent_disabled", "removed_owner"])
def test_worker_uses_authenticated_run_and_never_request_product(shared, monkeypatch, change):
    app, client, calls = shared
    credential_id, _ = create(client, "product-b" if change == "other_product" else "product-a")
    grant = SimpleNamespace(tenant_id=ALICE.org_id, flow_id=None, principal="run-a#1", authority=SimpleNamespace(human_id=ALICE_DB_ID))

    async def transport(request: Request):
        request.state.agent_broker_grant = grant
        body = await request.json()
        request.state.agent_credential_binding = BindingResult(
            ALICE_DB_ID, True, False, ALICE_DB_ID, invocation_id=body["invocation_id"], tenant_id=ALICE.org_id
        )

    app.dependency_overrides[verify_internal_or_irsa] = transport
    monkeypatch.setattr(assume_role_routes, "verify_selected_user_credential", AsyncMock())

    async def mutate(db):
        if change in {"matching_flow", "wrong_flow"}:
            grant.flow_id = "delivery-flow-a"
            row = await db.get(ProjectRun, (ALICE.org_id, "run-a"))
            row.flow_id = "delivery-flow-a" if change == "matching_flow" else "delivery-flow-b"
        if change == "agent_disabled":
            row = await db.get(UserCredential, credential_id)
            row.agent_consent = False
        if change == "removed_owner":
            await db.execute(delete(TeamMembership).where(TeamMembership.user_id == ALICE_DB_ID))

    in_db(app, mutate)
    calls.clear()
    result = client.post(
        "/internal/v1/credential-assume-role",
        json={
            "user_id": ALICE_DB_ID,
            "agent_id": "developer",
            "task_id": "task",
            "credential_id": credential_id,
            "invocation_id": "unrecorded" if change == "missing_run" else "run-a",
            "product_id": "product-b",
        },
    )
    if change in {None, "matching_flow"}:
        assert result.status_code == 200, result.text
        assert calls[-1]["product_id"] == "product-a" and calls[-1]["run_id"] == "run-a"
    else:
        assert result.status_code in (403, 404), result.text
        assert calls == []


def test_product_members_can_use_but_cannot_change_shared_authority(shared):
    app, client, _ = shared
    credential_id, _ = create(client)
    app.dependency_overrides[get_current_user_context] = lambda: BOB
    root = f"/auth/credentials/aws/product/product-a/connections/{credential_id}"
    assert client.put(f"{root}/agent-access", json={"enabled": False}).status_code == 403
    assert client.post(f"{root}/disconnect").status_code == 403
    assert client.get("/auth/credentials/aws/product/product-a/connections").json()[0]["can_manage"] is False


@pytest.mark.parametrize(
    "change",
    [
        None,
        "replayed_admission",
        "wrong_parent",
        "missing_parent",
        "wrong_reference",
        "wrong_authority_kind",
        "wrong_authority_tenant",
        "wrong_grant_tenant",
        "wrong_owner",
        "nonnull_wrong_flow",
        "other_product",
        "inactive_project",
        "removed_owner",
        "agent_disabled",
    ],
)
def test_standalone_github_worker_product_session(shared, monkeypatch, change):
    """Real broker + stored attribution; only STS and authenticated transport are fixtures."""
    from src.agentauth.grants import AuthorityReference
    from src.products.work_scope import ProjectAttribution, bind_run

    app, client, calls = shared
    credential_id, _ = create(client, "product-b" if change == "other_product" else "product-a")
    correlation = "github-event:" + "a" * 64
    run_id = "github-issue-run"
    grant = SimpleNamespace(
        tenant_id="other-org" if change == "wrong_grant_tenant" else ALICE.org_id,
        flow_id=correlation,
        principal=f"{run_id}#1",
        authority=AuthorityReference(
            kind="gate_decision" if change == "wrong_authority_kind" else "github_event",
            reference_id="other-event" if change == "wrong_reference" else correlation,
            org_id="other-org" if change == "wrong_authority_tenant" else ALICE.org_id,
            human_id=BOB_DB_ID if change == "wrong_owner" else ALICE_DB_ID,
        ),
    )

    async def admission(db):
        args = dict(
            scope=ProjectAttribution(ALICE.org_id, "product-a", "base-a", 1),
            run_id=run_id,
            owner_user_id=ALICE_DB_ID,
            parent_run_id=correlation,
        )
        await bind_run(db, **args)
        if change == "replayed_admission":
            await db.commit()
            await bind_run(db, **args)
        row = await db.get(ProjectRun, (ALICE.org_id, run_id))
        assert row.flow_id is None and row.parent_run_id == correlation
        if change in {"wrong_parent", "missing_parent"}:
            row.parent_run_id = "other-event" if change == "wrong_parent" else None
        if change == "nonnull_wrong_flow":
            row.flow_id = "other-flow"
        if change == "inactive_project":
            project = await db.get(Project, (ALICE.org_id, "base-a"))
            project.archived_at = datetime.now(UTC)
        if change == "removed_owner":
            await db.execute(delete(TeamMembership).where(TeamMembership.user_id == ALICE_DB_ID))
        if change == "agent_disabled":
            credential = await db.get(UserCredential, credential_id)
            credential.agent_consent = False

    in_db(app, admission)

    async def transport(request: Request):
        request.state.agent_broker_grant = grant
        request.state.agent_credential_binding = BindingResult(ALICE_DB_ID, True, False, ALICE_DB_ID, invocation_id=run_id, tenant_id=ALICE.org_id)

    app.dependency_overrides[verify_internal_or_irsa] = transport
    monkeypatch.setattr(assume_role_routes, "verify_selected_user_credential", AsyncMock())
    calls.clear()
    result = client.post(
        "/internal/v1/credential-assume-role",
        json={"user_id": ALICE_DB_ID, "agent_id": "developer", "task_id": "task", "credential_id": credential_id, "invocation_id": run_id},
    )
    if change in {None, "replayed_admission"}:
        assert result.status_code == 200, result.text
        assert calls[-1]["product_id"] == "product-a" and calls[-1]["run_id"] == run_id

        async def unchanged(db):
            row = await db.get(ProjectRun, (ALICE.org_id, run_id))
            assert row.flow_id is None and row.parent_run_id == correlation
            assert row.owner_user_id == ALICE_DB_ID

        in_db(app, unchanged)
    else:
        assert result.status_code in (403, 404), result.text
        assert calls == []


def test_reconnect_reuses_display_name_but_never_revives_old_authority(shared):
    app, client, _ = shared
    original, _ = create(client)
    first_role = load_credential(app, original).scopes["role_arn"]
    assert client.post(f"/auth/credentials/aws/product/product-a/connections/{original}/disconnect").status_code == 204
    replacement, _ = create(client)
    assert replacement != original
    assert load_credential(app, replacement).scopes["role_arn"] != first_role
    assert client.post(f"/auth/credentials/aws/product/product-a/connections/{original}/session", json={}).status_code == 409
    assert [row["id"] for row in client.get("/auth/credentials/aws/product/product-a/connections").json()] == [replacement]


def test_explicit_personal_conversion_requires_new_verification(shared):
    app, client, calls = shared
    original = client.post("/auth/credentials/aws/connect", json={"nickname": "personal", "account_id": "123456789012"})
    credential_id = original.json()["credential_id"]
    result = client.post(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/share")
    assert result.status_code == 200, result.text
    assert load_credential(app, credential_id).aws_verified_at is None
    trust = result.json()["trust_policy"]["Statement"][0]["Condition"]["StringEquals"]
    assert trust["aws:RequestTag/adp:product_id"] == "product-a" and "aws:RequestTag/adp:user_id" not in trust
    calls.clear()
    assert client.post(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/session", json={}).status_code == 409
    assert calls == []


def test_product_ownership_is_part_of_verification_fingerprint(shared):
    app, client, _ = shared
    credential_id, _ = create(client)
    row = load_credential(app, credential_id)
    before = connection_binding(row)
    row.product_id = "product-b"
    assert connection_binding(row) != before


@pytest.mark.parametrize("allowed_wrong_scope", [None, "product_id", "tenant_id", "missing_tags"])
def test_trust_probe_requires_product_and_tenant_but_allows_other_teammates(monkeypatch, allowed_wrong_scope):
    from src.auth.product_aws_verification import verify_product_trust

    calls = []

    def assume(**kwargs):
        calls.append(kwargs)
        wrong = (
            "missing_tags"
            if kwargs.get("product_id") is None
            else "product_id"
            if kwargs["product_id"] != "product-a"
            else "tenant_id"
            if kwargs["tenant_id"] != "org-a"
            else None
        )
        if wrong and wrong != allowed_wrong_scope:
            raise STSAssumeError("denied", code="AccessDenied")

    monkeypatch.setattr("src.auth.product_aws_verification.assume_role", assume)
    if allowed_wrong_scope:
        with pytest.raises(STSAssumeError, match="product and tenant"):
            verify_product_trust(product_id="product-a", tenant_id="org-a", user_id="alice")
    else:
        verify_product_trust(product_id="product-a", tenant_id="org-a", user_id="alice")
    assert calls[0]["user_id"] != "alice"


def test_membership_revoked_during_sts_does_not_deliver_credentials(shared, monkeypatch):
    app, client, calls = shared
    credential_id, _ = create(client)
    original = assume_role_routes.assume_role

    def revoked(**kwargs):
        result = original(**kwargs)

        async def remove(db):
            await db.execute(delete(TeamMembership).where(TeamMembership.user_id == BOB_DB_ID))

        in_db(app, remove)
        return result

    monkeypatch.setattr(assume_role_routes, "assume_role", revoked)
    app.dependency_overrides[get_current_user_context] = lambda: BOB
    result = client.post(f"/auth/credentials/aws/product/product-a/connections/{credential_id}/session", json={})
    assert result.status_code == 404, result.text
    assert "temporary-secret" not in result.text


def test_shared_template_pins_product_and_tenant_and_default_is_read_only():
    from tests.auth.test_aws_role_v2_template import TEMPLATE_DIR, _load

    template = _load(TEMPLATE_DIR / "aws_role_product_v1.yaml")
    assert template["Parameters"]["AccessLevel"]["Default"] == "read-only"
    statements = template["Resources"]["ProductRole"]["Properties"]["AssumeRolePolicyDocument"]["Statement"]
    assume = next(item for item in statements if item["Action"] == "sts:AssumeRole")
    tags = next(item for item in statements if item["Action"] == "sts:TagSession")
    conditions = assume["Condition"]["StringEquals"]
    assert conditions == {
        "aws:PrincipalArn": "GatewayRolePrincipal",
        "sts:ExternalId": "ExternalId",
        "aws:RequestTag/adp:tenant_id": "TenantId",
        "aws:RequestTag/adp:product_id": "ProductId",
    }
    assert tags["Condition"]["StringEquals"] == {key: value for key, value in conditions.items() if key != "sts:ExternalId"}


def test_service_adapters_use_current_product_membership_and_project_binding(shared):
    from src.auth.product_aws_authority import credential_owner_access

    app, client, _ = shared
    credential_id, _ = create(client)

    async def check(db):
        credential = await db.get(UserCredential, credential_id)
        assert await credential_owner_access(db, credential, BOB_DB_ID, "base-a")
        assert not await credential_owner_access(db, credential, BOB_DB_ID, "base-b")
        await db.execute(delete(TeamMembership).where(TeamMembership.user_id == BOB_DB_ID))
        assert not await credential_owner_access(db, credential, BOB_DB_ID, "base-a")

    in_db(app, check)
