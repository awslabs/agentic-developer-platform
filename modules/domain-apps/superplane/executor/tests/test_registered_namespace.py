"""Registered execution checks the observed namespace incarnation before effects."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.workspace import Workspace


@pytest.mark.parametrize("observed_uid", ["original-uid", "replacement-uid", None])
@pytest.mark.parametrize("target_uid", ["original-uid", None])
async def test_registered_namespace_identity(tmp_path, observed_uid, target_uid):
    workspace = Workspace(str(tmp_path), "https://management.example.invalid")
    target = {"namespace": "models", "namespace_uid": target_uid}
    operation = SimpleNamespace(
        request=SimpleNamespace(parameters={"registered_spot": "true"})
    )
    workspace.request = AsyncMock(
        side_effect=[
            httpx.Response(
                200,
                json={
                    "metadata": {"name": "models", "uid": observed_uid},
                    "status": {"phase": "Active"},
                },
            ),
            httpx.Response(200, json={"items": []}),
            httpx.Response(200, json={"items": []}),
        ]
    )
    if target_uid is not None and observed_uid == target_uid:
        await workspace.verify(operation, target)
        workspace.request.assert_awaited_once_with(
            operation, target, "GET", "/api/v1/namespaces/models"
        )
    else:
        with pytest.raises(OperationRefused, match="namespace unavailable"):
            await workspace.verify(operation, target)
        workspace.request.assert_awaited_once_with(
            operation, target, "GET", "/api/v1/namespaces/models"
        )


@pytest.mark.parametrize("registered", [True, False])
async def test_registered_scoped_execution_needs_no_resident_manager_crds(
    tmp_path, registered
):
    workspace = Workspace(str(tmp_path), "https://management.example.invalid")
    target = {"namespace": "models", "namespace_uid": "original-uid"}
    operation = SimpleNamespace(
        request=SimpleNamespace(
            parameters={"registered_spot": "true"} if registered else {}
        )
    )

    async def request(operation, target, method, path):
        if path == "/api/v1/namespaces/models":
            return httpx.Response(
                200,
                json={
                    "metadata": {"name": "models", "uid": "original-uid"},
                    "status": {"phase": "Active"},
                },
            )
        return httpx.Response(404, json={"reason": "NotFound"})

    workspace.request = AsyncMock(side_effect=request)
    if registered:
        await workspace.verify(operation, target)
        assert workspace.request.await_count == 1
    else:
        with pytest.raises(OperationRefused, match="CRDs unavailable"):
            await workspace.verify(operation, target)
        assert workspace.request.await_count == 2
