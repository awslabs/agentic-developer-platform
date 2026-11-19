"""Actual worker HTTP status checks against the Gateway's artifact routes."""

# ruff: noqa: E402, F811
import asyncio
import base64
import copy
import hashlib
import io
import json
import sys
import uuid
from pathlib import Path
from types import SimpleNamespace

import pytest
import requests
from botocore.credentials import Credentials
from fastapi import FastAPI
from fastapi.testclient import TestClient
from urllib3.response import HTTPResponse

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / "agent-factory/agent-worker-image"))
from lib.task_run_client import TaskRunClient

from src.agentauth import task_runtime_routes, task_tool_routes
from src.agentauth.routes import require_agent_transport
from src.tasks import http, internal_artifacts
from tests.tasks.test_board import ARTIFACT
from tests.tasks.test_board_admission import setup_admission
from tests.tasks.test_dynamo_read_integration import adapter, client, store  # noqa: F401
from tests.tasks.test_store import NOW, _bind_attempt


@pytest.mark.asyncio
async def test_board_tools_read_publish_and_update_through_real_worker_http(store, adapter, monkeypatch, contract):
    admission, caller, submit, _, _ = setup_admission(store, adapter, monkeypatch)
    admitted = await admission.admit(caller=caller, submit=submit, idempotency_key="board-worker-http", db=None)
    attempt_id = _bind_attempt(store, admitted["task_id"], admitted["invocation_id"])
    binding = {"task_id": admitted["task_id"], "invocation_id": admitted["invocation_id"], "generation": 1}
    attempt = SimpleNamespace(**binding, runtime_attempt_id=attempt_id, tenant=caller.tenant_id, canonical_principal=caller.principal_id)

    async def authenticate(_):
        return attempt

    monkeypatch.setattr(task_runtime_routes, "authenticate_task_attempt", authenticate)
    monkeypatch.setattr(task_tool_routes.time, "time", lambda: NOW.timestamp())
    monkeypatch.setattr(internal_artifacts, "get_store", lambda: adapter)
    monkeypatch.setattr("lib.task_run_client.read_workload_token", lambda: "fixture-workload-proof")
    monkeypatch.setattr("adp_trigger.transport_identity.worker_credentials", lambda _: Credentials("fixture", "fixture", "fixture"))
    monkeypatch.setenv(http.FLAG_WORKER, "true")
    monkeypatch.setenv("ADP_AGENT_CONTROL_ENDPOINT", "https://fixture.execute-api.us-east-1.amazonaws.com/internal/v1/agent")
    app = FastAPI()
    app.dependency_overrides[require_agent_transport] = lambda: None
    app.include_router(internal_artifacts.router)
    exchanges = []

    with TestClient(app, base_url="https://fixture.execute-api.us-east-1.amazonaws.com") as api:

        class Session:
            trust_env = True

            def __enter__(self):
                return self

            def __exit__(self, *_):
                pass

            def post(self, url, **kwargs):
                # Substitute only network delivery. Preserve the actual route's
                # status/body and the production client's signing, status check,
                # JSON parsing, tool dispatch and durable artifact publication.
                assert self.trust_env is False and kwargs["allow_redirects"] is False
                assert kwargs["headers"]["X-Adp-Run-Credential"] == "fixture-run-credential"
                assert kwargs["headers"]["Authorization"].startswith("AWS4-HMAC-SHA256 ")
                response = api.post(url, content=kwargs["data"], headers=kwargs["headers"])
                exchanges.append((json.loads(kwargs["data"]).get("operation"), response.status_code))
                wire = requests.Response()
                wire.status_code = response.status_code
                wire.raw = HTTPResponse(body=io.BytesIO(response.content), preload_content=False)
                return wire

        monkeypatch.setattr("lib.task_run_client.requests.Session", Session)
        worker = TaskRunClient()
        worker._run_credential = "fixture-run-credential"

        async def tool(name, payload):
            operation_id = str(uuid.uuid4())
            result = await asyncio.to_thread(
                worker.tool,
                name,
                {
                    "schema_version": "1.0",
                    "attempt": {"run": binding, "runtime_attempt_id": attempt_id},
                    "operation_id": operation_id,
                    "operation": name.split(".")[1],
                    "payload": payload,
                },
            )
            assert result["operation_status"] == "confirmed"
            assert result["operation_id"] == operation_id
            record = adapter.load_artifact(artifact_id=result["artifact"]["artifact_id"])
            content = adapter.read_artifact(record=record)
            assert record.task_id == admitted["task_id"]
            assert hashlib.sha256(content).hexdigest() == result["artifact"]["content_sha256"]
            assert json.loads(content) == result["result"]
            assert contract(result["result"], "internal-adapters.schema.json#/$defs/artifact_response") == []
            return result["result"]

        board = await tool("task_board.read", {"offset": 0, "limit": 32})
        assert board["task_board"]["revision"] == 1
        assert len(board["task_board"]["items"]) == 2
        inventory = await tool("task_artifacts.list", {"offset": 0, "limit": 32})
        assert ARTIFACT in {item["artifact_id"] for item in inventory["artifacts"]}
        refused = await tool(
            "task_artifacts.read",
            {
                "artifact_id": ARTIFACT,
                "content_sha256": "a" * 80,
                "pointer": "",
                "offset": 0,
                "limit": 12288,
            },
        )
        assert refused["status"] == "rejected" and "content" not in refused
        window = await tool(
            "task_artifacts.read",
            {
                "artifact_id": ARTIFACT,
                "content_sha256": submit["inputs"]["task_board"]["content_sha256"],
                "pointer": "",
                "offset": 0,
                "limit": 12288,
            },
        )
        assert window["next_offset"] is None
        assert hashlib.sha256(window["content"].encode()).hexdigest() == window["content_sha256"]
        updated = await tool(
            "task_board.update",
            {
                "expected_revision": 1,
                "updates": [{"item_id": "first", "status": "in_progress", "activity": "Read immutable evidence", "evidence_refs": []}],
            },
        )
        assert updated["board_revision"] == 2
        assert store.read_task(admitted["task_id"])["task_board"]["items"][0]["status"] == "in_progress"

        async def move(status, revision):
            return await tool(
                "task_board.update",
                {
                    "expected_revision": revision,
                    "updates": [
                        {"item_id": "first", "status": status, "activity": "Observed validation progress", "evidence_refs": []},
                    ],
                },
            )

        assert (await move("blocked", 2))["board_revision"] == 3
        before = store.read_task(admitted["task_id"])["task_board"]
        rejected = await move("validating", 3)
        assert rejected["status"] == "rejected" and rejected["code"] == "task_board_update_rejected"
        assert rejected["operation_started"] is False and rejected["board_revision"] == 3
        assert store.read_task(admitted["task_id"])["task_board"] == before
        assert "in_progress before validating" in rejected["message"]
        malformed = {
            "expected_revision": 3,
            "updates": [
                {
                    "item_id": "first",
                    "status": "in_progress",
                    "activity": "Repair malformed evidence",
                    "evidence_refs": [
                        {"artifact_id": ARTIFACT, "content_sha256": "a" * 60},
                    ],
                }
            ],
        }
        # Exercise the real HTTP/client binding, including invalid shapes that
        # cannot be passed through BoardUpdate.model_dump(). No state changes.
        for payload in [malformed, {**malformed, "updates": None}, {**malformed, "updates": [None]}]:
            refusal = await tool("task_board.update", payload)
            assert refusal["status"] == "rejected" and refusal["board_revision"] == 3
            assert store.read_task(admitted["task_id"])["task_board"] == before
        corrected = copy.deepcopy(malformed)
        corrected["updates"][0]["evidence_refs"][0]["content_sha256"] = submit["inputs"]["task_board"]["content_sha256"]
        # The model can use new calls to follow the unchanged transition rules.
        assert (await tool("task_board.update", corrected))["board_revision"] == 4
        assert (await move("validating", 4))["board_revision"] == 5
        original = await asyncio.to_thread(worker.artifact, {"schema_version": "1.0", "operation": "read", "run": binding, "artifact_id": ARTIFACT})
        assert base64.b64decode(original["content_base64"]) == window["content"].encode()

    assert exchanges == [
        ("board_read", 200),
        (None, 201),
        ("list", 200),
        (None, 201),
        ("read_range", 200),
        (None, 201),
        ("read_range", 200),
        (None, 201),
        ("board_update", 200),
        (None, 201),
        *[(operation, status) for _ in range(7) for operation, status in [("board_update", 200), (None, 201)]],
        ("read", 200),
    ]
