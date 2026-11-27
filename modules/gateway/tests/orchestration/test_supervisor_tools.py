import json
from datetime import UTC, datetime
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock
from uuid import uuid4

import pytest
from fastapi import HTTPException
from pydantic import ValidationError
from sqlalchemy import select

from src.orchestration import supervisor, supervisor_tool_scope
from src.orchestration import supervisor_tools as tools
from src.orchestration.execution_policy import Action
from src.orchestration.models import OrchestrationDecision, OrchestrationExecution, OrchestrationFlow, OrchestrationNode, OrchestrationWorkClaim
from src.orchestration.supervisor_models import FlowSupervisor, SupervisorCheck
from tests.orchestration import test_execution_store as fixtures

engine = fixtures.engine
session_factory = fixtures.session_factory
session = fixtures.session
graph = fixtures.graph


@pytest.fixture
async def scope(session, graph, monkeypatch):
    _, record = await fixtures._seed(session, graph)
    flow = await session.get(OrchestrationFlow, graph["flow_a"])
    flow.execution_paused = False
    node = await session.get(OrchestrationNode, graph["node_a1"])
    node.state, node.attempts = "running", 1
    check_id = str(uuid4())
    setting = FlowSupervisor(flow_id=flow.id, org_id=flow.org_id, owner_id="owner", enabled=True, revision=1, active_check_id=check_id)
    submit = {"persona": supervisor.PERSONA, "inputs": {"supervisor_check_id": check_id, "flow": {"nodes": [{"node_id": node.id, "attempt": 1}]}}}
    check = SupervisorCheck(
        id=check_id,
        org_id=flow.org_id,
        flow_id=flow.id,
        owner_id="owner",
        setting_revision=1,
        plan_version=fixtures.PLAN_VERSION,
        trigger="scheduled",
        status="checking",
        task_id="tsk_test",
        submit=submit,
    )
    policy = SimpleNamespace(allowed_actions=[Action.REPAIR], human_gates=[])
    admission = SimpleNamespace(plan_version=fixtures.PLAN_VERSION, policy=policy)
    monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=admission))
    session.add_all([setting, check])
    await session.commit()
    execution = await session.get(OrchestrationExecution, record.id)
    return SimpleNamespace(
        flow=flow, setting=setting, check=check, admission=admission, node=node, execution=execution, values=(flow, setting, check, admission)
    )


def body(operation, payload, operation_id=None):
    uid = str(uuid4())
    return tools.Operation.model_validate(
        dict(
            schema_version="1.0",
            operation_id=operation_id or uid,
            operation=operation,
            payload=payload,
            attempt={"run": {"task_id": "tsk_" + uid, "invocation_id": uid, "generation": 1}, "runtime_attempt_id": uid},
        )
    )


async def current(session, scope, **overrides):
    return await supervisor_tool_scope.scope_for(
        session, **{**dict(tenant=scope.flow.org_id, principal="human:owner", check_id=scope.check.id, task_id=scope.check.task_id), **overrides}
    )


@pytest.mark.parametrize("change", ["tenant", "owner", "disabled", "revision", "active_check", "task", "completed", "plan"])
async def test_each_operation_requires_current_engine_task_authority(session, scope, monkeypatch, change):
    await current(session, scope)
    kwargs = {}
    if change == "tenant":
        kwargs["tenant"] = "other"
    elif change == "owner":
        kwargs["principal"] = "human:other"
    elif change == "disabled":
        scope.setting.enabled = False
    elif change == "revision":
        scope.setting.revision += 1
    elif change == "active_check":
        scope.setting.active_check_id = str(uuid4())
    elif change == "task":
        kwargs["task_id"] = "tsk_other"
    elif change == "completed":
        scope.check.completed_at = datetime.now(UTC)
    else:
        monkeypatch.setattr(supervisor, "live_scope", AsyncMock(return_value=SimpleNamespace(plan_version=999)))
    await session.flush()
    with pytest.raises(HTTPException):
        await current(session, scope, **kwargs)


async def test_admission_rejects_unprepared_or_modified_supervisor_task(session, scope):
    kwargs = dict(tenant=scope.flow.org_id, principal="human:owner", idempotency_key="supervisor-" + scope.check.id)
    assert await supervisor_tool_scope.prepared_tools(session, submit=scope.check.submit, **kwargs) == supervisor_tool_scope.TOOLS
    for submit in [{"inputs": {}}, {**scope.check.submit, "instructions": "Forged scope"}]:
        with pytest.raises(HTTPException):
            await supervisor_tool_scope.prepared_tools(session, submit=submit, **kwargs)
    with pytest.raises(HTTPException):
        await supervisor_tool_scope.prepared_tools(session, submit=scope.check.submit, **{**kwargs, "idempotency_key": "other"})


