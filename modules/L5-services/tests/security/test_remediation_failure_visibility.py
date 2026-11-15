"""Failure diagnostics remain bound to the owned repair and contain no provider text."""

from copy import deepcopy
from types import SimpleNamespace

import pytest
from fastapi import HTTPException

from src import l5_security_remediation as bridge


@pytest.fixture
def owned_task(monkeypatch):
    actor = SimpleNamespace(account_type="human", user_id="owner", org_id="tenant")
    run = SimpleNamespace(
        admission={"scope": {"owner_id": "owner"}},
        product_id="product",
        project_id="project",
        input={"sources": [{}]},
    )
    request = {
        "persona": "agent-task-gpt-developer",
        "inputs": {"continuum_remediation": {}},
        "instructions": "Repair the selected issue.",
        "acceptance_criteria": ["Regression passes."],
    }
    binding = {
        "provider": "github",
        "repository_id": "repo",
        "repository": "example/repo",
        "connection_id": "installation:123",
    }
    task = {
        "scope": {"tenant": "tenant", "canonical_principal": "human:owner"},
        "persona": request["persona"],
        "product_id": "product",
        "project_id": "project",
        "input_payload": deepcopy(request),
        "invocation_id": "invocation",
        "generation": 1,
        "state": "failed",
        "error": {
            "code": "process_failed",
            "message": "Codex Task model bridge failed: request_bound_exceeded.",
            "child_exit_confirmed": True,
            "private_detail": "secret-provider-detail",
        },
    }

    async def source(db, current_actor, current_run, *, lock):
        assert current_actor is actor and current_run is run and lock is True
        return {
            "provider": "github",
            "repository_id": "repo",
            "repository": "example/repo",
            "connection_id": "installation:123",
        }

    class Repository:
        def read_task(self, _):
            return task

        def _get_authority(self, *_):
            return {"repository_binding": {"binding": binding}}

    monkeypatch.setattr(bridge, "source_repository", source)
    monkeypatch.setattr(bridge, "TaskStore", Repository)
    return actor, run, request, task, binding


@pytest.mark.parametrize(
    "changed",
    [
        None,
        "unknown_message",
        "message_suffix",
        "unknown_code",
        "unconfirmed_exit",
        "malformed_error",
        "running",
        "cancelled",
    ],
)
async def test_safe_diagnostic_maps_only_the_exact_owned_terminal_failure(
    owned_task, changed
):
    actor, run, request, task, _ = owned_task
    if changed == "unknown_message":
        task["error"]["message"] = "secret-provider-detail"
    if changed == "message_suffix":
        task["error"]["message"] += " secret-provider-detail"
    if changed == "unknown_code":
        task["error"]["code"] = "secret-provider-detail"
    if changed == "unconfirmed_exit":
        task["error"]["child_exit_confirmed"] = False
    if changed == "malformed_error":
        task["error"] = "secret-provider-detail"
    if changed in {"running", "cancelled"}:
        task["state"] = changed
    before = deepcopy(task)
    observed = await bridge.task_observation(actor, run, "task", request, db=object())
    assert task == before
    assert observed["state"] == task["state"] and observed["validated_commit"] is None
    assert "secret-provider-detail" not in str(observed)
    if changed in {"running", "cancelled"}:
        assert "error" not in observed
    elif changed is None:
        assert observed["error"] == {
            "code": "request_bound_exceeded",
            "message": "The Task model request exceeded its supported size limit.",
        }
    else:
        assert observed["error"] == {
            "code": "task_failed",
            "message": "The repair Task stopped before completion.",
        }


@pytest.mark.parametrize(
    "changed",
    [
        "actor",
        "task_owner",
        "tenant",
        "product",
        "project",
        "request",
        "repository",
        "artifact_ids",
    ],
)
async def test_diagnostic_does_not_bypass_existing_task_ownership(owned_task, changed):
    actor, run, request, task, binding = owned_task
    if changed == "actor":
        actor.user_id = "other"
    if changed == "task_owner":
        task["scope"]["canonical_principal"] = "human:other"
    if changed == "tenant":
        task["scope"]["tenant"] = "other"
    if changed == "product":
        task["product_id"] = "other"
    if changed == "project":
        task["project_id"] = "other"
    if changed == "request":
        task["input_payload"]["instructions"] = "Another task."
    if changed == "repository":
        binding["repository_id"] = "other"
    if changed == "artifact_ids":
        task["input_payload"]["artifact_ids"] = ["other"]
    with pytest.raises(HTTPException) as raised:
        await bridge.task_observation(actor, run, "task", request, db=object())
    assert raised.value.status_code == 404
    assert raised.value.detail == {"code": "not_found"}
