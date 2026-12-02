"""Owner reconciliation requires explicit, typed intent and a preview fence."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi import FastAPI

from l5_services.api.router import create_router


@pytest.mark.parametrize("fault", [None, "task_id", "apply_type", "snapshot_missing", "snapshot_invalid", "unknown_field", "other_service", "missing_key"])
async def test_reconciliation_api_preserves_preview_and_rejects_unbound_apply(fault):
    backend = SimpleNamespace(devops_reconcile_completion=AsyncMock(return_value={"state": "ready", "snapshot": "a" * 64}))
    app = FastAPI()
    app.include_router(create_router(lambda: backend))
    body = {"task_id": "tsk_11111111-1111-4111-8111-111111111111", "apply": False}
    service = "devops"
    headers = {"Idempotency-Key": "preview-original-completion"}
    if fault == "task_id":
        body["task_id"] = "tsk_11111111-" + "-" * 27
    elif fault == "apply_type":
        body["apply"] = "false"
    elif fault == "snapshot_missing":
        body["apply"] = True
    elif fault == "snapshot_invalid":
        body["expected_snapshot"] = "not-a-snapshot"
    elif fault == "unknown_field":
        body["skip_ci"] = True
    elif fault == "other_service":
        service = "security"
    elif fault == "missing_key":
        headers = {}
    async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://example.test") as client:
        response = await client.post(f"/v1/products/product/projects/project/services/{service}/results/result/devops-remediation/reconcile", json=body, headers=headers)
    if fault:
        assert response.status_code == (404 if fault == "other_service" else 422)
        backend.devops_reconcile_completion.assert_not_awaited()
    else:
        assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
        backend.devops_reconcile_completion.assert_awaited_once_with("product", "project", "result", body)
