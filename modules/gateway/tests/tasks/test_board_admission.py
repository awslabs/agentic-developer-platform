"""Real admission/storage with fixed model-readiness and no paid calls."""

# ruff: noqa: F811
import hashlib
from datetime import timedelta
from unittest.mock import AsyncMock

import pytest

from src.agentauth.task_admission import TaskAdmission, TaskAdmissionError
from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE
from src.agentauth.task_service_policy import TaskServicePolicyStore
from src.tasks.authz import Caller
from src.tasks.board_tools import TASK_BOARD_TOOLS
from src.tasks.events import format_timestamp
from src.tasks.read_store import ArtifactRecord
from src.tasks.records import canonical_json
from tests.tasks.test_board import ARTIFACT, definition
from tests.tasks.test_dynamo_read_integration import adapter, client, store  # noqa: F401
from tests.tasks.test_store import NOW, _request


def setup_admission(store, adapter, monkeypatch, *, turn_limit=20, board_content=None):
    monkeypatch.setenv("ADP_TASK_API_ADMISSION_ENABLED", "true")
    persona = "agent-task-gpt-architect"
    store._client.delete_item(TableName=store.authority_table_name, Key={"pk": {"S": "TENANT#tenant-a"}, "sk": {"S": "TASK_POLICY#svc-principal-1"}})
    policies = TaskServicePolicyStore(table_name=store.authority_table_name, client=store._client, clock=lambda: NOW)
    policies.put(
        tenant_id="tenant-a",
        canonical_principal_id="svc-principal-1",
        expected_version=0,
        updated_by="test",
        policy={
            "status": "active",
            "allowed_personas": [persona],
            "task_scopes": ["submit"],
            "model_policy_version": "1",
            "limits": {"max_duration_minutes": 30, "max_turns": turn_limit, "max_output_tokens_per_turn": 4096, "max_usd_per_task": 1},
        },
    )
    content = canonical_json(definition()) if board_content is None else board_content
    record = ArtifactRecord(
        artifact_id=ARTIFACT,
        version=1,
        tenant_id="tenant-a",
        owner_principal_id="svc-principal-1",
        content_type="application/json",
        content_sha256=hashlib.sha256(content).hexdigest(),
        content_length=len(content),
        created_at=format_timestamp(NOW),
        expires_at=format_timestamp(NOW + timedelta(hours=24)),
    )
    adapter.put_artifact(record=record, content=content)
    pointer = {"artifact_id": ARTIFACT, "version": 1, "content_sha256": record.content_sha256}
    submit = {
        "schema_version": "1.0",
        "persona": persona,
        "instructions": "Process the work plan",
        "inputs": {"task_board": pointer},
        "artifact_ids": [ARTIFACT],
    }
    model = AsyncMock(
        return_value={**_request().model_binding, "transport": "openai_responses", "request_shape_version": TASK_MODEL_INPUT_REQUEST_SHAPE}
    )
    budget = AsyncMock()
    budget.reserve_admission.return_value = {"reservation_id": "fixture", "status": "reserved", "amount_usd": "1"}
    monkeypatch.setenv("ADP_CODEX_PERSONA_CATALOG_FILE", "src/agentauth/codex-task-catalogue.json")
    admission = TaskAdmission(store, policies=policies, budget=budget, model_resolver=model, clock=lambda: NOW, artifacts=adapter)
    caller = Caller(tenant_id="tenant-a", principal_id="svc-principal-1", scopes=frozenset({"adp-tasks/submit"}))
    return admission, caller, submit, model, budget


@pytest.mark.asyncio
async def test_admission_freezes_own_board_tools_and_reference_then_replays_without_new_reservation(store, adapter, monkeypatch):
    admission, caller, submit, model, budget = setup_admission(store, adapter, monkeypatch)
    receipt = await admission.admit(caller=caller, submit=submit, idempotency_key="board", db=None)
    again = await admission.admit(caller=caller, submit=submit, idempotency_key="board", db=None)
    assert receipt["task_id"] == again["task_id"]
    assert again["idempotent_replay"] is True
    task = store.read_task(receipt["task_id"])
    assert set(task["tool_grants"]) == TASK_BOARD_TOOLS
    assert task["task_board"]["artifact_id"] == ARTIFACT
    assert task["task_board"]["revision"] == 1
    assert model.call_args.kwargs["responses_input_transport"] is True
    assert model.call_args.kwargs["responses_tools"] is True
    assert budget.reserve_admission.await_count == 1
    assert model.await_count == 1
    assert adapter.load_artifact(artifact_id=ARTIFACT).task_id == receipt["task_id"]


@pytest.mark.asyncio
async def test_invalid_board_fails_before_model_qualification_or_budget_reservation(store, adapter, monkeypatch):
    admission, caller, submit, model, budget = setup_admission(store, adapter, monkeypatch, board_content=b'{"instructions":"invent authority"}')
    with pytest.raises(TaskAdmissionError) as error:
        await admission.admit(caller=caller, submit=submit, idempotency_key="invalid", db=None)
    assert error.value.code == "invalid_request"
    model.assert_not_awaited()
    budget.reserve_admission.assert_not_awaited()
    assert adapter.load_artifact(artifact_id=ARTIFACT).task_id is None


