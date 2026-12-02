"""Withdrawal and budget recovery must survive independent external systems."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from src.agentauth.bootstrap import BootstrapRefusedError
from src.orchestration import supervisor, supervisor_budget, supervisor_controls
from src.orchestration.models import OrchestrationNode
from src.orchestration.supervisor_models import FlowSupervisor, SupervisorCheck, SupervisorGuidance
from tests.orchestration import test_controls as fixtures

session = fixtures.session


async def seeded(session):
    flow = await fixtures.seed_flow(session)
    flow.execution_paused = False
    setting = FlowSupervisor(flow_id=flow.id, org_id=flow.org_id, owner_id="human-1", enabled=True, revision=1)
    node = OrchestrationNode(
        org_id=flow.org_id, flow_id=flow.id, epic_ref="E", wave_ref="W", node_ref="N", kind="story", title="Story", state="running", attempts=1
    )
    session.add_all([setting, node])
    await session.flush()
    check = SupervisorCheck(
        id="check",
        org_id=flow.org_id,
        flow_id=flow.id,
        owner_id="human-1",
        setting_revision=1,
        plan_version=1,
        trigger="scheduled",
        status="completed",
        completed_at=datetime.now(UTC),
        submit={"inputs": {"flow": {"nodes": [{"node_id": node.id, "attempt": 1}]}}},
    )
    command = SupervisorGuidance(
        id="command",
        org_id=flow.org_id,
        check_id=check.id,
        node_id=node.id,
        run_id="run",
        generation=1,
        reason="Repeated test failure",
        instruction="Read the fixture",
        context="Tests pending",
        request_body="{}",
        grant_ref="opaque",
        expires_at=datetime.now(UTC) + timedelta(minutes=10),
    )
    session.add_all([check, command])
    await session.commit()
    return flow, setting, node, check, command


@pytest.mark.parametrize("change", ["disable", "reenable", "plan", "attempt", "expiry", "terminal", "tenant"])
async def test_guidance_revoked_when_authority_changes(session, monkeypatch, change):
    flow, setting, node, check, command = await seeded(session)
    admission = SimpleNamespace(plan_version=1)

    async def live(*args):
        return admission if setting.enabled else None

    monkeypatch.setattr(supervisor, "current_scope", live)
    assert await supervisor_controls.current_authority(session, command, now=datetime.now(UTC)) == check
    if change == "disable":
        setting.enabled = False
    elif change == "reenable":
        setting.revision = 3
    elif change == "plan":
        admission.plan_version = 2
    elif change == "attempt":
        node.attempts = 2
    elif change == "expiry":
        command.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    elif change == "terminal":
        node.state = "passed"
    else:
        command.org_id = "other-tenant"
    await session.commit()
    with pytest.raises(BootstrapRefusedError):
        await supervisor_controls.current_authority(session, command, now=datetime.now(UTC))


async def test_cost_persists_before_release_and_repairs_lost_ack(session, monkeypatch):
    flow, _, _, check, _ = await seeded(session)
    check.task_id = "task"
    await session.commit()
    task = {"scope": {"tenant": flow.org_id, "canonical_principal": "human:human-1"}, "invocation_id": "invocation", "generation": 1}
    monkeypatch.setattr(
        "src.agentauth.task_admission_routes.get_admission", lambda: SimpleNamespace(repository=SimpleNamespace(read_task=lambda _: task))
    )
    verified = AsyncMock()

    async def settle(repository, identity, *, budget):
        await verified()
        await budget.settle_admission({}, actual_usd=Decimal("0.125"))
        return True

    monkeypatch.setattr("src.agentauth.task_budget_settlement.settle_task_admission", settle)
    monkeypatch.setattr("src.orchestration.policy_admission.load_in_force_policy", AsyncMock(return_value=SimpleNamespace(policy=object())))
    monkeypatch.setattr("src.orchestration.flow_budget.flow_reservation_target", lambda **kwargs: object())
    release = AsyncMock(side_effect=[RuntimeError("lost ack"), None])
    monkeypatch.setattr("src.orchestration.flow_budget.get_flow_reservations", lambda: SimpleNamespace(reconcile=release))
    with pytest.raises(RuntimeError):
        await supervisor_budget.settle_checks(session, flow)
    await session.rollback()
    await session.refresh(check)
    assert check.cost_settled and check.charged_usd == Decimal("0.125")
    assert not check.reservation_released
    assert await supervisor_budget.settled_cost(session, org_id=flow.org_id, flow_slug=flow.slug) == Decimal("0.125")
    assert await supervisor_budget.settled_cost(session, org_id="other", flow_slug=flow.slug) == 0
    await supervisor_budget.settle_checks(session, flow)
    await supervisor_budget.settle_checks(session, flow)
    assert check.reservation_released
    assert release.await_count == 2
    verified.assert_awaited_once()


async def test_unverified_cost_keeps_reservation(session, monkeypatch):
    flow, _, _, check, _ = await seeded(session)
    check.task_id = "task"
    check.report = {"total_usd": 0}
    await session.commit()
    task = {"scope": {"tenant": flow.org_id, "canonical_principal": "human:human-1"}, "invocation_id": "invocation", "generation": 1}
    monkeypatch.setattr(
        "src.agentauth.task_admission_routes.get_admission", lambda: SimpleNamespace(repository=SimpleNamespace(read_task=lambda _: task))
    )
    monkeypatch.setattr("src.agentauth.task_budget_settlement.settle_task_admission", AsyncMock(return_value=False))
    monkeypatch.setattr("src.orchestration.policy_admission.load_in_force_policy", AsyncMock(return_value=SimpleNamespace(policy=object())))
    release = AsyncMock()
    monkeypatch.setattr("src.orchestration.flow_budget.get_flow_reservations", lambda: SimpleNamespace(reconcile=release))
    await supervisor_budget.settle_checks(session, flow)
    assert not check.cost_settled and not check.reservation_released
    release.assert_not_awaited()


@pytest.mark.parametrize("status", ["pending", "uncertain", "queued"])
async def test_unconfirmed_guidance_retries_before_next_paid_check(session, monkeypatch, status):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    flow, setting, _, check, command = await seeded(session)
    setting.next_check_at = datetime.now(UTC) + timedelta(minutes=10)
    check.cost_settled = check.reservation_released = True
    command.status = status
    await session.commit()
    monkeypatch.setenv("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "true")
    monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    monkeypatch.setattr(supervisor_budget, "settle_checks", AsyncMock())
    evidence = AsyncMock()
    delivery = AsyncMock()
    monkeypatch.setattr(supervisor, "bounded_evidence", evidence)
    monkeypatch.setattr(supervisor_controls, "deliver_pending", delivery)
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    await supervisor.run_supervisor_pass(factory)
    delivery.assert_awaited_once_with(factory, flow_id=flow.id, org_id=flow.org_id)
    evidence.assert_not_awaited()


async def test_physical_handoff_consumes_guidance_once(session, monkeypatch):
    from src.agentauth.grants import AgentAction

    flow, _, _, _, command = await seeded(session)
    monkeypatch.setattr(supervisor, "current_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    monkeypatch.setattr("src.shared.database.get_session_factory", lambda: lambda: session)
    runtime = SimpleNamespace(
        store=SimpleNamespace(authority=SimpleNamespace(load_execution=lambda **kwargs: SimpleNamespace(flow_id=flow.id, current_attempt=1)))
    )
    body = SimpleNamespace(command_id=command.id, action=AgentAction.STEER, queued_grant_ref=command.grant_ref)
    target = SimpleNamespace(tenant_id=flow.org_id, invocation_id="run", attempt=1)
    result = await supervisor_controls.deliver_supervisor_guidance(runtime, body, target=target, generation=1, raw=b"{}")
    assert result["allowed"] and result["delivery_consumed"]
    with pytest.raises(BootstrapRefusedError):
        await supervisor_controls.deliver_supervisor_guidance(runtime, body, target=target, generation=1, raw=b"{}")


async def test_definite_admission_refusal_does_not_strand_active_check(session, monkeypatch):
    from src.agentauth.task_admission import TaskAdmissionError

    flow, setting, _, check, _ = await seeded(session)
    check.status, check.completed_at = "admission_pending", None
    setting.active_check_id = check.id
    await session.commit()
    monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    admission = SimpleNamespace(
        admit=AsyncMock(side_effect=TaskAdmissionError("disallowed_persona", 403)), repository=SimpleNamespace(_read_idempotency=lambda key: None)
    )
    monkeypatch.setattr("src.agentauth.task_admission_routes.get_admission", lambda: admission)
    await supervisor.reconcile(session, flow, setting, check, now=datetime.now(UTC))
    assert check.status == "cancelled" and check.completed_at
    assert setting.active_check_id is None
    assert "disallowed_persona" in setting.error
    assert setting.next_check_at > datetime.now(UTC)
    # This retained check predates the higher default. Replaying it must not
    # increase the frozen allowance at admission.
    assert admission.admit.call_args.kwargs["limit_overrides"]["max_usd_per_task"] == 1


@pytest.mark.parametrize("lost_receipt", [False, True])
async def test_expired_model_verification_recovers_the_same_check(session, monkeypatch, lost_receipt):
    from src.agentauth.model_policy import ModelPolicyError
    from src.orchestration.supervisor_routes import view

    monkeypatch.setattr("src.orchestration.supervisor_routes.readiness", AsyncMock(return_value={"status": "ready", "code": None, "message": None}))

    flow, setting, _, check, _ = await seeded(session)
    check.status, check.completed_at = "admission_pending", None
    setting.active_check_id = check.id
    await session.commit()
    monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    reserve = AsyncMock()
    monkeypatch.setattr(supervisor, "reserve_check", reserve)
    receipt = {"task_id": "existing-task"}
    admission = SimpleNamespace(
        admit=AsyncMock(side_effect=[ModelPolicyError("task_model_probe_required"), receipt]),
        repository=SimpleNamespace(_read_idempotency=lambda key: receipt if lost_receipt else None),
    )
    monkeypatch.setattr("src.agentauth.task_admission_routes.get_admission", lambda: admission)
    monkeypatch.setattr(
        "src.tasks.routes.get_store",
        lambda: SimpleNamespace(
            load_task=lambda **kw: SimpleNamespace(
                tenant_id=flow.org_id,
                owner_principal_id="human:human-1",
                is_terminal=False,
            )
        ),
    )
    await supervisor.reconcile(session, flow, setting, check, now=datetime.now(UTC))
    if not lost_receipt:
        assert check.status == "admission_pending" and check.task_id is None
        assert "verification is missing or expired" in setting.error
        assert (await view(session, flow))["status"] == "blocked"
        await supervisor.reconcile(session, flow, setting, check, now=datetime.now(UTC))
        assert admission.admit.call_args_list[0].kwargs == admission.admit.call_args_list[1].kwargs
    assert setting.active_check_id == check.id
    assert check.status == "checking" and check.task_id == "existing-task"
    assert setting.error is None and check.completed_at is None
    assert (await view(session, flow))["status"] == "checking"
    reserve.assert_not_awaited()


async def test_flow_reserves_the_frozen_allowance_and_refuses_missing_headroom(session, monkeypatch):
    flow, _, _, check, _ = await seeded(session)
    check.charged_usd = Decimal("2")
    monkeypatch.setattr("src.orchestration.policy_admission._observed_spend", AsyncMock(return_value=SimpleNamespace(total_usd=Decimal("24"))))
    target = object()
    monkeypatch.setattr("src.orchestration.flow_budget.flow_reservation_target", lambda **kwargs: target)
    reserve = AsyncMock(return_value=SimpleNamespace(admitted=False))
    monkeypatch.setattr("src.orchestration.flow_budget.get_flow_reservations", lambda: SimpleNamespace(reserve=reserve))
    with pytest.raises(ValueError, match="No flow budget headroom"):
        await supervisor.reserve_check(session, flow, SimpleNamespace(policy=object()), check)
    reserve.assert_awaited_once_with("supervisor:" + check.id, Decimal("2"), [target])


async def test_budget_outbox_requires_ack_but_response_callers_keep_best_effort():
    from src.budget.reservations import ReservationStore

    store = ReservationStore(redis_url=None, ttl_seconds=60)
    store._get_client = AsyncMock(side_effect=RuntimeError("Redis unavailable"))
    target = SimpleNamespace()
    await store.reconcile("request", Decimal(0), [target])
    with pytest.raises(RuntimeError, match="Redis unavailable"):
        await store.reconcile("request", Decimal(0), [target], require_ack=True)


async def test_completed_flow_resumes_monitoring_when_new_work_appears(session, monkeypatch):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    flow, setting, node, check, command = await seeded(session)
    check.reservation_released = True
    command.status = "delivered"
    node.state = "passed"
    setting.next_check_at = None
    await session.commit()
    monkeypatch.setenv("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "true")
    prepare = AsyncMock(return_value=None)
    monkeypatch.setattr(supervisor, "prepare", prepare)
    monkeypatch.setattr(supervisor_budget, "settle_checks", AsyncMock())
    monkeypatch.setattr(supervisor_controls, "deliver_pending", AsyncMock())
    factory = async_sessionmaker(session.bind, expire_on_commit=False)
    await supervisor.run_supervisor_pass(factory)
    prepare.assert_not_awaited()
    node.state = "pending"
    await session.commit()
    await supervisor.run_supervisor_pass(factory)
    prepare.assert_awaited_once()


async def test_startup_wait_rechecks_soon_without_a_paid_task(session, monkeypatch):
    from sqlalchemy import func, select

    flow, setting, node, _, _ = await seeded(session)
    monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=1)))
    monkeypatch.setattr(supervisor, "evidence", AsyncMock(return_value={"nodes": [{"node_id": node.id, "run_id": None, "state": "running"}]}))
    now = datetime.now(UTC)
    assert await supervisor.prepare(session, flow, setting, now=now) is None
    assert setting.next_check_at == now + timedelta(seconds=30)
    assert await session.scalar(select(func.count()).select_from(SupervisorCheck)) == 1


@pytest.mark.parametrize(
    "status,expected",
    [
        ("applied", "delivered"),
        ("delivered", "delivered"),
        ("rejected", "rejected"),
        ("cancelled", "cancelled"),
        ("unknown", "unknown"),
        ("pending", "handoff_authorized"),
    ],
)
async def test_reconcile_physical_delivery_without_replaying(session, status, expected):
    from src.activity.control_schemas import CommandAcknowledgement, ControlStateResponse

    _, _, _, _, command = await seeded(session)
    command.status = "handoff_authorized"
    await session.commit()
    at = datetime.now(UTC).isoformat()
    service = SimpleNamespace(
        state_for_agent=AsyncMock(
            return_value=ControlStateResponse(
                run_id="run",
                generation=1,
                available=True,
                state="running",
                commands=[CommandAcknowledgement(command_id=command.id, action="steer", status=status, delivered_at=at, reason="Native outcome")],
            )
        )
    )
    await supervisor_controls.reconcile_delivery(session, service, command)
    assert command.status == expected
    assert (command.delivered_at is not None) == (expected == "delivered")
    service.state_for_agent.assert_awaited_once_with(run_id="run", tenant_id=command.org_id, generation=1)


@pytest.mark.parametrize("initial,expected", [("queued", "superseded"), ("handoff_authorized", "unknown")])
@pytest.mark.parametrize("cause", ["terminal", "generation", "expiry", "missing"])
async def test_unavailable_worker_never_implies_delivery(session, initial, expected, cause):
    from src.activity.control_schemas import ControlStateResponse
    from src.activity.control_service import ControlError

    _, _, _, _, command = await seeded(session)
    command.status = initial
    if cause == "expiry":
        command.expires_at = datetime.now(UTC) - timedelta(seconds=1)
    await session.commit()
    read = AsyncMock(
        return_value=ControlStateResponse(
            run_id="run", generation=2 if cause == "generation" else 1, state="terminal" if cause == "terminal" else "unavailable"
        )
    )
    if cause == "missing":
        read.side_effect = ControlError(404, "run not found")
    await supervisor_controls.reconcile_delivery(session, SimpleNamespace(state_for_agent=read), command)
    assert command.status == expected
    assert command.delivered_at is None


async def test_worker_claim_alone_cannot_confirm_delivery(session):
    from src.activity.control_schemas import CommandAcknowledgement, ControlStateResponse

    _, _, _, _, command = await seeded(session)
    command.status = "queued"
    await session.commit()
    service = SimpleNamespace(
        state_for_agent=AsyncMock(
            return_value=ControlStateResponse(
                run_id="run",
                generation=1,
                state="running",
                commands=[CommandAcknowledgement(command_id=command.id, action="steer", status="applied")],
            )
        )
    )
    await supervisor_controls.reconcile_delivery(session, service, command)
    assert command.status == "queued"
    assert command.delivered_at is None


@pytest.mark.parametrize("status", ["queued", "handoff_authorized"])
async def test_disabled_supervisor_still_reconciles_outstanding_guidance(session, monkeypatch, status):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    flow, setting, _, check, command = await seeded(session)
    setting.enabled = False
    flow.execution_paused = True
    check.reservation_released = True
    command.status = status
    await session.commit()
    monkeypatch.setenv("FEATURE_ORCHESTRATION_ENGINE_ENABLED", "true")
    monkeypatch.setattr(supervisor, "prepare", AsyncMock(return_value=None))
    monkeypatch.setattr(supervisor_budget, "settle_checks", AsyncMock())
    deliver = AsyncMock()
    monkeypatch.setattr(supervisor_controls, "deliver_pending", deliver)
    await supervisor.run_supervisor_pass(async_sessionmaker(session.bind, expire_on_commit=False))
    deliver.assert_awaited_once()
    assert deliver.call_args.kwargs == {"flow_id": flow.id, "org_id": flow.org_id}


@pytest.mark.parametrize("initial", ["queued", "uncertain", "handoff_authorized"])
async def test_delivery_pass_reads_queued_commands_without_resubmitting(session, monkeypatch, initial):
    from sqlalchemy.ext.asyncio import async_sessionmaker

    from src.activity.control_schemas import CommandAcknowledgement, ControlStateResponse

    flow, _, _, _, command = await seeded(session)
    command.status = initial
    await session.commit()
    service = SimpleNamespace(
        state_for_agent=AsyncMock(
            return_value=ControlStateResponse(
                run_id="run",
                generation=1,
                state="running",
                commands=[
                    CommandAcknowledgement(command_id=command.id, action="steer", status="pending"),
                ],
            )
        ),
        command_for_agent=AsyncMock(),
    )
    monkeypatch.setattr("src.activity.control_service.ControlService", lambda **kwargs: service)
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: SimpleNamespace(store=object()))
    await supervisor_controls.deliver_pending(async_sessionmaker(session.bind, expire_on_commit=False), flow_id=flow.id, org_id=flow.org_id)
    service.state_for_agent.assert_awaited_once()
    service.command_for_agent.assert_not_awaited()
    await session.refresh(command)
    assert command.status == ("queued" if initial == "uncertain" else initial)
