# ruff: noqa: F811
"""CI repair retains original evidence and closes exactly one linked successor."""
from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4
import json
import httpx
import pytest
from fastapi import FastAPI, HTTPException
from sqlalchemy import select
from l5_services import continuum_attempts as attempts, continuum_ci_repair as repair, security_remediation as remediation
from l5_services.api.results import create_results_router
from l5_services.models.security_remediation_attempt import SecurityRemediationAttempt
from test_remediation import TASK, prepared, store  # noqa: F401
from test_remediation_retry import child_ready

HEAD = "b" * 40
BODY = {"expected_predecessor_task_id": TASK, "expected_head_revision": HEAD, "reason": "Correct the CI test fixture without changing assertions."}
KEY = "ci-repair-test-key"

async def published(store):
    await prepared(store)
    publication = {"provider": "github", "url": "https://github.com/example/repo/pull/1", "number": 1,
                   "branch": "adp-task-" + TASK.removeprefix("tsk_"), "head_revision": HEAD, "validation_status": "passed"}
    store.security_remediation_task = AsyncMock(return_value={"state": "completed", "validated_commit": HEAD, "publication": publication})
    ci = {"head_revision": HEAD, "state": "blocked", "reason_codes": ["required_check_failed"]}
    store.security_remediation_ci = AsyncMock(return_value=ci)
    await remediation.inspect(store, "original", "patch", task_id=TASK)
    row = await store.session.get(remediation.SecurityRemediation, ("tenant", "original", "patch"))
    native = {"schema_version": "1.0", "task_id": TASK, "provider": "github", "repository_id": "1", "source_revision": "a" * 40,
              "provider_head": HEAD, "local_head": "c" * 40, "tree": "d" * 40, "branch": publication["branch"],
              "number": 1, "url": publication["url"], "state": "open", "draft": False}
    checkpoint = {"schema_version": "1.0", "predecessor_task_id": TASK,
                  "manifest": {"tree": native["tree"], "changes": [{"path": "app.py"}]},
                  "board": {"items": []}, "validation": [{"status": "verified"}], "ci": ci}
    store.security_remediation_ci_repair = AsyncMock(return_value={
        "publication": native, "source_completion_sha256": "1" * 64, "repository_sha256": "2" * 64,
        "checkpoint": checkpoint, "proof": {"task_id": TASK, "ci": ci}})
    store.security_remediation_stop_ci_observer = AsyncMock()
    return row, deepcopy(row.receipt)

async def test_preparation_upload_replay_retains_all_evidence_and_same_mr(store):
    row, original = await published(store)
    child = await repair.prepare(store, "original", "patch", BODY, KEY)
    assert child["attempt_kind"] == "ci_repair" and child["predecessor_task_id"] == TASK
    assert "publication_target" not in child and child["repair_publication"]["number"] == 1
    assert child["auto_rescan"] is False and child["delivery_mode"] == original["delivery_mode"]
    assert child["task_request"]["acceptance_criteria"] == original["task_request"]["acceptance_criteria"]
    assert child["patch_artifact_ids"] == original.get("patch_artifact_ids", ["patch"])
    assert child["retained_checkpoint"] == store.security_remediation_ci_repair.return_value["checkpoint"]
    assert child == await repair.prepare(store, "original", "patch", BODY, KEY)
    store.security_remediation_ci_repair.assert_awaited_once()
    ready = await child_ready(store, child)
    assert ready["task_request"]["inputs"]["publication_repair"] == {"attempt_id": child["attempt_id"]}
    assert "SAME existing request" in ready["task_request"]["instructions"]
    board = json.loads(ready["board_upload"]["content"])
    assert any(ref["pointer"].endswith("/ci") for item in board["items"] for ref in item["input_refs"])
    assert row.receipt == original
    # A published parent is historical after the successor exists. Its moved
    # provider head must not stop the current attempt from loading.
    store.security_remediation_task.side_effect = AssertionError("Do not reread superseded publication")
    old = await remediation.inspect(store, "original", "patch", refresh=True, persist=False)
    assert old["historical"] is True and old["superseded_by_attempt_id"] == child["attempt_id"]
    assert (await attempts.history(store, "original", "patch"))["current_attempt_id"] == child["attempt_id"]
    with pytest.raises(HTTPException) as err:
        await repair.prepare(store, "original", "patch", BODY, KEY + "-second")
    assert err.value.detail["code"] == "remediation_ci_repair_limit"
    with pytest.raises(HTTPException) as err:
        await attempts.retry(store, "original", "patch", {"expected_predecessor_task_id": TASK, "reason": "retry"}, KEY + "-retry")
    assert err.value.status_code == 409

@pytest.mark.parametrize("change", ["task", "head", "rescan", "amendment", "phase", "merge", "native_stop", "unknown_cleanup", "owner"])
async def test_gates_refuse_without_successor(store, change):
    row, original = await published(store)
    body = dict(BODY)
    if change == "task":
        body["expected_predecessor_task_id"] = "tsk_" + str(uuid4())
    elif change == "head":
        body["expected_head_revision"] = "f" * 40
    elif change == "rescan":
        row.receipt = {**row.receipt, "auto_rescan": True}
    elif change in {"amendment", "phase"}:
        row.receipt = {**row.receipt, "publication_" + change: {"state": "unknown"}}
    elif change == "merge":
        row.receipt = {**row.receipt, "merge_workflow": {"attempted": True}}
    elif change == "native_stop":
        store.security_remediation_stop_ci_observer.side_effect = HTTPException(409, detail={"code": "owner_stop"})
    elif change == "unknown_cleanup":
        store.security_remediation_ci_repair.side_effect = HTTPException(409, detail={"code": "task_cleanup_unconfirmed"})
    else:
        store.actor_id = "other"
    await store.session.commit()
    with pytest.raises(HTTPException):
        await repair.prepare(store, "original", "patch", body, KEY)
    assert list(await store.session.scalars(select(SecurityRemediationAttempt))) == []

async def test_idempotency_change_cannot_replace_frozen_ci_repair(store):
    await published(store)
    await repair.prepare(store, "original", "patch", BODY, KEY)
    with pytest.raises(HTTPException) as err:
        await repair.prepare(store, "original", "patch", {**BODY, "reason": "different request"}, KEY)
    assert err.value.detail["code"] == "idempotency_conflict"

async def test_http_route_requires_scope_and_key_and_does_not_start_task(store):
    await published(store)
    app = FastAPI()
    app.include_router(create_results_router(lambda: SimpleNamespace(result_store=AsyncMock(return_value=store))),
                       prefix="/v1/products/{product_id}/projects/{project_id}/services/{service_id}")
    base = "/v1/products/product/projects/project/services/security/results/original/continuum-patches/patch"
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
        assert (await client.post(base + "/ci-repair", json=BODY)).status_code == 428
        response = await client.post(base + "/ci-repair", json=BODY, headers={"Idempotency-Key": KEY})
        assert response.status_code == 200, response.text
        assert response.json()["state"] == "awaiting_artifacts" and "task_id" not in response.json()
        assert (await client.post(base.replace("/security/", "/devops/") + "/ci-repair",
                                  json=BODY, headers={"Idempotency-Key": KEY})).status_code == 404
