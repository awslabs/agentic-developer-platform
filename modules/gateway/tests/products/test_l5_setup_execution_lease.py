"""Real journal writes survive Task termination without adopting another lease."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException
from l5_services.models.base import Base as L5Base
from l5_services.models.setup_draft import SetupDraft

from src import l5_setup_task_execution as execution


@pytest.fixture
async def lease_draft(db_session, test_engine):
    async with test_engine.begin() as connection:
        await connection.run_sync(L5Base.metadata.create_all)
    context = {
        "product_id": "p",
        "project_id": "j",
        "discovery": {"version": 2},
        "current_values": {},
        "execution": {"mode": "configure_and_test", "expires_at": (datetime.now(UTC) + timedelta(hours=1)).isoformat()},
    }
    draft = SetupDraft(
        tenant_id="tenant",
        draft_id="draft",
        product_id="p",
        project_id="j",
        owner_id="owner",
        service_id="devops",
        capability="investigation",
        revision=1,
        values={},
        selection={},
        task={
            "request": {"persona": "agent-task-gpt-l5-service-setup", "inputs": {"l5_setup": context}},
            "execution": {"phase": "configuring", "effects": {}},
        },
    )
    db_session.add(draft)
    await db_session.commit()
    return draft, context


@pytest.mark.parametrize("outcome", ["success", "stopped", "uncommitted", "native_gate", "expired"])
async def test_handler_releases_only_committed_journal_after_task_stop(db_session, lease_draft, monkeypatch, outcome):
    draft, context = lease_draft
    identity = SimpleNamespace(tenant="tenant", canonical_principal="human:owner")
    active = True
    advances = []
    if outcome == "expired":
        task = deepcopy(draft.task)
        task["execution"]["lease"] = {"id": "prior-request", "expires_at": (datetime.now(UTC) - timedelta(minutes=1)).isoformat()}
        draft.task = task
        await db_session.commit()

    async def authenticate(request):
        if not active:
            raise HTTPException(404, "Task stopped")
        return identity

    async def scope(*args, **kwargs):
        await db_session.refresh(draft)
        return SimpleNamespace(db=db_session, draft=draft, context=context)

    async def advance(scope, backend, journal):
        nonlocal active
        advances.append(True)
        if outcome == "native_gate":
            raise HTTPException(409, detail={"code": "budget_exceeded"})
        journal["effects"] = {"configuration": {"revision": 2}}
        await execution.persist(scope, journal, commit=outcome != "uncommitted")
        if outcome in {"stopped", "uncommitted"}:
            active = False
            raise HTTPException(409, detail={"code": "authority_changed"})
        return journal

    monkeypatch.setattr(execution, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(execution, "require_body_attempt", Mock())
    monkeypatch.setattr(execution, "get_task_agent_runtime", lambda: None)
    monkeypatch.setattr(execution, "task_runtime", lambda _: SimpleNamespace(repository=SimpleNamespace(authority_table_name="table", _client=None)))
    monkeypatch.setattr(execution, "TaskServicePolicyStore", lambda **kwargs: None)
    monkeypatch.setattr(execution, "authorize_tool", lambda *args: {"task": {"input_payload": draft.task["request"]}})
    monkeypatch.setattr(execution, "prepared_scope", scope)
    monkeypatch.setattr(execution, "SetupExecutionBackend", lambda *args: SimpleNamespace(require_setup_owner=AsyncMock()))
    monkeypatch.setattr(execution, "advance", advance)
    body = SimpleNamespace(attempt=None, payload=SimpleNamespace(action="advance"))
    if outcome == "expired":
        with pytest.raises(HTTPException) as error:
            await execution.execute_setup(body, None, db_session)
        assert error.value.detail["code"] == "setup_execution_outcome_unconfirmed"
        await db_session.refresh(draft)
        assert draft.task == task and advances == []
        return
    if outcome in {"stopped", "uncommitted"}:
        with pytest.raises(HTTPException) as error:
            await execution.execute_setup(body, None, db_session)
        assert error.value.status_code == 404
    else:
        result = await execution.execute_setup(body, None, db_session)
        assert "lease" not in result["evidence"][0]["value"]
    await db_session.refresh(draft)
    assert "lease" not in draft.task["execution"]
    assert draft.task["execution"]["effects"] == ({} if outcome in {"uncommitted", "native_gate"} else {"configuration": {"revision": 2}})
    if outcome == "native_gate":
        assert draft.task["execution"]["error"] == {"code": "budget_exceeded", "retryable": False}


@pytest.mark.parametrize("change", ["lease", "request", "missing"])
async def test_cleanup_never_adopts_another_execution(db_session, lease_draft, change):
    draft, _ = lease_draft
    original_request = deepcopy(draft.task["request"])
    saved = deepcopy(draft.task)
    saved["execution"]["lease"] = {"id": "original"}
    if change == "lease":
        saved["execution"]["lease"] = {"id": "replacement"}
    elif change == "request":
        saved["request"]["replacement"] = True
    else:
        saved["execution"].pop("lease")
    draft.task = saved
    await db_session.commit()
    assert not await execution.release_execution_lease(db_session, tenant="tenant", draft_id="draft", request=original_request, lease_id="original")
    await db_session.refresh(draft)
    assert draft.task == saved


@pytest.mark.parametrize("action", ["plan", "advance", "status", "stop"])
@pytest.mark.parametrize("change", [None, "phase", "pending", "error", "stopped", "lease", "document"])
async def test_report_continuation_is_read_only_even_if_journal_changes(db_session, lease_draft, monkeypatch, action, change):
    draft, context = lease_draft
    document = {"values": {"resource_arn": "workload"}}
    context["continuation"] = {"phase": "ready", "document": document}
    saved = deepcopy(draft.task)
    saved["execution"] = {"phase": "ready", "plan": {"document": deepcopy(document)}, "effects": {"test": "completed"}}
    if change == "phase":
        saved["execution"]["phase"] = "testing"
    elif change == "document":
        saved["execution"]["plan"]["document"] = {}
    elif change:
        saved["execution"][change] = True
    draft.task = saved
    await db_session.commit()
    identity = SimpleNamespace(tenant="tenant", canonical_principal="human:owner")

    async def scope(*args, **kwargs):
        await db_session.refresh(draft)
        return SimpleNamespace(db=db_session, draft=draft, context=context)

    monkeypatch.setattr(execution, "authenticate_task_attempt", AsyncMock(return_value=identity))
    monkeypatch.setattr(execution, "require_body_attempt", Mock())
    monkeypatch.setattr(execution, "get_task_agent_runtime", lambda: None)
    monkeypatch.setattr(execution, "task_runtime", lambda _: SimpleNamespace(repository=SimpleNamespace(authority_table_name="table", _client=None)))
    monkeypatch.setattr(execution, "TaskServicePolicyStore", lambda **kwargs: None)
    monkeypatch.setattr(execution, "authorize_tool", lambda *args: {"task": {"input_payload": draft.task["request"]}})
    monkeypatch.setattr(execution, "prepared_scope", scope)
    monkeypatch.setattr(execution, "SetupExecutionBackend", lambda *args: SimpleNamespace(require_setup_owner=AsyncMock()))
    mutations = {
        name: AsyncMock(side_effect=AssertionError("Report continuation must not mutate or invoke providers"))
        for name in ("plan", "advance", "persist", "release_execution_lease")
    }
    for name, mock in mutations.items():
        monkeypatch.setattr(execution, name, mock)
    body = SimpleNamespace(attempt=None, payload=SimpleNamespace(action=action, document=document))
    if change:
        with pytest.raises(HTTPException) as error:
            await execution.execute_setup(body, None, db_session)
        assert error.value.detail["code"] == "setup_completed_result_changed"
    else:
        result = await execution.execute_setup(body, None, db_session)
        assert result["evidence"][0]["value"] == saved["execution"]
    await db_session.refresh(draft)
    assert draft.task == saved
    for mock in mutations.values():
        mock.assert_not_awaited()
