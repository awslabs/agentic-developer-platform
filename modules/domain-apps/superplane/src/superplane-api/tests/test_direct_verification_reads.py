"""Repeated authority reads share one verification, never a later effect check."""

import asyncio
import contextvars
import logging
from types import SimpleNamespace

import httpx
import pytest

from app.adapters.operation_dispatch import (
    ProducerRefusedError,
    ProducerTransport,
    verification_reads,
)
from app.services.direct_execution import Context


@pytest.fixture
async def producer(monkeypatch):
    calls = []
    state = SimpleNamespace(status=200, body={"nested": {"active": True}}, error=None)

    async def respond(request):
        calls.append(request)
        if state.error:
            raise state.error
        return httpx.Response(state.status, json=state.body)

    client = httpx.AsyncClient(transport=httpx.MockTransport(respond))
    transport = ProducerTransport(
        "https://producer.example.invalid", "us-east-1", client=client
    )
    monkeypatch.setattr(transport, "_headers", lambda *_: {"Authorization": "secret"})
    yield SimpleNamespace(transport=transport, calls=calls, state=state)
    await transport.aclose()


async def test_exact_reads_are_independent_copies_and_outside_scope_is_fresh(producer):
    post = producer.transport.post
    with verification_reads():
        first = await post("/issue-admission", {"run_credential": "secret"})
        first["nested"]["active"] = False
        second = await post("/issue-admission", {"run_credential": "secret"})
        assert second == {"nested": {"active": True}}
        assert len(producer.calls) == 1
    await post("/issue-admission", {"run_credential": "secret"})
    await post("/issue-admission", {"run_credential": "secret"})
    assert len(producer.calls) == 3


async def test_payload_transport_denial_mode_and_route_never_alias(
    producer, monkeypatch
):
    other = ProducerTransport(
        "https://other.example.invalid", "us-east-1", client=producer.transport.client
    )
    monkeypatch.setattr(other, "_headers", lambda *_: {})
    with verification_reads():
        for payload in ({"subject": "a"}, {"subject": "b"}):
            await producer.transport.post("/current-identity", payload)
        await producer.transport.post(
            "/current-identity", {"subject": "a"}, distinguish_denial=True
        )
        await other.post("/current-identity", {"subject": "a"})
        await producer.transport.post("/issue-admission", {"subject": "a"})
        for _ in range(2):
            await producer.transport.post("/dispatch", {"subject": "a"})
    assert len(producer.calls) == 7


@pytest.mark.parametrize(
    "status,body,error",
    [
        (403, {}, None),
        (503, {}, None),
        (200, [], None),
        (200, {}, httpx.ReadTimeout("private error")),
    ],
)
async def test_denial_error_and_invalid_answer_never_cached(
    producer, status, body, error
):
    producer.state.status, producer.state.body, producer.state.error = (
        status,
        body,
        error,
    )
    expected = (
        ProducerRefusedError
        if status == 403
        else (httpx.ReadTimeout if error else RuntimeError)
    )
    with verification_reads():
        for _ in range(2):
            with pytest.raises(expected):
                await producer.transport.post(
                    "/issue-admission", {}, distinguish_denial=True
                )
    assert len(producer.calls) == 2


async def test_context_verify_reuses_nested_checks_but_next_phase_sees_revocation(
    producer,
):
    # Exercise the actual Context.verify boundary and transport, with repeated
    # upstream reads standing in for nested principal/Product/approver readers.
    context = object.__new__(Context)
    context.record = SimpleNamespace(operation_id="original-operation")

    async def current_checks(*args, **kwargs):
        for _ in range(3):
            await producer.transport.post(
                "/issue-admission",
                {"run_credential": "secret"},
                distinguish_denial=True,
            )
            await producer.transport.post(
                "/current-identity", {"subject": "root"}, distinguish_denial=True
            )
        return "verified"

    context._verify = current_checks
    assert await context.verify() == "verified"
    assert len(producer.calls) == 2
    producer.state.status = 403
    with pytest.raises(ProducerRefusedError):
        await context.verify()
    assert len(producer.calls) == 3
    # No successful answer escapes a failed verification into the next call.
    producer.state.status = 200
    assert await context.verify() == "verified"
    assert len(producer.calls) == 5


async def test_concurrent_verifications_and_nested_scopes_are_isolated(producer):
    reached = asyncio.Queue()
    proceed = asyncio.Event()

    async def verify():
        with verification_reads():
            await producer.transport.post("/current-identity", {})
            await reached.put(True)
            await proceed.wait()
            await producer.transport.post("/current-identity", {})

    tasks = [asyncio.create_task(verify()) for _ in range(2)]
    await reached.get()
    await reached.get()
    assert len(producer.calls) == 2
    proceed.set()
    await asyncio.gather(*tasks)
    assert len(producer.calls) == 2
    with verification_reads():
        await producer.transport.post("/current-identity", {})
        with verification_reads():
            await producer.transport.post("/current-identity", {})
        await producer.transport.post("/current-identity", {})
    assert len(producer.calls) == 4


async def test_inherited_child_and_captured_context_cannot_outlive_scope(producer):
    proceed = asyncio.Event()

    async def inherited():
        await proceed.wait()
        await producer.transport.post("/current-identity", {})

    with verification_reads():
        await producer.transport.post("/current-identity", {})
        captured = contextvars.copy_context()
        child = asyncio.create_task(inherited())
    producer.state.status = 403
    proceed.set()
    with pytest.raises(RuntimeError):
        await child
    # Context.run executes a callback in the old Context; constructing a coroutine
    # does not execute it there. Explicit task context checks that retained scope.
    with pytest.raises(RuntimeError):
        await asyncio.create_task(
            producer.transport.post("/current-identity", {}), context=captured
        )
    assert len(producer.calls) == 3


async def test_cancellation_clears_scope_and_logs_no_payload(producer, caplog):
    context = object.__new__(Context)
    context.record = SimpleNamespace(operation_id="original-operation")

    async def cancelled(*args, **kwargs):
        await producer.transport.post(
            "/issue-admission", {"run_credential": "private-token"}
        )
        raise asyncio.CancelledError

    context._verify = cancelled
    with caplog.at_level(logging.INFO):
        with pytest.raises(asyncio.CancelledError):
            await context.verify()
    producer.state.status = 403
    with pytest.raises(RuntimeError):
        await producer.transport.post(
            "/issue-admission", {"run_credential": "private-token"}
        )
    assert len(producer.calls) == 2
    assert "stage=/issue-admission" in caplog.text
    assert "stage=current_authority" in caplog.text
    assert "original-operation" in caplog.text
    assert "duration_ms=" in caplog.text
    assert "private-token" not in caplog.text
    assert "secret" not in caplog.text
