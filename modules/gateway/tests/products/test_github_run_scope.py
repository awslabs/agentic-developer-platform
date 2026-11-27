"""Ordinary protected GitHub mentions share their Product's meter and Activity."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from sqlalchemy import delete
from sqlalchemy.exc import SQLAlchemyError
from starlette.responses import Response

from src.activity import project_routes
from src.activity.schemas import InvocationItem
from src.agentauth.bootstrap import BootstrapRefusedError
from src.agentauth.model_identity import AgentModelIdentityMiddleware
from src.budget.config import budget_config
from src.budget.enforcement_service import BudgetEnforcementService
from src.budget.project_budget import project_target
from src.budget.run_binding import RunBinding
from src.products.github_run_scope import resolve_github_run_project
from src.products.models import Product, ProductProjectBinding, ProductSourceBinding, Project, ProjectRun
from src.products.work_scope import ProjectScopeError, bind_run, resolve_project
from src.shared.models.organization import TeamMembership
from src.shared.models.vault import ChannelTenantMap, InstallationRevocation
from src.shared.schemas.auth import TokenContext
from tests.products import test_project_budgets as budget_fixtures

product = budget_fixtures.product
meter = budget_fixtures.meter


@pytest.fixture
async def github(db_session, source_member, product):
    now = datetime.now(UTC)
    connection = ChannelTenantMap(
        id="test-github-connection",
        provider="github",
        provider_scope_id="1234",
        installation_id="5678",
        org_id=source_member.org_id,
        installed_by_user_id=source_member.user_id,
    )
    db_session.add(connection)
    await db_session.flush()
    source = ProductSourceBinding(
        id="test-github-binding",
        tenant_id=source_member.org_id,
        project_id=product["project_id"],
        kind="repository",
        provider="github",
        installation_id=connection.id,
        namespace="1234",
        native_id="9876",
        desired={"display_name": "example/coach"},
        status="healthy",
        observed={
            "native_id": "9876",
            "namespace": "1234",
            "display_name": "example/coach",
            "source_revision": "a" * 40,
            "observed_at": now.isoformat(),
            "stale_after": (now + timedelta(minutes=15)).isoformat(),
        },
    )
    db_session.add(source)
    await db_session.commit()
    binding = RunBinding(
        run_id="github-test-run",
        correlation_id="github-event:verified-event-digest",
        tenant_id=source_member.org_id,
        user_id=source_member.user_id,
        root_human_id=source_member.user_id,
        is_human_rooted=True,
    )
    execution = {
        "tenant_id": {"S": binding.tenant_id},
        "invocation_id": {"S": binding.run_id},
        "repo": {"S": "example/coach"},
        "installation_id": {"N": "5678"},
        "provider_repository_id": {"N": "9876"},
        "status": {"S": "active"},
        "flow_id": {"S": binding.correlation_id},
        "current_attempt": {"N": "1"},
    }
    return SimpleNamespace(connection=connection, source=source, binding=binding, execution=execution, product=product)


async def resolve(db, github, **kwargs):
    return await resolve_github_run_project(db, binding=kwargs.get("binding", github.binding), execution=kwargs.get("execution", github.execution))


@pytest.fixture
def launch(monkeypatch, github, db_session_factory):
    """Actual model middleware, real SQL attribution, mocked existing pod proof."""
    caller = SimpleNamespace(tenant_id=github.binding.tenant_id, invocation_id=github.binding.run_id)
    grant = SimpleNamespace(
        flow_id=github.binding.correlation_id, authority=SimpleNamespace(kind="github_event", human_id=github.binding.root_human_id)
    )
    checked = []

    def authenticate(credential, workload):
        checked.append("authenticate")
        if (credential, workload) != ("test-credential", "test-workload"):
            raise BootstrapRefusedError("invalid proof")
        return None, caller, None, grant

    async def validate(*_):
        checked.append("validate")

    async def checkpoint(**_):
        checked.append("checkpoint")

    def read(pk, sk):
        assert checked[-3:] == ["authenticate", "validate", "checkpoint"]
        assert (pk, sk) == (f"TENANT#{caller.tenant_id}", f"EXEC#{caller.invocation_id}")
        return github.execution

    runtime = SimpleNamespace(authenticate=authenticate, validate_flow=validate, store=SimpleNamespace(_read=read))
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: runtime)
    monkeypatch.setattr("src.orchestration.work_admission.worker_checkpoint", checkpoint)
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: db_session_factory)
    monkeypatch.setattr(budget_config, "budget_check_enabled", True)
    monkeypatch.setattr(budget_config, "budget_run_cap_enabled", False)

    async def call(*, downstream=None, headers=None):
        context = TokenContext(
            user_id="iam-agent:authority-worker",
            agent_registry_id="authority-worker",
            org_id="__platform__",
            team_id="",
            department_id="",
            account_type="service",
            auth_source="iam",
            expires_at=datetime.now(UTC) + timedelta(hours=1),
        )
        sent, reached = [], []
        scope = {
            "type": "http",
            "method": "POST",
            "path": "/v1/messages",
            "state": {"token_context": context},
            "headers": headers
            if headers is not None
            else [(b"x-adp-run-credential", b"test-credential"), (b"x-adp-workload-token", b"test-workload")],
        }

        async def receive():
            return {"type": "http.request", "body": b"{}", "more_body": False}

        async def send(message):
            sent.append(message)

        async def provider(scope, receive, send):
            reached.append(True)
            # Another transaction can already see attribution before metering.
            async with db_session_factory() as db:
                row = await db.get(ProjectRun, (caller.tenant_id, caller.invocation_id))
                if context._project_attribution is not None:
                    assert row is not None and row.project_id == context._project_attribution.project_id
                code = await downstream(context, db) if downstream else 200
            await Response(status_code=code)(scope, receive, send)

        await AgentModelIdentityMiddleware(provider)(scope, receive, send)
        return SimpleNamespace(status=sent[0]["status"], context=context, reached=bool(reached))

    return SimpleNamespace(call=call, runtime=runtime, checked=checked)


async def test_normal_mention_records_event_required_by_product_aws_broker(db_session, github):
    from src.agentauth.grants import AuthorityReference
    from src.auth.product_aws_authority import worker_product_scope

    assert github.binding.session_id is None
    await resolve(db_session, github)
    await db_session.commit()
    # Repeated model requests must preserve the original attribution.
    await resolve(db_session, github)
    await db_session.commit()
    grant = SimpleNamespace(
        tenant_id=github.binding.tenant_id,
        flow_id=github.binding.correlation_id,
        authority=AuthorityReference(
            kind="github_event",
            reference_id=github.binding.correlation_id,
            org_id=github.binding.tenant_id,
            human_id=github.binding.root_human_id,
        ),
    )
    run = await worker_product_scope(db_session, grant=grant, invocation_id=github.binding.run_id)
    assert run.product_id == github.product["product_id"]
    assert run.flow_id is None and run.parent_run_id == github.binding.correlation_id


async def test_normal_mention_enforces_project_cap_and_is_visible_in_product_activity(
    test_client, app, db_session, source_member, github, meter, launch
):
    project_id = github.product["project_id"]
    assert (await test_client.put(f"/v1/projects/{project_id}/budget", json={"budget_usd": "0.10"})).status_code == 200
    decisions = []

    async def metered(context, db):
        service = BudgetEnforcementService(db_session=db, reservations=meter)
        result = await service.check_budget_hierarchy(context, Decimal("0.06"), request_id=f"request-{len(decisions)}")
        decisions.append(result)
        return 200 if result.allowed else 402

    first = await launch.call(downstream=metered)
    assert first.status == 200
    second = await launch.call(downstream=metered)
    assert second.status == 402 and not decisions[-1].allowed
    assert first.context._project_attribution.project_id == project_id
    row = await db_session.get(ProjectRun, (source_member.org_id, github.binding.run_id), populate_existing=True)
    assert (row.owner_user_id, row.project_id, row.flow_id) == (source_member.user_id, project_id, None)
    assert (await meter.snapshot(project_target(source_member.org_id, project_id))).total_usd == Decimal("0.06")
    service = Mock()
    service.get_invocation.return_value = InvocationItem(
        invocation_id=github.binding.run_id,
        invoked_at=datetime.now(UTC).isoformat(),
        status="running",
        persona="developer",
        channel="github",
    )
    app.dependency_overrides[project_routes.get_service] = lambda: service
    url = f"/v1/products/{github.product['product_id']}/projects/{project_id}/agent-invocations"
    response = await test_client.get(url)
    assert response.status_code == 200, response.text
    assert [row["invocation_id"] for row in response.json()["items"]] == [github.binding.run_id]


@pytest.mark.parametrize("stage", ["authentication", "validation", "checkpoint", "commit"])
async def test_failed_native_boundary_or_commit_never_reaches_provider(monkeypatch, launch, db_session_factory, db_session, github, stage):
    if stage == "authentication":
        result = await launch.call(headers=[])
    else:
        if stage == "validation":
            launch.runtime.validate_flow = AsyncMock(side_effect=BootstrapRefusedError("invalid flow"))
        elif stage == "checkpoint":
            monkeypatch.setattr("src.orchestration.work_admission.worker_checkpoint", AsyncMock(side_effect=BootstrapRefusedError("inactive work")))
        else:

            class FailingCommit:
                async def __aenter__(self):
                    self.session = db_session_factory()
                    self.session.commit = AsyncMock(side_effect=SQLAlchemyError("unavailable"))
                    return self.session

                async def __aexit__(self, *_):
                    await self.session.rollback()
                    await self.session.close()

            monkeypatch.setattr("src.shared.database.get_session_factory", lambda: FailingCommit)
        result = await launch.call()
    assert result.status == (503 if stage == "commit" else 403)
    assert not result.reached and result.context._project_attribution is None
    assert await db_session.get(ProjectRun, (github.binding.tenant_id, github.binding.run_id)) is None


@pytest.mark.parametrize(
    "state",
    [
        "unverified",
        "degraded",
        "revoked",
        "unlinked",
        "archived_product",
        "archived_project",
        "disputed",
        "disconnected",
        "revoked_installation",
        "not_member",
        "profiles_off",
    ],
)
async def test_unusable_known_binding_never_falls_back_to_unbound(monkeypatch, db_session, github, source_member, launch, state):
    if state in {"unverified", "degraded", "revoked", "unlinked"}:
        github.source.status = state
        if state == "unlinked":
            github.source.unlinked_at = datetime.now(UTC)
    elif state == "archived_product":
        (await db_session.get(Product, (source_member.org_id, github.product["product_id"]))).archived_at = datetime.now(UTC)
    elif state == "archived_project":
        (await db_session.get(Project, (source_member.org_id, github.product["project_id"]))).archived_at = datetime.now(UTC)
    elif state == "disputed":
        github.connection.ownership_disputed = True
    elif state == "disconnected":
        github.connection.installation_id = None
    elif state == "revoked_installation":
        db_session.add(InstallationRevocation(installation_id="5678", org_id=source_member.org_id, provider_revoked=True))
    elif state == "not_member":
        await db_session.execute(delete(TeamMembership).where(TeamMembership.user_id == source_member.user_id))
    else:
        monkeypatch.setenv("BG_PRODUCT_PROFILE_ENABLED", "false")
    await db_session.commit()
    result = await launch.call()
    assert result.status in {403, 503} and not result.reached
    assert await db_session.get(ProjectRun, (source_member.org_id, github.binding.run_id)) is None


async def test_expired_content_observation_does_not_expire_current_connection(db_session, github):
    github.source.observed = {**github.source.observed, "stale_after": (datetime.now(UTC) - timedelta(days=1)).isoformat()}
    await db_session.commit()
    assert (await resolve(db_session, github)).project_id == github.product["project_id"]


@pytest.mark.parametrize(
    "field,value",
    [
        ("tenant_id", {"S": "foreign"}),
        ("invocation_id", {"S": "other-run"}),
        ("installation_id", {"N": "9999"}),
        ("provider_repository_id", {"N": "invalid"}),
        ("provider_repository_id", None),
        ("provider_repository_id", "9876"),
        ("provider_repository_id", {"N": "0"}),
        ("parent_principal", {"S": "bad-parent"}),
    ],
)
async def test_protected_identity_substitution_is_refused(db_session, github, field, value):
    execution = {**github.execution, field: value}
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, github, execution=execution)


async def test_connection_and_observation_native_identity_must_agree(db_session, github):
    github.source.observed = {**github.source.observed, "namespace": "foreign-account"}
    await db_session.commit()
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, github)


async def test_personal_connection_cannot_be_used_by_another_product_member(db_session, github):
    github.connection.provider_scope_id = "personal:1234:another-person"
    github.connection.installed_by_user_id = "another-person"
    await db_session.commit()
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, github)


async def test_unbound_repo_keeps_existing_budget_path_without_selecting_another_tenants_product(db_session, github, launch):
    github.execution["provider_repository_id"] = {"N": "1111"}
    result = await launch.call()
    assert result.status == 200 and result.context._project_attribution is None
    foreign = replace(github.binding, tenant_id="foreign")
    foreign_execution = {**github.execution, "tenant_id": {"S": "foreign"}, "provider_repository_id": {"N": "9876"}}
    assert await resolve(db_session, github, binding=foreign, execution=foreign_execution) is None


async def test_legacy_missing_id_is_allowed_only_without_repo_bindings_or_with_existing_scope(db_session, github):
    execution = {key: value for key, value in github.execution.items() if key != "provider_repository_id"}
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, github, execution=execution)
    scope = await resolve_project(db_session, tenant_id=github.binding.tenant_id, product_id=github.product["product_id"])
    await bind_run(db_session, scope=scope, run_id=github.binding.run_id, owner_user_id=github.binding.root_human_id)
    assert (await resolve(db_session, github, execution=execution)).project_id == scope.project_id
    await db_session.execute(delete(ProjectRun))
    await db_session.execute(delete(ProductSourceBinding))
    await db_session.commit()
    assert await resolve(db_session, github, execution=execution) is None


async def another_binding(db, github):
    project = Project(id="second-project", tenant_id=github.binding.tenant_id, name="Second", owner_user_id=github.binding.root_human_id)
    db.add(project)
    await db.flush()
    db.add(ProductProjectBinding(tenant_id=github.binding.tenant_id, project_id=project.id, product_id=github.product["product_id"], provenance={}))
    source = ProductSourceBinding(
        id="second-source",
        tenant_id=github.binding.tenant_id,
        project_id=project.id,
        kind="repository",
        provider="github",
        installation_id=github.connection.id,
        namespace="1234",
        native_id="9876",
        status="healthy",
        desired={},
        observed=deepcopy(github.source.observed),
    )
    db.add(source)
    await db.commit()
    return source


async def test_ambiguity_refuses_and_old_tombstone_does_not_hide_one_current_binding(db_session, github):
    source = await another_binding(db_session, github)
    with pytest.raises(ProjectScopeError):
        await resolve(db_session, github)
    source.status, source.unlinked_at = "unlinked", datetime.now(UTC)
    await db_session.commit()
    assert (await resolve(db_session, github)).project_id == github.product["project_id"]


async def test_retry_and_child_cannot_move_to_a_rebound_repository_project(db_session, github):
    original = await resolve(db_session, github)
    await db_session.commit()
    child = replace(github.binding, run_id="child-run")
    child_execution = {**github.execution, "invocation_id": {"S": "child-run"}, "parent_principal": {"S": github.binding.run_id + "#1"}}
    child_scope = await resolve(db_session, github, binding=child, execution=child_execution)
    await db_session.commit()
    child_row = await db_session.get(ProjectRun, (child.tenant_id, child.run_id))
    assert child_scope.project_id == original.project_id and child_row.parent_run_id == github.binding.run_id
    github.source.status, github.source.unlinked_at = "unlinked", datetime.now(UTC)
    await another_binding(db_session, github)
    for binding, execution in [
        (github.binding, github.execution),
        (child, child_execution),
        (replace(child, run_id="later-child"), {**child_execution, "invocation_id": {"S": "later-child"}}),
    ]:
        with pytest.raises(ProjectScopeError):
            await resolve(db_session, github, binding=binding, execution=execution)
        await db_session.rollback()


async def test_explicit_parent_scope_survives_an_unbound_repository(db_session, github):
    scope = await resolve_project(db_session, tenant_id=github.binding.tenant_id, product_id=github.product["product_id"])
    await bind_run(db_session, scope=scope, run_id="parent", owner_user_id=github.binding.root_human_id)
    execution = {**github.execution, "provider_repository_id": {"N": "1111"}, "parent_principal": {"S": "parent#1"}}
    assert (await resolve(db_session, github, execution=execution)).project_id == scope.project_id
