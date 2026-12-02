import json
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest

from src.activity.control_service import ControlError, ControlTarget
from src.orchestration import supervisor_activity as subject


def event(sequence=1, *, text="Keep this in README", category="message", **changes):
    value = dict(
        version=1,
        invocation_id="run",
        generation=2,
        sequence=sequence,
        timestamp="2026-11-26T19:00:00Z",
        payload={"text": text, "progress": {"category": category}},
    )
    value.update(changes)
    return ("event: explanation\ndata: " + json.dumps(value) + "\n\n").encode()


@pytest.fixture
def target():
    return ControlTarget(
        run_id="run",
        arrived_at="now",
        status="in_progress",
        address="10.1.2.3",
        port=8765,
        token="private-token",
        generation=2,
        token_expires_at="2099-01-01T00:00:00Z",
    )


def control_for(content, target):
    def handler(request):
        assert str(request.url) == "http://10.1.2.3:8765/agent/events"
        assert request.headers["Authorization"] == "Bearer " + target.token
        assert request.headers["X-Adp-Control-Generation"] == "2"
        return httpx.Response(200, headers={"Content-Type": "text/event-stream"}, content=content)

    return SimpleNamespace(
        _env={"AGENT_CONTROL_CLUSTER_POD_CIDRS": "10.0.0.0/8", "AGENT_CONTROL_PORT": "8765"},
        _http_client=httpx.AsyncClient(transport=httpx.MockTransport(handler)),
    )


async def test_retained_plan_and_recent_explanations_exclude_tools_and_credentials(target):
    data = event(category="plan", text="README or generator? private-token") + event(2, category="tool", text="private command")
    data += b"".join(event(n, text="Message " + str(n)) for n in range(3, 12))
    control = control_for(data, target)
    async with control._http_client:
        result = await subject.snapshot(control, target)
    assert result["status"] == "observed" and result["coverage"] == "retained_history"
    assert result["plan"]["text"] == "README or generator? [redacted]"
    assert [x["sequence"] for x in result["recent"]] == [7, 8, 9, 10, 11]
    assert "private command" not in json.dumps(result)


@pytest.mark.parametrize("changes", [{"invocation_id": "other"}, {"generation": 3}, {"timestamp": "2026-11-26"}, {"sequence": True}])
async def test_foreign_or_malformed_event_discards_history(target, changes):
    control = control_for(event() + event(**{"sequence": 2, **changes}), target)
    async with control._http_client:
        with pytest.raises(ValueError):
            await subject.snapshot(control, target)


@pytest.mark.parametrize(
    "data",
    [b"x" * (subject.MAX_FRAME_BYTES + 1), event(text="x" * subject.MAX_FRAME_BYTES), b"x" * (subject.MAX_BYTES + 1)],
    ids=["unterminated", "frame", "history"],
)
async def test_untrusted_history_is_bounded(target, data):
    control = control_for(data, target)
    async with control._http_client:
        with pytest.raises(ValueError):
            await subject.snapshot(control, target)


async def test_history_gap_is_explicit(target):
    control = control_for(b"event: reset\ndata: {}\n\n" + event(), target)
    async with control._http_client:
        assert (await subject.snapshot(control, target))["history_gap"] is True


@pytest.mark.parametrize("address", ["169.254.169.254", "example.com", "127.0.0.1"])
async def test_destination_validation_precedes_transport(target, address):
    control = control_for(event(), target)
    async with control._http_client:
        with pytest.raises(ControlError):
            await subject.snapshot(control, replace(target, address=address))


@pytest.mark.parametrize("mismatch", [None, "flow", "generation", "registration", "deadline"])
async def test_current_flow_and_worker_registration_bound_the_read(monkeypatch, target, mismatch):
    flow = SimpleNamespace(id="flow", org_id="tenant")
    record = SimpleNamespace(flow_id="other" if mismatch == "flow" else "flow", current_attempt=1)
    store = SimpleNamespace(authority=SimpleNamespace(load_execution=Mock(return_value=record)), _read=Mock(return_value={"generation": {"N": "2"}}))
    control = SimpleNamespace(
        _env={"FEATURE_AGENT_EXPLANATIONS_ENABLED": "true"},
        require_enabled=Mock(),
        unavailable_reason=Mock(return_value=None),
        _resolve_agent_target=AsyncMock(return_value=target),
    )
    if mismatch == "generation":
        control._resolve_agent_target.side_effect = ControlError(404, "private registration detail")
    if mismatch == "registration":
        control._resolve_agent_target.side_effect = [target, replace(target, generation=3)]
    monkeypatch.setattr("src.agentauth.routes.get_agent_runtime", lambda: SimpleNamespace(store=store))
    monkeypatch.setattr(subject, "ControlService", lambda **_: control)
    reader = AsyncMock(return_value={"status": "observed", "recent": [{"text": "Choose the README"}]})
    if mismatch == "deadline":
        import asyncio

        async def wait_forever(*_):
            await asyncio.Event().wait()

        reader.side_effect = wait_forever
        monkeypatch.setattr(subject, "READ_SECONDS", 0.01)
    monkeypatch.setattr(subject, "snapshot", reader)
    result = await subject.read_worker_explanations(flow, "run")
    assert result["status"] == ("observed" if mismatch is None else "unavailable")
    if mismatch:
        assert "Choose the README" not in json.dumps(result)
    if mismatch in {"flow", "generation"}:
        reader.assert_not_awaited()
    if mismatch is None:
        control._resolve_agent_target.assert_awaited_with(run_id="run", tenant_id="tenant", generation=2)
        store._read.assert_called_once_with("TENANT#tenant", "REG#run#1")


@pytest.mark.parametrize("prefix", [event(), event() + b"event: explan", b""], ids=["replay", "partial", "empty"])
async def test_idle_stream_preserves_only_complete_verified_replay(target, prefix):
    class Replay(httpx.AsyncByteStream):
        closed = False

        async def __aiter__(self):
            yield prefix
            raise httpx.ReadTimeout("idle")

        async def aclose(self):
            self.closed = True

    stream = Replay()
    control = control_for(b"", target)
    await control._http_client.aclose()
    control._http_client = httpx.AsyncClient(
        transport=httpx.MockTransport(lambda _: httpx.Response(200, headers={"Content-Type": "text/event-stream"}, stream=stream))
    )
    async with control._http_client:
        if prefix == event():
            assert (await subject.snapshot(control, target))["recent"][0]["text"] == "Keep this in README"
        else:
            with pytest.raises(httpx.ReadTimeout):
                await subject.snapshot(control, target)
    assert stream.closed


async def test_full_retained_history_plus_reset_remains_readable(target):
    data = b"event: reset\ndata: {}\n\n" + b"".join(event(n) for n in range(1, 129))
    control = control_for(data, target)
    async with control._http_client:
        result = await subject.snapshot(control, target)
    assert result["history_gap"] and len(result["recent"]) == 5


async def test_unterminated_eof_is_not_valid_evidence(target):
    control = control_for(event() + b"event: partial", target)
    async with control._http_client:
        with pytest.raises(ValueError):
            await subject.snapshot(control, target)