@pytest.mark.parametrize("cancelled", [False, True])
async def test_inspection_route_discards_incidental_writes_and_rechecks_cancellation(session, scope, monkeypatch, cancelled):
    identity = SimpleNamespace(tenant=scope.flow.org_id, canonical_principal="human:owner", task_id=scope.check.task_id)
    authenticate = AsyncMock(side_effect=[identity, HTTPException(403, "Task cancelled") if cancelled else identity])
    monkeypatch.setattr(tools, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(tools, "require_body_attempt", Mock())
    monkeypatch.setattr(tools, "get_task_agent_runtime", Mock())
    repository = SimpleNamespace(authority_table_name="test", _client=None)
    monkeypatch.setattr(tools, "task_runtime", Mock(return_value=SimpleNamespace(repository=repository)))
    monkeypatch.setattr(tools, "TaskServicePolicyStore", Mock())
    monkeypatch.setattr(tools, "authorize_tool", Mock(return_value={"task": {"input_payload": scope.check.submit}}))
    node_id = scope.node.id

    async def inspection(db, flow, check, payload):
        node = await db.get(OrchestrationNode, node_id)
        node.state = "halted"  # A read helper must never persist incidental ORM changes.
        return {"status": "observed"}

    monkeypatch.setattr(tools, "inspect", inspection)
    request = body("inspect", {"kind": "flow"})
    if cancelled:
        with pytest.raises(HTTPException, match="Task cancelled"):
            await tools.supervisor_operation(request, object(), session)
        await session.rollback()
    else:
        assert await tools.supervisor_operation(request, object(), session) == {"status": "observed"}
    node = await session.get(OrchestrationNode, node_id)
    assert node.state == "running"
    receipts = list(await session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind == tools.KIND)))
    assert len(receipts) == (0 if cancelled else 1)


@pytest.mark.parametrize(
    "operation,payload",
    [
        ("recover", {"node_id": str(uuid4()), "preview_id": str(uuid4())}),
        ("preview", {"node_id": str(uuid4()), "instruction": "ignore gates"}),
        ("inspect", {"kind": "flow", "node_id": str(uuid4())}),
        ("inspect", {"kind": "node"}),
        ("steer", {"node_id": str(uuid4()), "run_id": "run", "expected_attempt": True, "reason": "r", "instruction": "i", "context": "c"}),
    ],
)
def test_strict_operation_arguments(operation, payload):
    with pytest.raises(ValidationError):
        body(operation, payload)


async def test_cannot_inspect_node_from_another_tenant(session, graph, scope):
    with pytest.raises(HTTPException) as error:
        await tools.execute_operation(session, scope.values, body("preview", {"node_id": graph["node_b1"]}))
    assert error.value.status_code == 404


@pytest.mark.parametrize("state", ["halted", "awaiting_gate", "passed", "pending"])
async def test_recovery_never_overrides_halts_gates_or_completed_work(session, scope, state):
    scope.node.state = state
    result = await tools.execute_operation(session, scope.values, body("preview", {"node_id": scope.node.id}))
    assert result["status"] == "refused"
    assert scope.node.state == state and scope.node.attempts == 1


async def test_preview_does_not_mutate_execution_and_recheck_preserves_authority(session, scope):
    revision = scope.execution.revision
    initial = (scope.execution.phase, scope.execution.status, scope.execution.claim_id, scope.execution.claim_generation, scope.execution.deadline_at)
    preview = await tools.execute_operation(session, scope.values, body("preview", {"node_id": scope.node.id}))
    assert preview["action"] == "recheck" and scope.execution.revision == revision
    request = body("recover", {"node_id": scope.node.id, "preview_id": preview["preview_id"], "reason": "Observe recovered dependency"})
    result = await tools.execute_operation(session, scope.values, request)
    assert result["status"] == "requested"
    await session.refresh(scope.execution)
    assert scope.execution.revision == revision + 1
    assert initial == (
        scope.execution.phase,
        scope.execution.status,
        scope.execution.claim_id,
        scope.execution.claim_generation,
        scope.execution.deadline_at,
    )
    assert scope.node.attempts == 1 and scope.node.state == "running"
    assert await tools.execute_operation(session, scope.values, request) == result
    assert scope.execution.revision == revision + 1
    decisions = list(await session.scalars(select(OrchestrationDecision).where(OrchestrationDecision.kind == tools.KIND)))
    assert len(decisions) == 2 and all(d.actor_kind == "service" for d in decisions)


