"""Durable board snapshot/event CAS and ordinary attempt fences against DynamoDB."""

# ruff: noqa: F811
import uuid
from dataclasses import replace

import pytest

from src.tasks.board import require_board_completion
from src.tasks.board_tools import TASK_BOARD_TOOLS
from src.tasks.records import payload_digest, task_partition
from src.tasks.store import IdempotencyConflictError, StaleAttemptError, TaskStoreError, _serialize_authority
from tests.tasks.test_board import ARTIFACT, initial
from tests.tasks.test_store import TABLE, _bind_attempt, _request, client, store  # noqa: F401


def board_request(store):
    from src.agentauth.task_harness import freeze_harness
    from src.agentauth.task_model_input import TASK_MODEL_INPUT_REQUEST_SHAPE

    board = initial()
    ref = {"artifact_id": ARTIFACT, "version": 1, "content_sha256": board["content_sha256"]}
    store.create_artifact_binding(
        artifact_id=ARTIFACT,
        tenant="tenant-a",
        canonical_principal="svc-principal-1",
        version=1,
        content_sha256=board["content_sha256"],
        content_type="application/json",
        size_bytes=500,
    )
    payload = {"instructions": "Process the board", "inputs": {"task_board": ref}, "artifact_ids": [ARTIFACT]}
    input_ref = {"record_type": "TASK", "input_digest": payload_digest(payload), "artifact_refs": [ref]}
    request = _request(
        request_payload=payload,
        input_reference=input_ref,
        persona="agent-task-gpt-architect",
        immutable_input={
            "instructions": payload["instructions"],
            "inputs": payload["inputs"],
            "input_digest": input_ref["input_digest"],
            "artifacts": [{**ref, "content_type": "application/json"}],
        },
        artifact_ids=(ARTIFACT,),
        task_board=board,
        tool_grants=tuple(sorted(TASK_BOARD_TOOLS)),
    )
    binding = {**request.model_binding, "transport": "openai_responses", "request_shape_version": TASK_MODEL_INPUT_REQUEST_SHAPE}
    harness = freeze_harness(
        persona=request.persona,
        model_binding=binding,
        limits=request.run_limits,
        service_policy={"allowed_personas": [request.persona], "allowed_tools": [], "limits": {"max_duration_minutes": 60}},
        tool_grants=request.tool_grants,
        task_board=True,
        env={"ADP_CODEX_PERSONA_CATALOG_FILE": "src/agentauth/codex-task-catalogue.json"},
    )
    store._client.update_item(
        TableName=store.authority_table_name,
        Key={"pk": {"S": "TENANT#tenant-a"}, "sk": {"S": "TASK_POLICY#svc-principal-1"}},
        UpdateExpression="SET personas = :personas",
        ExpressionAttributeValues={":personas": {"SS": [request.persona]}},
    )
    return replace(request, model_binding=binding, harness=harness)


def report(request, attempt, **overrides):
    return {
        "task_id": request.task_id,
        "invocation_id": request.invocation_id,
        "generation": 1,
        "runtime_attempt_id": attempt,
        "report_id": str(uuid.uuid4()),
        "kind": "board.item.updated",
        "data": {
            "expected_revision": 1,
            "updates": [{"item_id": "first", "status": "in_progress", "activity": "Reviewing evidence", "evidence_refs": []}],
        },
        **overrides,
    }


def test_board_event_and_snapshot_commit_together_and_report_retries_are_idempotent(store):
    request = board_request(store)
    store.accept(request)
    assert store.read_task(request.task_id)["task_board"] == request.task_board
    attempt = _bind_attempt(store, request.task_id, request.invocation_id)
    command = report(request, attempt)
    receipt = store.append_report(**command)
    assert store.append_report(**command) == receipt
    task = store.read_task(request.task_id)
    assert task["task_board"]["revision"] == 2
    events = store.read_events(task_id=request.task_id)
    assert [row["type"] for row in events] == ["task.accepted", "run.started", "board.item.updated"]
    assert events[-1]["data"] == {"board_revision": 2, "board_items": [task["task_board"]["items"][0]]}
    assert events[-1]["runtime_attempt_id"] == attempt
    assert task["state"] == "running"
    with pytest.raises(IdempotencyConflictError):
        store.append_report(**{**command, "data": {**command["data"], "updates": [{**command["data"]["updates"][0], "activity": "Different claim"}]}})


