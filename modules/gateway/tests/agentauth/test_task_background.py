"""Original proof lifetime and tracked Task background cancellation boundaries."""

import asyncio
import base64
import json
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from starlette.datastructures import Headers

from src.agentauth import task_background
from src.agentauth.adapter import CREDENTIAL_HEADER
from src.agentauth.run_credential import mint_credential
from src.agentauth.workload import WORKLOAD_HEADER
from src.tasks.store import TaskStoreError
from tests.agentauth.test_run_credential import ENV, NOW


@pytest.fixture
def proof_context(monkeypatch):
    current = [NOW]

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return current[0].astimezone(tz) if tz else current[0].replace(tzinfo=None)

    monkeypatch.setattr(task_background, "datetime", Clock)
    monkeypatch.setattr("src.agentauth.task_agent_runtime.get_task_agent_runtime", lambda: SimpleNamespace(env=ENV))
    return SimpleNamespace(
        current=current,
        app=SimpleNamespace(state=SimpleNamespace(shutting_down=False)),
        identity=("task", "attempt", "principal"),
    )


def request_for(context, *, credential_seconds=900, workload_seconds=1200, workload_exp=None):
    credential = mint_credential(
        invocation_id="inv-coordinator-1",
        attempt=1,
        tenant_id="org-tenant-001",
        now=NOW,
        env=ENV,
        ttl_seconds=credential_seconds,
    )
    # capture() is called only after real TokenReview. This payload represents
    # that verified token; the test exercises its lifetime restriction, not JWT
    # authentication (which remains in authenticate_task_attempt()).
    expiry = int((NOW + timedelta(seconds=workload_seconds)).timestamp()) if workload_exp is None else workload_exp
    payload = base64.urlsafe_b64encode(json.dumps({"exp": expiry}).encode()).decode().rstrip("=")
    return SimpleNamespace(
        app=context.app,
        headers=Headers(
            {
                CREDENTIAL_HEADER: credential,
                WORKLOAD_HEADER: "header." + payload + ".signature",
                "Authorization": "not-forwarded",
                "x-other": "not-forwarded",
            }
        ),
    )


@pytest.mark.parametrize(
    "credential_seconds,workload_seconds,task_seconds,expected",
    [
        (900, 1200, 3600, 600),
        (120, 1200, 3600, 120),
        (900, 90, 3600, 90),
        (900, 1200, 30, 30),
    ],
)
def test_capture_caps_lifetime_by_actual_signed_credential_workload_task_and_absolute_bound(
    proof_context,
    credential_seconds,
    workload_seconds,
    task_seconds,
    expected,
):
    context = proof_context
    request = request_for(context, credential_seconds=credential_seconds, workload_seconds=workload_seconds)
    original = {key.lower(): request.headers[key] for key in (CREDENTIAL_HEADER, WORKLOAD_HEADER)}
    proof = task_background.RequestProof.capture(request, context.identity, (NOW + timedelta(seconds=task_seconds)).isoformat())
    assert proof.deadline_at == NOW + timedelta(seconds=expected)
    assert dict(proof.request.headers) == original
    request.headers = Headers({CREDENTIAL_HEADER: "replacement", WORKLOAD_HEADER: "replacement"})
    assert dict(proof.request.headers) == original


@pytest.mark.parametrize("fault", ["run_signature", "run_expired", "workload_expired", "workload_boolean", "malformed", "task_expired"])
def test_capture_refuses_invalid_or_expired_original_proofs(proof_context, fault):
    context = proof_context
    request = request_for(context)
    task_deadline = (NOW + timedelta(hours=1)).isoformat()
    headers = dict(request.headers)
    if fault == "run_signature":
        headers[CREDENTIAL_HEADER.lower()] = "invalid"
    elif fault == "run_expired":
        context.current[0] += timedelta(seconds=901)
    elif fault == "workload_expired":
        request = request_for(context, workload_seconds=-1)
        headers = dict(request.headers)
    elif fault == "workload_boolean":
        request = request_for(context, workload_exp=True)
        headers = dict(request.headers)
    elif fault == "malformed":
        headers[WORKLOAD_HEADER.lower()] = "not-a-token"
    else:
        task_deadline = NOW.isoformat()
    request.headers = Headers(headers)
    with pytest.raises(HTTPException) as refused:
        task_background.RequestProof.capture(request, context.identity, task_deadline)
    assert refused.value.status_code == 403