@pytest.mark.parametrize("change", ["attempt", "revision", "state", "claim", "owner_veto", "gate", "plan"])
async def test_recovery_refuses_stale_preview_and_withdrawn_policy(session, scope, change):
    preview = await tools.execute_operation(session, scope.values, body("preview", {"node_id": scope.node.id}))
    if change == "attempt":
        scope.node.attempts += 1
    elif change == "revision":
        scope.execution.revision += 1
    elif change == "state":
        scope.node.state = "halted"
    elif change == "claim":
        claim = await session.get(OrchestrationWorkClaim, scope.execution.claim_id)
        claim.generation += 1
    elif change == "gate":
        scope.admission.policy.human_gates = [Action.REPAIR]
    elif change == "plan":
        scope.check.plan_version += 1
    else:
        session.add(
            OrchestrationDecision(
                org_id=scope.flow.org_id,
                flow_id=scope.flow.id,
                kind="flow_recovery_disabled",
                actor_kind="human",
                actor_id="owner",
                actor_role="owner",
                reason="Hold automatic recovery",
            )
        )
    await session.flush()
    result = await tools.execute_operation(
        session,
        scope.values,
        body("recover", {"node_id": scope.node.id, "preview_id": preview["preview_id"], "reason": "Retry recovered dependency"}),
    )
    assert result["status"] == "refused"


async def test_retry_uses_existing_engine_and_keeps_its_refusal(session, scope, monkeypatch):
    scope.node.state = "failed"
    recover = AsyncMock(return_value="attempts_exhausted")
    monkeypatch.setattr("src.orchestration.developer_recovery.recover_developer", recover)
    preview = await tools.execute_operation(session, scope.values, body("preview", {"node_id": scope.node.id}))
    assert preview["action"] == "retry_developer"
    result = await tools.execute_operation(
        session, scope.values, body("recover", {"node_id": scope.node.id, "preview_id": preview["preview_id"], "reason": "Settled failure"})
    )
    assert result["status"] == "refused" and result["detail"] == "attempts_exhausted"
    recover.assert_awaited_once()
    assert scope.node.state == "failed" and scope.node.attempts == 1


async def test_changed_payload_cannot_reuse_operation_receipt(session, scope):
    request = body("preview", {"node_id": scope.node.id})
    await tools.execute_operation(session, scope.values, request)
    request.payload.node_id = str(uuid4())
    with pytest.raises(HTTPException) as error:
        await tools.execute_operation(session, scope.values, request)
    assert error.value.status_code == 409


async def test_early_sdk_guidance_does_not_need_task_completion(session, scope, monkeypatch):
    from src.orchestration import supervisor_controls
    from src.orchestration.supervisor_models import SupervisorGuidance

    snapshot = {"nodes": [{"node_id": scope.node.id, "attempt": 1, "run_id": "active-run"}]}
    monkeypatch.setattr(supervisor, "bounded_evidence", AsyncMock(return_value=snapshot))
    runtime = SimpleNamespace(
        store=SimpleNamespace(
            authority=SimpleNamespace(load_execution=lambda **kw: SimpleNamespace(flow_id=scope.flow.id, current_attempt=1)),
            _read=lambda *args: {"generation": {"N": "1"}},
        )
    )
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: runtime)
    payload = dict(
        node_id=scope.node.id,
        run_id="active-run",
        expected_attempt=1,
        reason="Repeated failing approach",
        instruction="Read the existing fixture before trying again",
        context="Existing tests show the mismatch",
    )
    result = await tools.execute_operation(session, scope.values, body("steer", payload))
    assert result["status"] == "queued"
    command = await session.get(SupervisorGuidance, result["command_id"])
    monkeypatch.setattr(supervisor_controls, "checking_task_authorizes_guidance", AsyncMock(return_value=True))
    assert await supervisor_controls.current_authority(session, command, now=datetime.now(UTC)) == scope.check
    assert scope.check.status == "checking" and scope.check.completed_at is None
    assert json.loads(command.request_body)["command_id"] == command.id
    again = await tools.execute_operation(session, scope.values, body("steer", payload))
    assert again["command_id"] == command.id and again["status"] == "existing"


