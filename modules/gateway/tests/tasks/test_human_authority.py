"""Human Tasks have their own live identity and standing authorization."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError
from src.tasks import authz, errors
from src.tasks import human_authority as human

USER = str(uuid.uuid4())
TENANT = str(uuid.uuid4())


@pytest.mark.asyncio
async def test_closing_new_intake_preserves_live_accepted_task_owner_checks(monkeypatch):
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "false")
    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    member = AsyncMock()
    monkeypatch.setattr(human, "require_live_human_membership", member)
    db = object()
    assert await human.require_current_owner(db, tenant=TENANT, principal=human.human_locator(USER)) == ("human", USER)
    member.assert_awaited_once_with(db, user_id=USER, tenant_id=TENANT)
    member.side_effect = BootstrapRefusedError("revoked")
    with pytest.raises(errors.TaskApiError):
        await human.require_current_owner(db, tenant=TENANT, principal=human.human_locator(USER))


@pytest.mark.asyncio
async def test_human_disabled_does_not_consult_service_alias(monkeypatch):
    monkeypatch.delenv("ADP_TASK_API_HUMAN_ENABLED", raising=False)
    service = AsyncMock()
    monkeypatch.setattr(authz.principal_service, "resolve_by_exact_source", service)
    with pytest.raises(errors.TaskApiError):
        await authz.resolve_caller(SimpleNamespace(account_type="human"), frozenset({"adp-tasks/submit"}), object())
    service.assert_not_called()


@pytest.mark.asyncio
async def test_human_scope_comes_from_current_policy_and_revocation_denies(monkeypatch):
    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    membership = AsyncMock(return_value=SimpleNamespace(user_id=USER, tenant_id=TENANT))
    monkeypatch.setattr(human, "authorize_human_session", membership)
    policy = Mock(return_value={"status": "active", "task_scopes": ["read"]})
    monkeypatch.setattr(human, "TaskServicePolicyStore", lambda: SimpleNamespace(get=policy))
    context = SimpleNamespace(account_type="human")
    caller = await authz.resolve_caller(context, frozenset({"adp-tasks/submit"}), object())
    assert caller.principal_id == "human:" + USER and caller.tenant_id == TENANT
    assert caller.scopes == frozenset({"adp-tasks/read"})
    with pytest.raises(errors.TaskApiError):
        caller.require("adp-tasks/submit")
    policy.return_value = {"status": "disabled", "task_scopes": ["read"]}
    with pytest.raises(errors.TaskApiError):
        await authz.resolve_caller(context, frozenset(), object())
    policy.return_value = {"status": "active", "task_scopes": ["read"]}
    membership.side_effect = BootstrapRefusedError("removed")
    with pytest.raises(errors.TaskApiError):
        await authz.resolve_caller(context, frozenset(), object())


@pytest.mark.asyncio
async def test_model_owner_retains_human_identity_and_current_membership(monkeypatch):
    from datetime import UTC, datetime

    from src.agentauth import task_model_binding as model
    from src.agentauth.model_policy import ModelPolicyError

    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    member = AsyncMock()
    monkeypatch.setattr(human, "require_live_human_membership", member)
    resolve = AsyncMock(return_value=SimpleNamespace(principal_status=None, service_policy_unavailable_reason=None))
    monkeypatch.setattr(model, "_resolve_active_allowlist_policy", resolve)
    db = SimpleNamespace(scalar=AsyncMock(return_value=None))
    with pytest.raises(ModelPolicyError, match="task_model_selection_missing"):
        await model.resolve_task_model(
            db, tenant=TENANT, principal=human.human_locator(USER), deadline=datetime.now(UTC), expected_policy_version="1"
        )
    assert resolve.call_args.kwargs["principal_kind"] == "human"
    assert resolve.call_args.kwargs["principal_id"] == USER
    member.assert_awaited_once_with(db, user_id=USER, tenant_id=TENANT)
    member.side_effect = BootstrapRefusedError("removed")
    with pytest.raises(errors.TaskApiError):
        await human.require_current_owner(db, tenant=TENANT, principal=human.human_locator(USER))


@pytest.mark.asyncio
async def test_signed_selected_tenant_wins_over_login_org_and_revocation_denies(monkeypatch):
    from datetime import UTC, datetime, timedelta

    from src.auth import tenant_context
    from src.shared.schemas.auth import TokenContext

    selected = str(uuid.uuid4())
    user = SimpleNamespace(id=USER)
    members = {TENANT: (user, SimpleNamespace(id="member-a")), selected: (user, SimpleNamespace(id="member-b"))}
    monkeypatch.setattr(
        tenant_context,
        "get_settings",
        lambda: SimpleNamespace(token_secret_key="tenant-test-secret-key-with-enough-length", cognito_user_pool_id="pool"),
    )
    monkeypatch.setattr(tenant_context, "memberships_for_login", AsyncMock(side_effect=lambda *a, **k: (None, members)))
    monkeypatch.setattr(tenant_context, "primary_team_for_workspace", AsyncMock(return_value=None))
    context = TokenContext(
        user_id=USER,
        org_id=TENANT,
        team_id="",
        department_id="",
        account_type="human",
        auth_source="jwt",
        expires_at=datetime.now(UTC) + timedelta(hours=1),
    )
    lease = await tenant_context.issue_context(object(), context, selected)
    context._task_tenant_lease = lease["context_token"]
    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    session = AsyncMock(side_effect=lambda ctx, db: SimpleNamespace(user_id=USER, tenant_id=ctx.org_id))
    monkeypatch.setattr(human, "authorize_human_session", session)
    policy = Mock(return_value={"status": "active", "task_scopes": ["read"]})
    monkeypatch.setattr(human, "TaskServicePolicyStore", lambda: SimpleNamespace(get=policy))
    caller = await authz.resolve_caller(context, frozenset(), object())
    assert caller.tenant_id == selected
    assert policy.call_args.kwargs["tenant_id"] == selected
    assert context.org_id == selected
    assert context.attributed_org_id == selected
    assert context.expires_at <= lease["expires_at"]
    assert context._task_tenant_lease is None
    context._task_tenant_lease = lease["context_token"]
    del members[selected]
    with pytest.raises(errors.TaskApiError):
        await authz.resolve_caller(context, frozenset(), object())


@pytest.mark.asyncio
async def test_human_budget_preflight_uses_actual_owner_and_no_new_ledger():
    from decimal import Decimal

    enforcement = SimpleNamespace(
        prepare_enforcement_context=AsyncMock(return_value=None),
        check_budget_hierarchy=AsyncMock(return_value=SimpleNamespace(allowed=False)),
    )
    context = SimpleNamespace(user_id=USER, org_id=TENANT)
    with pytest.raises(errors.TaskApiError) as refused:
        await human.require_admission_headroom(context, "0.25", enforcement=enforcement)
    assert refused.value.status == 402 and refused.value.code == "budget_exceeded"
    enforcement.prepare_enforcement_context.assert_awaited_once_with(context, None)
    enforcement.check_budget_hierarchy.assert_awaited_once_with(context, Decimal("0.25"), request_id=None, reserve=False)


async def test_human_preflight_honors_live_off_without_reservations_or_observations(db_session):
    from src.budget.enforcement_service import BudgetEnforcementService
    from src.budget.enforcement_settings import BudgetEnforcementSetting
    from src.budget.reservations import ReservationStore
    from src.shared.models.budget import BudgetConfig
    from tests.budget.test_budget_overshoot import _context

    control = BudgetEnforcementSetting(scope_key="global", enabled=False, revision=1, updated_by="operator")
    db_session.add(control)
    db_session.add(BudgetConfig(org_id=TENANT, entity_type="user", entity_id=USER, period_type="daily", budget_amount_usd=0, enforcement_mode="hard"))
    await db_session.commit()
    enforcement = BudgetEnforcementService(db_session=db_session)
    ledger = Mock(spec=ReservationStore)
    enforcement._reservations = ledger
    context = _context(user_id=USER, org_id=TENANT)
    await human.require_admission_headroom(context, "0.25", enforcement=enforcement)
    assert not context._budget_enforcement_enabled
    ledger.reserve.assert_not_called()
    ledger.observe.assert_not_called()
    control.enabled = True
    await db_session.commit()
    with pytest.raises(errors.TaskApiError) as refused:
        await human.require_admission_headroom(context, "0.25", enforcement=enforcement)
    assert refused.value.code == "budget_exceeded"
    assert context._budget_enforcement_enabled
    ledger.reserve.assert_not_called()
    ledger.observe.assert_not_called()


async def test_human_preflight_fails_closed_when_live_posture_is_unavailable():
    enforcement = SimpleNamespace(
        prepare_enforcement_context=AsyncMock(return_value=SimpleNamespace(allowed=False)),
        check_budget_hierarchy=AsyncMock(),
    )
    with pytest.raises(errors.TaskApiError) as refused:
        await human.require_admission_headroom(SimpleNamespace(), "0.25", enforcement=enforcement)
    assert refused.value.code == "budget_exceeded"
    enforcement.check_budget_hierarchy.assert_not_awaited()


@pytest.mark.asyncio
async def test_human_budget_refusal_precedes_task_acceptance(monkeypatch):
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    from src.agentauth.task_admission import TaskAdmission

    repository = SimpleNamespace(_read_idempotency=Mock(return_value=None), accept=Mock())
    policy = {
        "status": "active",
        "task_scopes": ["submit"],
        "allowed_personas": ["agent-task-investigator"],
        "allowed_tools": [],
        "model_policy_version": "1",
        "limits": {"max_duration_minutes": 10, "max_usd_per_task": 0.1},
    }
    policies = SimpleNamespace(get=Mock(return_value=policy))
    budget = SimpleNamespace(reserve_admission=AsyncMock())
    model = AsyncMock(return_value=({}, SimpleNamespace(context=object()), object()))
    monkeypatch.setattr(human, "require_admission_headroom", AsyncMock(side_effect=errors.TaskApiError(402, "budget_exceeded", "exhausted")))
    admission = TaskAdmission(repository, policies=policies, budget=budget, model_resolver=model)
    caller = authz.Caller("human:" + USER, TENANT, frozenset({"adp-tasks/submit"}))
    with pytest.raises(errors.TaskApiError) as refused:
        await admission.admit(
            caller=caller,
            submit={"schema_version": "1.0", "persona": "agent-task-investigator", "instructions": "inspect"},
            idempotency_key="one",
            db=object(),
        )
    assert refused.value.status == 402
    repository.accept.assert_not_called()
    budget.reserve_admission.assert_not_called()
    assert model.call_args.kwargs["include_context"] is True


@pytest.mark.asyncio
async def test_selected_tenant_model_and_budget_context_use_current_membership(db_session, monkeypatch):
    from datetime import UTC, datetime

    from src.agentauth.model_policy import _resolve_active_allowlist_policy
    from src.proxy import model_resolver
    from src.shared.models.onboarding import TenantMembership
    from src.shared.models.organization import Team, TeamMembership, User

    secondary = str(uuid.uuid4())
    db_session.add(
        User(id=USER, org_id=TENANT, team_id="primary-team", email="task@example.test", cognito_sub="task-sub", user_kind="human", is_shadow=False)
    )
    db_session.add_all(
        [
            Team(id="primary-team", org_id=TENANT, department_id="primary-dept", name="Primary"),
            Team(id="secondary-team", org_id=secondary, department_id="secondary-dept", name="Secondary"),
        ]
    )
    member = TenantMembership(user_id=USER, tenant_id=secondary, role="member", is_active=True)
    db_session.add(member)
    db_session.add(TeamMembership(user_id=USER, team_id="secondary-team", org_id=secondary, is_primary=True))
    await db_session.commit()
    resolver = SimpleNamespace(get_configured_allowed_models=Mock(return_value=(["*"], "test")))
    monkeypatch.setattr(model_resolver, "production_model_resolver", lambda settings: resolver)
    monkeypatch.setenv("ADP_TASK_API_HUMAN_ENABLED", "true")
    await human.require_current_owner(db_session, tenant=secondary, principal=human.human_locator(USER))
    policy = await _resolve_active_allowlist_policy(
        db_session, tenant_id=secondary, principal_kind="human", principal_id=USER, expires_at=datetime.now(UTC), settings=object()
    )
    assert policy.routing_user_id == USER
    assert (policy.context.user_id, policy.context.org_id, policy.context.team_id, policy.context.department_id) == (
        USER,
        secondary,
        "secondary-team",
        "secondary-dept",
    )
    enforcement = SimpleNamespace(
        prepare_enforcement_context=AsyncMock(return_value=None),
        check_budget_hierarchy=AsyncMock(return_value=SimpleNamespace(allowed=True)),
    )
    await human.require_admission_headroom(policy.context, "0.1", enforcement=enforcement)
    assert enforcement.check_budget_hierarchy.call_args.args[0].org_id == secondary
    member.is_active = False
    await db_session.commit()
    await human.require_current_owner(db_session, tenant=secondary, principal=human.human_locator(USER))
    member.revoked_at = datetime.now(UTC)
    await db_session.commit()
    with pytest.raises(errors.TaskApiError):
        await human.require_current_owner(db_session, tenant=secondary, principal=human.human_locator(USER))