@pytest.mark.asyncio
async def test_reauthorization_always_uses_original_headers_and_identity(proof_context, monkeypatch):
    context = proof_context
    request = request_for(context)
    proof = task_background.RequestProof.capture(request, context.identity, (NOW + timedelta(hours=1)).isoformat())
    authenticate = AsyncMock(return_value=context.identity)
    monkeypatch.setattr("src.agentauth.task_runtime_routes.authenticate_task_attempt", authenticate)
    request.headers = Headers({CREDENTIAL_HEADER: "another-run", WORKLOAD_HEADER: "another-workload"})
    await proof.reauthorize()
    assert authenticate.await_args.args[0] is proof.request
    assert proof.request.headers[CREDENTIAL_HEADER] != "another-run"
    authenticate.return_value = ("task", "another-attempt", "principal")
    with pytest.raises(HTTPException) as refused:
        await proof.reauthorize()
    assert refused.value.status_code == 403


@pytest.mark.parametrize("stop", ["expired", "shutdown", "native_pause"])
@pytest.mark.asyncio
async def test_reauthorization_preserves_deadline_shutdown_and_native_refusal(proof_context, monkeypatch, stop):
    context = proof_context
    proof = task_background.RequestProof.capture(request_for(context), context.identity, (NOW + timedelta(hours=1)).isoformat())
    authenticate = AsyncMock(return_value=context.identity)
    monkeypatch.setattr("src.agentauth.task_runtime_routes.authenticate_task_attempt", authenticate)
    if stop == "expired":
        context.current[0] = proof.deadline_at
    elif stop == "shutdown":
        context.app.state.shutting_down = True
    else:
        authenticate.side_effect = HTTPException(503, "task runtime unavailable")
    with pytest.raises(HTTPException) as refused:
        await proof.reauthorize()
    assert refused.value.status_code == (503 if stop == "native_pause" else 403)
    if stop != "native_pause":
        authenticate.assert_not_awaited()


@pytest.mark.asyncio
async def test_tracked_background_failure_is_observed_removed_and_does_not_log_proof(caplog):
    app = SimpleNamespace(state=SimpleNamespace(shutting_down=False))

    async def fail():
        raise RuntimeError("sensitive-provider-proof-do-not-log")

    task_background.launch(app, "operation", fail)
    task = app.state.task_provider_work["operation"]
    await asyncio.gather(task, return_exceptions=True)
    await asyncio.sleep(0)
    assert app.state.task_provider_work == {}
    assert "Task provider operation stopped" in caplog.text
    assert "sensitive-provider-proof-do-not-log" not in caplog.text


@pytest.mark.asyncio
async def test_background_capacity_refuses_work_before_constructing_a_coroutine():
    app = SimpleNamespace(state=SimpleNamespace(shutting_down=False))
    gate = asyncio.Event()
    refused = AsyncMock()
    assert task_background.MAX_BACKGROUND_OPERATIONS == 16
    try:
        for index in range(16):
            task_background.launch(app, str(index), gate.wait)
        with pytest.raises(TaskStoreError, match="capacity"):
            task_background.launch(app, "overflow", refused)
        refused.assert_not_called()
        assert len(app.state.task_provider_work) == 16
    finally:
        await task_background.drain(app)
    assert app.state.task_provider_work == {}


@pytest.mark.parametrize("value,expected", [(None, False), ("async-v1", True), ("ASYNC-V1", None), ("async-v2", None), ("", None)])
def test_async_provider_protocol_requires_explicit_exact_version(value, expected):
    headers = {} if value is None else {task_background.PROVIDER_PROTOCOL_HEADER: value}
    request = SimpleNamespace(headers=Headers(headers))
    if expected is None:
        with pytest.raises(HTTPException) as refused:
            task_background.provider_async_requested(request)
        assert refused.value.status_code == 400
    else:
        assert task_background.provider_async_requested(request) is expected


@pytest.mark.asyncio
async def test_duplicate_launch_refused_and_drain_cancels_owned_work_before_relaunch():
    app = SimpleNamespace(state=SimpleNamespace(shutting_down=False))
    started, closed = asyncio.Event(), asyncio.Event()

    async def work():
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            closed.set()

    task_background.launch(app, "operation", work)
    await started.wait()
    with pytest.raises(TaskStoreError, match="already active"):
        task_background.launch(app, "operation", work)
    await task_background.drain(app)
    assert closed.is_set() and app.state.task_provider_work == {}
    assert app.state.shutting_down is True
    with pytest.raises(TaskStoreError, match="draining"):
        task_background.launch(app, "new-operation", work)
