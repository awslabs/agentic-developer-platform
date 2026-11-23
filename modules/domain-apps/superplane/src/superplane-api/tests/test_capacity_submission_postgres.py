"""HTTP cancellation cannot abandon a native capacity intent before its handle."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.provider import Provider
from superplane_executor.skypilot import SkyPilot

from app.services import direct_execution as direct
from app.services import nebius_execution as hybrid
from tests.test_direct_execution_postgres import direct_run as direct_run
from tests.test_nebius_execution_postgres import nebius_run as nebius_run
from tests.test_registered_admission_postgres import registered as registered
from tests.test_lifecycle_api_postgres import lifecycle as lifecycle
from tests.test_operation_budget_ledger_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


async def interrupted_capacity(
    c, monkeypatch, stage, *, revoke=False, response_timeout=False
):
    reached, proceed = asyncio.Event(), asyncio.Event()
    journalled = False
    closed = []
    response_deadlines = []
    if response_timeout:
        from types import SimpleNamespace
        from app.routers import proxy

        def controlled_timeout(seconds):
            assert seconds == 25
            timer = asyncio.timeout(None)
            response_deadlines.append(timer)
            return timer

        monkeypatch.setattr(
            proxy, "asyncio", SimpleNamespace(timeout=controlled_timeout)
        )
    complete = direct.complete_submission
    remember = Provider.remember
    verify = direct.Context.verify
    submit = SkyPilot.submit
    close = SkyPilot.aclose

    async def guarded_complete(*args, **kwargs):
        if stage == "before-intent":
            reached.set()
            await proceed.wait()
        return await complete(*args, **kwargs)

    async def remembered(self, call, plan, request_id=None, region=None):
        nonlocal journalled
        await remember(self, call, plan, request_id, region)
        if request_id is None:
            journalled = True

    async def verified(self, *args, **kwargs):
        if journalled and stage == "final-verify" and not reached.is_set():
            reached.set()
            await proceed.wait()
        return await verify(self, *args, **kwargs)

    async def submitted(self, path, body):
        value = await submit(self, path, body)
        if path == "/launch" and stage == "provider-reply":
            reached.set()
            await proceed.wait()
        return value

    async def closed_client(self):
        # The owning execution context must outlive every in-flight submission.
        closed.append(True)
        assert stage == "before-intent" or proceed.is_set()
        await close(self)

    monkeypatch.setattr(direct, "complete_submission", guarded_complete)
    monkeypatch.setattr(hybrid, "complete_submission", guarded_complete)
    monkeypatch.setattr(Provider, "remember", remembered)
    monkeypatch.setattr(direct.Context, "verify", verified)
    monkeypatch.setattr(SkyPilot, "submit", submitted)
    monkeypatch.setattr(SkyPilot, "aclose", closed_client)
    task = asyncio.create_task(c.invoke("launch"))
    await asyncio.wait_for(reached.wait(), 15)
    if response_timeout:
        response_deadlines[0].reschedule(asyncio.get_running_loop().time())
    else:
        task.cancel()
    if stage != "before-intent":
        await asyncio.sleep(0)
        if not response_timeout:
            task.cancel()  # a second disconnect/shutdown cancellation must still join
        await asyncio.sleep(0)
        assert not task.done() and not closed
    if revoke:
        from harness_jobs.identity import ResolvedPrincipal
        from harness_jobs.recovery import request_cancellation

        async with c.connections.connect() as connection:
            operation_id = await connection.fetchval(
                "SELECT operation_id FROM harness_operations"
            )
            await request_cancellation(
                connection,
                operation_id=operation_id,
                principal=ResolvedPrincipal(
                    str(c.org_id),
                    str(c.workload_id),
                    "requester",
                    frozenset({"workspace:provision"}),
                ),
            )
    proceed.set()
    if response_timeout:
        from fastapi import HTTPException

        with pytest.raises(HTTPException) as error:
            await asyncio.wait_for(task, 15)
        assert error.value.status_code == 503
        assert "capacity request timed out" in error.value.detail
    else:
        with pytest.raises(asyncio.CancelledError):
            await asyncio.wait_for(task, 15)
    assert closed
    async with c.connections.connect() as connection:
        calls = await connection.fetch("SELECT * FROM harness_provider_call_intent")
        rows = await connection.fetch("SELECT * FROM controller_provider_requests")
        assert (
            await connection.fetchval(
                "SELECT reservation_state FROM harness_approval_consumption"
            )
            == "confirmed"
        )
    if stage == "before-intent":
        assert not calls and not rows and c.cloud.launches == 0
    elif revoke:
        assert len(calls) == len(rows) == 1
        assert rows[0]["request_id"] is None and c.cloud.launches == 0
    else:
        assert len(calls) == len(rows) == 1 and rows[0]["request_id"]
        assert c.cloud.launches == 1
        observed = await c.invoke()
        assert observed["requests"][0]["request_id"] == rows[0]["request_id"]
        await c.invoke("launch")
        assert c.cloud.launches == 1


@pytest.mark.parametrize("stage", ["before-intent", "final-verify", "provider-reply"])
async def test_native_capacity_cancellation_joins_submission(
    direct_run, monkeypatch, stage
):
    await interrupted_capacity(direct_run, monkeypatch, stage)


@pytest.mark.parametrize("nebius_run", ["nebius", "aws"], indirect=True)
@pytest.mark.parametrize("stage", ["before-intent", "final-verify", "provider-reply"])
async def test_hybrid_capacity_cancellation_joins_submission(
    nebius_run, monkeypatch, stage
):
    await interrupted_capacity(nebius_run, monkeypatch, stage)


@pytest.mark.parametrize("nebius_run", ["nebius", "aws"], indirect=True)
async def test_http_cancellation_does_not_override_native_cancellation(
    nebius_run, monkeypatch
):
    await interrupted_capacity(nebius_run, monkeypatch, "final-verify", revoke=True)


async def test_completion_respects_original_absolute_deadline():
    from app.services.capacity_submission import complete_submission

    stopped = asyncio.Event()

    async def pending():
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with pytest.raises(TimeoutError):
        await complete_submission(
            pending, deadline=datetime.now(UTC) + timedelta(milliseconds=10)
        )
    assert stopped.is_set()


async def test_submission_failure_is_not_retried_or_hidden():
    from app.services.capacity_submission import complete_submission

    calls = 0

    async def failed():
        nonlocal calls
        calls += 1
        raise OperationRefused("fixture provider unavailable")

    with pytest.raises(OperationRefused, match="fixture provider unavailable"):
        await complete_submission(
            failed, deadline=datetime.now(UTC) + timedelta(seconds=10)
        )
    assert calls == 1


@pytest.mark.parametrize("nebius_run", ["aws"], indirect=True)
@pytest.mark.parametrize("stage", ["final-verify", "provider-reply"])
async def test_real_response_timeout_leaves_original_handle_observable(
    nebius_run, monkeypatch, stage
):
    await interrupted_capacity(nebius_run, monkeypatch, stage, response_timeout=True)


@pytest.mark.parametrize("nebius_run", ["aws", "nebius"], indirect=True)
@pytest.mark.parametrize(
    "action", ["wireguard-node-0", "wireguard-gateway-0", "join-node-0"]
)
async def test_hybrid_action_reply_is_saved_before_cancelled_request_closes(
    nebius_run, monkeypatch, action
):
    import json

    c = nebius_run
    await c.invoke("launch")
    await c.invoke()
    for preceding in ["wireguard-node-0", "wireguard-gateway-0"]:
        if preceding == action:
            break
        await c.invoke(preceding)
        await c.invoke()
    reached, proceed = asyncio.Event(), asyncio.Event()
    closed = []
    aws = hybrid.IssueNebiusProvider.aws
    remember = Provider.remember
    verify = direct.Context.verify
    close = SkyPilot.aclose
    journalled = False

    async def remembered(self, call, plan, request_id=None, region=None):
        nonlocal journalled
        await remember(self, call, plan, request_id, region)
        if call.operation_kind == action and request_id is None:
            journalled = True

    async def verified(self, *args, **kwargs):
        if action == "wireguard-node-0" and journalled and not reached.is_set():
            reached.set()
            await proceed.wait()
        return await verify(self, *args, **kwargs)

    async def aws_reply(self, service, method, **kwargs):
        value = await aws(self, service, method, **kwargs)
        expected = (
            "send_command" if action == "wireguard-gateway-0" else "create_activation"
        )
        if action != "wireguard-node-0" and method == expected:
            reached.set()
            await proceed.wait()
        return value

    async def closed_client(self):
        closed.append(True)
        assert proceed.is_set()
        await close(self)

    monkeypatch.setattr(Provider, "remember", remembered)
    monkeypatch.setattr(direct.Context, "verify", verified)
    monkeypatch.setattr(hybrid.IssueNebiusProvider, "aws", aws_reply)
    monkeypatch.setattr(SkyPilot, "aclose", closed_client)
    before = (
        len(c.cloud.commands),
        c.cloud.actions.count("create_activation"),
        len(c.hybrid_requests),
    )
    task = asyncio.create_task(c.invoke(action))
    await asyncio.wait_for(reached.wait(), 15)
    task.cancel()
    await asyncio.sleep(0)
    assert not task.done() and not closed
    proceed.set()
    with pytest.raises(asyncio.CancelledError):
        await asyncio.wait_for(task, 15)
    assert closed
    async with c.connections.connect() as connection:
        row = await connection.fetchrow(
            "SELECT * FROM controller_provider_requests WHERE operation_kind=$1", action
        )
        assert row is not None and row["request_id"]
        raw = await connection.fetchval(
            "SELECT observation::text FROM controller_execution_accounting"
        )
        meta = json.loads(raw)[
            "aws_hybrid_execution" if c.aws_hybrid else "nebius_execution"
        ]
        assert meta["steps"][action]["request_id"] == row["request_id"]
        if action == "join-node-0":
            assert meta["activations"]["0"]["state"] == "created"
            assert meta["activations"]["0"]["activation_id"]
            assert "ActivationCode" not in raw
    counts = (
        len(c.cloud.commands),
        c.cloud.actions.count("create_activation"),
        len(c.hybrid_requests),
    )
    assert counts != before
    observed = await c.invoke()
    assert (
        next(item for item in observed["requests"] if item["action"] == action)[
            "request_id"
        ]
        == row["request_id"]
    )
    await c.invoke(action)
    assert (
        len(c.cloud.commands),
        c.cloud.actions.count("create_activation"),
        len(c.hybrid_requests),
    ) == counts


async def test_expired_completion_deadline_never_starts_submission():
    from app.services.capacity_submission import complete_submission

    async def forbidden():
        pytest.fail("expired original authority started a submission")

    with pytest.raises(TimeoutError):
        await complete_submission(
            forbidden, deadline=datetime.now(UTC) - timedelta(seconds=1)
        )