@pytest.mark.asyncio
async def test_missing_json_selection_is_rejected_before_admission(store, adapter, monkeypatch):
    from tests.tasks.test_board import OTHER

    data = b'{"records":[]}'
    digest = hashlib.sha256(data).hexdigest()
    value = definition()
    value["items"][0]["input_refs"] = [{"artifact_id": OTHER, "content_sha256": digest, "pointer": "/records/0"}]
    admission, caller, submit, model, budget = setup_admission(store, adapter, monkeypatch, board_content=canonical_json(value))
    adapter.put_artifact(
        record=ArtifactRecord(
            artifact_id=OTHER,
            version=1,
            tenant_id=caller.tenant_id,
            owner_principal_id=caller.principal_id,
            content_type="application/json",
            content_sha256=digest,
            content_length=len(data),
            created_at=format_timestamp(NOW),
            expires_at=format_timestamp(NOW + timedelta(hours=24)),
        ),
        content=data,
    )
    submit["artifact_ids"].append(OTHER)
    with pytest.raises(TaskAdmissionError) as error:
        await admission.admit(caller=caller, submit=submit, idempotency_key="missing-selection", db=None)
    assert error.value.code == "invalid_request"
    model.assert_not_awaited()
    budget.reserve_admission.assert_not_awaited()


@pytest.mark.asyncio
async def test_board_rejects_policy_below_minimum_without_spend_or_partial_acceptance(store, adapter, monkeypatch):
    admission, caller, submit, _, budget = setup_admission(store, adapter, monkeypatch, turn_limit=4)
    with pytest.raises(TaskAdmissionError) as error:
        await admission.admit(caller=caller, submit=submit, idempotency_key="capacity", db=None)
    assert error.value.code == "prerequisite_unavailable"
    budget.reserve_admission.assert_not_awaited()
    assert adapter.load_artifact(artifact_id=ARTIFACT).task_id is None


@pytest.mark.asyncio
async def test_authenticated_board_http_batch_is_visible_in_snapshot_and_events(store, adapter, monkeypatch):
    import uuid
    from types import SimpleNamespace

    from fastapi import FastAPI
    from httpx import ASGITransport, AsyncClient

    from src.agentauth import task_runtime_routes, task_tool_routes
    from src.agentauth.routes import require_agent_transport
    from src.tasks import http, internal_artifacts, snapshot
    from tests.tasks.test_store import _bind_attempt

    admission, caller, submit, _, _ = setup_admission(store, adapter, monkeypatch)
    receipt = await admission.admit(caller=caller, submit=submit, idempotency_key="http-board", db=None)
    attempt_id = _bind_attempt(store, receipt["task_id"], receipt["invocation_id"])
    attempt = SimpleNamespace(
        task_id=receipt["task_id"],
        invocation_id=receipt["invocation_id"],
        generation=1,
        runtime_attempt_id=attempt_id,
        tenant=caller.tenant_id,
        canonical_principal=caller.principal_id,
    )

    async def authenticate(_):
        return attempt

    monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(internal_artifacts, "get_store", lambda: adapter)
    monkeypatch.setattr(task_tool_routes.time, "time", lambda: NOW.timestamp())
    monkeypatch.setenv(http.FLAG_WORKER, "true")
    app = FastAPI()
    app.dependency_overrides[require_agent_transport] = lambda: None
    app.include_router(internal_artifacts.router)
    binding = {"task_id": attempt.task_id, "invocation_id": attempt.invocation_id, "generation": 1}
    body = {
        "schema_version": "1.0",
        "operation": "board_update",
        "run": binding,
        "report_id": str(uuid.uuid4()),
        "expected_revision": 1,
        "updates": [
            {"item_id": "first", "status": "in_progress", "activity": "Reading references", "evidence_refs": []},
            {"item_id": "second", "status": "blocked", "activity": "Waiting for prerequisite", "evidence_refs": []},
        ],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as api:
        response = await api.post("/internal/v1/agent/task/artifact", json=body)
        assert response.status_code == 200, response.text
        assert response.json()["board_revision"] == 2
        assert response.json()["item_ids"] == ["first", "second"]
        again = await api.post("/internal/v1/agent/task/artifact", json=body)
        assert again.json() == response.json()
        wrong = await api.post("/internal/v1/agent/task/artifact", json={**body, "run": {**binding, "generation": 2}})
        assert wrong.status_code == 409
        injected = await api.post("/internal/v1/agent/task/artifact", json={**body, "owner": "other"})
        assert injected.status_code == 400
        current = await api.post(
            "/internal/v1/agent/task/artifact", json={"schema_version": "1.0", "operation": "board_read", "run": binding, "offset": 0, "limit": 32}
        )
        assert current.status_code == 200, current.text
        rendered = snapshot.render(adapter.load_task(task_id=attempt.task_id), request_id="test")
        assert current.json()["task_board"]["items"] == rendered["task_board"]["items"]
        event = store.read_events(task_id=attempt.task_id)[-1]
        assert event["data"]["board_items"] == rendered["task_board"]["items"]
        assert len(store.read_events(task_id=attempt.task_id)) == 3
