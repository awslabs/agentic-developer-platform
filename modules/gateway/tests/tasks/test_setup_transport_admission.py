"""Prepared setup discovers with v4; transport never creates board authority."""

# ruff: noqa: F811
from unittest.mock import AsyncMock

import pytest

from src.agentauth.task_model_input import TASK_MODEL_INPUT_POLICY, TASK_MODEL_INPUT_REQUEST_SHAPE
from src.agentauth.task_responses_contract import TASK_RESPONSES_REQUEST_SHAPE
from src.agentauth.task_responses_tools_contract import TASK_RESPONSES_TOOLS_REQUEST_SHAPE
from tests.tasks.test_board_admission import setup_admission
from tests.tasks.test_dynamo_read_integration import adapter, client, store  # noqa: F401


@pytest.mark.asyncio
@pytest.mark.parametrize("prepared", [False, True])
async def test_setup_selects_qualified_transport_without_board(store, adapter, monkeypatch, prepared):
    admission, caller, submit, model, budget = setup_admission(store, adapter, monkeypatch)
    persona = "agent-task-gpt-l5-service-setup"
    policy = admission.policies.get(tenant_id=caller.tenant_id, canonical_principal_id=caller.principal_id)
    policy["allowed_personas"] = [persona]
    admission.policies.put(
        tenant_id=caller.tenant_id,
        canonical_principal_id=caller.principal_id,
        expected_version=int(policy["version"]),
        updated_by="test",
        policy=policy,
    )
    submit.update(persona=persona, inputs={"l5_setup": {"discovery": {"version": 2}}} if prepared else {}, artifact_ids=[])
    scope = AsyncMock()
    monkeypatch.setattr("src.l5_setup_task_scope.prepared_scope", scope)
    model.return_value["request_shape_version"] = TASK_MODEL_INPUT_REQUEST_SHAPE if prepared else TASK_RESPONSES_REQUEST_SHAPE
    receipt = await admission.admit(caller=caller, submit=submit, idempotency_key="setup", db=None)
    task = store.read_task(receipt["task_id"])
    assert not task.get("task_board")
    assert set(task["tool_grants"]) == ({"l5_setup.inspect"} if prepared else set())
    assert model.call_args.kwargs.get("responses_input_transport", False) is prepared
    assert model.call_args.kwargs.get("responses_tools", False) is prepared
    assert scope.await_count == int(prepared)
    assert store._get_authority("TENANT#tenant-a", task["grant_reference"])["harness"].get("model_input_transport") == (
        TASK_MODEL_INPUT_POLICY if prepared else None
    )
    assert budget.reserve_admission.await_count == 1


@pytest.mark.asyncio
async def test_unboarded_ordinary_profile_keeps_its_existing_transport(store, adapter, monkeypatch):
    admission, caller, submit, model, _ = setup_admission(store, adapter, monkeypatch)
    # Model an ordinary tools-enabled Codex profile without board preparation.
    persona = "agent-task-gpt-architect"
    monkeypatch.setattr("src.agentauth.task_tool_policy.freeze_tools", lambda *args: ("repository.read",))
    policy = admission.policies.get(tenant_id=caller.tenant_id, canonical_principal_id=caller.principal_id)
    policy["allowed_tools"] = ["repository.read"]
    admission.policies.put(
        tenant_id=caller.tenant_id,
        canonical_principal_id=caller.principal_id,
        expected_version=int(policy["version"]),
        updated_by="test",
        policy=policy,
    )
    submit.update(persona=persona, inputs={}, artifact_ids=[])
    model.return_value["request_shape_version"] = TASK_RESPONSES_TOOLS_REQUEST_SHAPE
    receipt = await admission.admit(caller=caller, submit=submit, idempotency_key="ordinary", db=None)
    task = store.read_task(receipt["task_id"])
    assert "responses_input_transport" not in model.call_args.kwargs
    assert "model_input_transport" not in store._get_authority("TENANT#tenant-a", task["grant_reference"])["harness"]
