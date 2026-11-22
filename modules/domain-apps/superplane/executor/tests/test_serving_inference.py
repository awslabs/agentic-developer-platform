"""The registered serving probe never treats health or a different model as inference."""

import base64
import hashlib
import json
from contextlib import asynccontextmanager
from types import SimpleNamespace

import httpx
import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor import serving_inference
from superplane_executor.deployment_plan import document_digest
from superplane_executor.serving_inference import probe
from superplane_executor.workspace import Workspace
from test_workload_boundaries import serving_plan


@pytest.mark.parametrize(
    "change",
    [
        "none",
        "missing_intent",
        "changed_intent",
        "no_auth",
        "wrong_model",
        "empty_answer",
        "not_placed",
        "revoked",
    ],
)
async def test_inference_requires_admitted_model_authenticated_result_and_placement(
    change,
    monkeypatch,
):
    document = {
        "model_name": "fixture/model",
        "name": "service",
        "profile_id": "approved",
    }
    operation = SimpleNamespace(
        request=SimpleNamespace(
            idempotency_key="request-1",
            parameters={
                "controller_deployment_id": "deployment-1",
                "controller_request_sha256": document_digest(document),
                "registered_spot": "true",
            },
        ),
        grant=SimpleNamespace(
            lease=SimpleNamespace(org_id="org-a", workspace_id="workspace-a")
        ),
    )
    workspace = Workspace("/unused", "https://management.example")
    requests = []
    checks = 0

    async def authorize():
        nonlocal checks
        checks += 1
        if change == "revoked" and checks >= 4:
            raise OperationRefused("authority withdrawn")

    class Connection:
        async def fetchval(self, statement, *args):
            assert "FROM deployments" in statement
            assert args == ("deployment-1", "org-a", "workspace-a", "request-1")
            if change == "missing_intent":
                return None
            if change == "changed_intent":
                return json.dumps({**document, "model_name": "other/model"})
            return json.dumps(document)

    @asynccontextmanager
    async def acquire():
        yield Connection()

    async def request(operation, target, method, path, **kwargs):
        requests.append((method, path))
        if method == "GET":
            if change == "no_auth":
                return httpx.Response(404)
            return httpx.Response(
                200, json={"data": {"token": base64.b64encode(b"z" * 32).decode()}}
            )
        assert method == "POST"
        assert path.endswith("/proxy/v1/chat/completions")
        assert kwargs["body"]["model"] == "fixture/model"
        assert kwargs["headers"]["X-Superplane-Token"] == "z" * 32
        return httpx.Response(
            200,
            json={
                "model": "other/model" if change == "wrong_model" else "fixture/model",
                "choices": [
                    {
                        "message": {
                            "content": ""
                            if change == "empty_answer"
                            else "A bounded answer."
                        }
                    }
                ],
            },
        )

    references = {"kubernetes:Deployment:tenant:service:deployment-uid"}
    placement = (
        "cluster",
        "pod-uid",
        "node",
        "node-uid",
        "provider",
        "account",
        "region",
        "zone",
        "instance",
    )

    async def ready(*args, **kwargs):
        assert kwargs["known_references"] == references
        assert callable(kwargs["verify_placement"])
        await kwargs["verify_placement"]({"metadata": {"uid": "pod-uid"}})
        await kwargs["verify_placement"]({"metadata": {"uid": "pod-uid"}})
        return change != "not_placed"

    async def verify_pod_allocation(*args):
        return placement

    async def capture(*args):
        assert args[4] == ("A bounded answer.", False)
        assert args[5:] == (placement, "deployment-uid")
        return hashlib.sha256(b"A bounded answer.").hexdigest()

    monkeypatch.setattr(serving_inference, "capture", capture)

    workspace.request = request
    workspace.workload_ready = ready
    provider = SimpleNamespace(
        domain_pool=SimpleNamespace(acquire=acquire),
        workspace=workspace,
        verify_pod_allocation=verify_pod_allocation,
    )

    async def observe():
        return await probe(
            provider,
            operation,
            {"namespace": "tenant"},
            serving_plan(),
            references,
            authorize,
        )

    if change == "none":
        assert await observe() == hashlib.sha256(b"A bounded answer.").hexdigest()
        assert [method for method, _ in requests] == ["GET", "POST"]
    else:
        with pytest.raises(OperationRefused):
            await observe()
        if change in {"missing_intent", "changed_intent"}:
            assert requests == []
        if change == "no_auth":
            assert [method for method, _ in requests] == ["GET"]


@pytest.mark.parametrize(
    "change", ["none", "replay", "changed", "expired", "run_changed"]
)
async def test_serving_capture_is_original_operation_bound_and_immutable(
    change, monkeypatch
):
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                operation_id="operation-1", org_id="org-a", workspace_id="workspace-a"
            )
        ),
        request=SimpleNamespace(
            parameters={
                "controller_deployment_id": "deployment-1",
                "allocation_id": "allocation-1",
                "product_run_id": "original-run",
            }
        ),
        plan_digest="a" * 64,
        max_cost_micros=1_000_000,
        max_runtime_seconds=300,
    )
    placement = (
        "cluster",
        "pod-uid",
        "node",
        "node-uid",
        "aws:///us-east-1a/i-11111111111111111",
        "123456789012",
        "us-east-1",
        "us-east-1a",
        "i-11111111111111111",
    )
    stored = []
    writes = []

    class Connection:
        @asynccontextmanager
        async def transaction(self):
            yield

        async def execute(self, statement, *args):
            assert "ON CONFLICT(operation_id) DO NOTHING" in statement
            writes.append(args)
            if not stored:
                stored.extend(args)

        async def fetchrow(self, statement, operation_id):
            assert "FROM controller_serving_results" in statement
            assert operation_id == "operation-1"
            return dict(enumerate(stored))

    @asynccontextmanager
    async def acquire():
        yield Connection()

    async def lock(connection, lease):
        assert lease.operation_id == "operation-1"
        return change != "expired"

    monkeypatch.setattr(serving_inference, "lock_lease", lock)
    provider = SimpleNamespace(
        execution_pool=SimpleNamespace(acquire=acquire),
        domain_pool=SimpleNamespace(acquire=acquire),
    )
    if change == "changed":
        stored.extend(("foreign",) * 14)

    async def capture():
        return await serving_inference.capture(
            provider,
            operation,
            serving_plan(),
            "fixture/model",
            ("A bounded answer.", False),
            placement,
            "deployment-uid",
        )

    if change == "run_changed":
        await capture()
        operation.request.parameters["product_run_id"] = "another-run"
    if change in {"changed", "expired", "run_changed"}:
        with pytest.raises(OperationRefused):
            await capture()
        if change == "expired":
            assert writes == []
    else:
        assert await capture() == hashlib.sha256(b"A bounded answer.").hexdigest()
        assert json.loads(stored[9])["instance_id"] == "i-11111111111111111"
        assert stored[14] == "original-run"
        assert json.loads(stored[10])["requested_gpu_count"] == 1
        if change == "replay":
            assert await capture() == hashlib.sha256(b"A bounded answer.").hexdigest()