def test_stale_board_revision_and_attempt_cannot_overwrite_progress(store):
    request = board_request(store)
    store.accept(request)
    attempt = _bind_attempt(store, request.task_id, request.invocation_id)
    store.append_report(**report(request, attempt))
    before = store.read_task(request.task_id)
    with pytest.raises(TaskStoreError, match="board update refused"):
        store.append_report(**report(request, attempt))
    with pytest.raises(StaleAttemptError):
        store.append_report(**report(request, str(uuid.uuid4())))
    assert store.read_task(request.task_id) == before
    assert len(store.read_events(task_id=request.task_id)) == 3


def test_progress_cannot_claim_done_using_only_the_input_plan(store, client):
    request = board_request(store)
    store.accept(request)
    attempt = _bind_attempt(store, request.task_id, request.invocation_id)
    store.append_report(**report(request, attempt))
    command = report(request, attempt)
    command["data"]["expected_revision"] = 2
    command["data"]["updates"][0]["status"] = "validating"
    store.append_report(**command)
    command = report(request, attempt)
    command["data"]["expected_revision"] = 3
    command["data"]["updates"][0].update(
        status="done",
        evidence_refs=[{"artifact_id": ARTIFACT, "content_sha256": request.task_board["content_sha256"], "pointer": ""}],
    )
    with pytest.raises(TaskStoreError, match="board update refused"):
        store.append_report(**command)
    assert store.read_task(request.task_id)["task_board"]["items"][0]["status"] == "validating"
    # Marking metadata as a result is only a fixture stand-in for put_run_artifact;
    # the pointer still has to match the existing immutable owner/task binding.
    client.update_item(
        TableName=TABLE,
        Key={"event_id": {"S": task_partition(request.task_id)}, "arrived_at": {"S": "META"}},
        UpdateExpression="SET result_artifact_ids = :ids",
        ExpressionAttributeValues=_serialize_authority({":ids": [ARTIFACT]}),
    )
    store.append_report(**command)
    task = store.read_task(request.task_id)
    assert task["task_board"]["items"][0]["status"] == "done"
    assert task["state"] == "running"
    with pytest.raises(ValueError):
        require_board_completion({**task, "persona": "agent-task-gpt-developer"})


def test_board_capabilities_cannot_be_added_without_validated_plan(store):
    with pytest.raises(TaskStoreError, match="tools differ"):
        store.accept(_request(tool_grants=tuple(sorted(TASK_BOARD_TOOLS))))
    request = board_request(store)
    with pytest.raises(TaskStoreError, match="tools differ"):
        store.accept(replace(request, tool_grants=()))
    with pytest.raises(TaskStoreError, match="artifact reference"):
        store.accept(replace(request, task_board={**request.task_board, "content_sha256": "d" * 64}))


def test_invalid_second_item_rolls_back_entire_batch(store):
    request = board_request(store)
    store.accept(request)
    attempt = _bind_attempt(store, request.task_id, request.invocation_id)
    command = report(request, attempt)
    command["data"]["updates"].append({"item_id": "second", "status": "in_progress", "activity": "Premature start", "evidence_refs": []})
    before = store.read_task(request.task_id)
    with pytest.raises(TaskStoreError):
        store.append_report(**command)
    assert store.read_task(request.task_id) == before
    assert len(store.read_events(task_id=request.task_id)) == 1


def test_native_finalizer_refuses_a_success_report_with_unfinished_board(store):
    from types import SimpleNamespace

    from src.tasks.errors import TaskApiError
    from src.tasks.task_commands import TaskCommands
    from tests.tasks.test_task_commands import final_body

    request = board_request(store)
    store.accept(request)
    attempt = _bind_attempt(store, request.task_id, request.invocation_id)
    identity = SimpleNamespace(task_id=request.task_id, invocation_id=request.invocation_id, generation=1, runtime_attempt_id=attempt)
    with pytest.raises(TaskApiError, match="unfinished"):
        TaskCommands(store).finalize(identity, final_body(identity))
    assert store.read_task(request.task_id)["state"] == "accepted"