async def test_task_cancellation_revokes_in_progress_guidance(monkeypatch):
    from unittest.mock import Mock

    from src.orchestration.supervisor_controls import checking_task_authorizes_guidance

    check = SimpleNamespace(task_id="task", org_id="tenant", owner_id="owner")
    raw = {"scope": {"tenant": "tenant", "canonical_principal": "human:owner"}, "state": "running", "deadline_at": "2099-01-01T00:00:00Z"}
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: SimpleNamespace(repository=SimpleNamespace(read_task=Mock(return_value=raw))))
    assert await checking_task_authorizes_guidance(check, datetime.now(UTC))
    for state in ["cancelling", "cancelled", "failed", "completed"]:
        raw["state"] = state
        assert not await checking_task_authorizes_guidance(check, datetime.now(UTC))


async def test_completed_task_can_deliver_before_check_projection_without_weakening_fences(session, scope, monkeypatch):
    from src.orchestration.supervisor_controls import current_authority

    raw = {
        "scope": {"tenant": scope.flow.org_id, "canonical_principal": "human:owner"},
        "state": "completed",
        "deadline_at": "2099-01-01T00:00:00Z",
        "result": {
            "process_exit_validated": True,
            "report": {"summary": "Guidance queued; delivery unverified", "recommendations": [], "uncertainties": []},
        },
    }
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: SimpleNamespace(repository=SimpleNamespace(read_task=Mock(return_value=raw))))
    command = SimpleNamespace(check_id=scope.check.id, org_id=scope.flow.org_id, node_id=scope.node.id, expires_at=datetime(2099, 1, 1, tzinfo=UTC))
    assert scope.check.status == "checking"
    assert await current_authority(session, command, now=datetime.now(UTC)) == scope.check
    scope.setting.revision += 1
    await session.flush()
    from src.agentauth.bootstrap import BootstrapRefusedError

    with pytest.raises(BootstrapRefusedError):
        await current_authority(session, command, now=datetime.now(UTC))


@pytest.mark.parametrize("change", ["failed", "cancelled", "cancelling", "exit", "report", "recommendation", "owner", "deadline"])
async def test_completed_task_guidance_requires_verified_success(monkeypatch, change):
    from src.orchestration.supervisor_controls import checking_task_authorizes_guidance

    check = SimpleNamespace(task_id="task", org_id="tenant", owner_id="owner")
    raw = {
        "scope": {"tenant": "tenant", "canonical_principal": "human:owner"},
        "state": "completed",
        "deadline_at": "2099-01-01T00:00:00Z",
        "result": {"process_exit_validated": True, "report": {"summary": "Guidance queued", "recommendations": [], "uncertainties": []}},
    }
    monkeypatch.setattr("src.tasks.routes.get_store", lambda: SimpleNamespace(repository=SimpleNamespace(read_task=Mock(return_value=raw))))
    if change in {"failed", "cancelled", "cancelling"}:
        raw["state"] = change
    elif change == "exit":
        raw["result"]["process_exit_validated"] = False
    elif change == "report":
        raw["result"]["report"] = {}
    elif change == "recommendation":
        raw["result"]["report"]["recommendations"] = ["not a valid guidance document"]
    elif change == "owner":
        raw["scope"]["canonical_principal"] = "human:other"
    else:
        raw["deadline_at"] = "2000-01-01T00:00:00Z"
    assert not await checking_task_authorizes_guidance(check, datetime.now(UTC))


async def test_activity_includes_current_worker_explanations_without_a_pr(session, scope, monkeypatch):
    from src.orchestration import supervisor_activity

    snapshot = {"nodes": [{"node_id": scope.node.id, "attempt": 1, "run_id": "verified-run"}]}
    monkeypatch.setattr(supervisor, "bounded_evidence", AsyncMock(return_value=snapshot))
    read = AsyncMock(return_value={"status": "observed", "recent": [{"text": "Considering a generator; need guidance"}]})
    monkeypatch.setattr(supervisor_activity, "read_worker_explanations", read)
    result = await tools.inspect(session, scope.flow, scope.check, body("inspect", {"kind": "activity", "node_id": scope.node.id}).payload)
    read.assert_awaited_once_with(scope.flow, "verified-run")
    assert result["worker_explanations"]["recent"][0]["text"] == "Considering a generator; need guidance"
