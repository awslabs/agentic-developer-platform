"""Bounded authored explanations from this flow's currently registered worker."""

import asyncio
import json
import os
from collections import deque
from datetime import datetime

import httpx
from botocore.exceptions import BotoCoreError, ClientError
from starlette.concurrency import run_in_threadpool

from src.activity.control_service import ControlError, ControlService, validate_control_destination

MAX_FRAME_BYTES = 16 * 1024
MAX_BYTES = 272 * 1024
MAX_EVENTS = 128
READ_SECONDS = 4


def explanation(raw, *, run_id, generation, token):
    lines = raw.decode("utf-8").splitlines()
    kinds = [line[7:] for line in lines if line.startswith("event: ")]
    data = [line[6:] for line in lines if line.startswith("data: ")]
    if len(kinds) != 1 or len(data) != 1:
        raise ValueError("Invalid explanation frame")
    kind, value = kinds[0], json.loads(data[0])
    if kind in {"reset", "heartbeat"}:
        return kind, None
    if kind not in {"explanation", "terminal"} or not isinstance(value, dict):
        raise ValueError("Invalid explanation kind")
    if (
        type(value.get("version")) is not int
        or value["version"] != 1
        or value.get("invocation_id") != run_id
        or type(value.get("generation")) is not int
        or value["generation"] != generation
        or type(value.get("sequence")) is not int
        or value["sequence"] < 1
        or not isinstance(value.get("timestamp"), str)
        or datetime.fromisoformat(value["timestamp"].replace("Z", "+00:00")).tzinfo is None
    ):
        raise ValueError("Explanation identity mismatch")
    if kind == "terminal":
        return kind, None
    payload = value.get("payload")
    if not isinstance(payload, dict) or not isinstance(payload.get("text"), str):
        raise ValueError("Invalid authored explanation")
    progress = payload.get("progress")
    if progress is not None and not isinstance(progress, dict):
        raise ValueError("Invalid progress metadata")
    category = progress.get("category") if isinstance(progress, dict) else "message"
    if category not in {"message", "plan", "tool"}:
        raise ValueError("Invalid progress category")
    # Explanations and assignment plans are public authored text. Raw tool
    # activity is unnecessary here and must not become a second transcript.
    if category == "tool":
        return kind, None
    return kind, {
        "sequence": value["sequence"],
        "timestamp": value["timestamp"],
        "category": category,
        "text": payload["text"].replace(token, "[redacted]")[:1800],
        "truncated": len(payload["text"]) > 1800,
    }


async def snapshot(control, target):
    validate_control_destination(target.address, target.port, env=control._env)
    address = f"[{target.address}]" if ":" in target.address else target.address
    owned = control._http_client is None
    client = control._http_client or httpx.AsyncClient(trust_env=False, follow_redirects=False)
    recent = deque(maxlen=5)
    plan, seen, total, buffer, gap = None, 0, 0, b"", False
    try:
        async with client.stream(
            "GET",
            f"http://{address}:{target.port}/agent/events",
            headers={"Authorization": "Bearer " + target.token, "X-Adp-Control-Generation": str(target.generation)},
            timeout=httpx.Timeout(1, connect=1),
            follow_redirects=False,
        ) as response:
            if response.status_code != 200 or response.headers.get("content-type", "").split(";")[0] != "text/event-stream":
                raise ValueError("Worker explanations unavailable")
            try:
                async for chunk in response.aiter_bytes():
                    total += len(chunk)
                    if total > MAX_BYTES:
                        raise ValueError("Oversized explanation history")
                    buffer += chunk
                    while b"\n\n" in buffer:
                        raw, buffer = buffer.split(b"\n\n", 1)
                        if len(raw) > MAX_FRAME_BYTES:
                            raise ValueError("Oversized explanation frame")
                        kind, event = explanation(raw, run_id=target.run_id, generation=target.generation, token=target.token)
                        gap |= kind == "reset"
                        if kind == "reset":
                            continue
                        if kind in {"heartbeat", "terminal"}:
                            return dict(status="observed", coverage="retained_history", history_gap=gap, plan=plan, recent=list(recent))
                        seen += 1
                        if seen > MAX_EVENTS:
                            raise ValueError("Too many explanation events")
                        if event and event["category"] == "plan":
                            plan = event
                        elif event:
                            recent.append(event)
                    if len(buffer) > MAX_FRAME_BYTES:
                        raise ValueError("Oversized explanation frame")
            except httpx.ReadTimeout:
                # The listener stays open after replay. An idle read ends this
                # snapshot; it does not establish full history or worker exit.
                if buffer or not seen:
                    raise
            if buffer:
                raise ValueError("Incomplete explanation frame")
        return dict(status="observed", coverage="retained_history", history_gap=gap, plan=plan, recent=list(recent))
    finally:
        if owned:
            await client.aclose()


async def read_worker_explanations(flow, run_id):
    """run_id is selected from the current node's verified activity, never model input."""
    from src.agentauth.routes import get_agent_runtime

    if not run_id:
        return dict(status="unavailable", reason="No verified active worker")
    runtime = get_agent_runtime()
    control = ControlService(authority_store=runtime.store)
    config = os.environ if control._env is None else control._env
    try:
        if config.get("FEATURE_AGENT_EXPLANATIONS_ENABLED") != "true":
            raise ValueError("Explanations disabled")
        control.require_enabled()
        async with asyncio.timeout(READ_SECONDS):
            record = await run_in_threadpool(runtime.store.authority.load_execution, invocation_id=run_id, tenant_id=flow.org_id)
            if record is None or record.flow_id != flow.id:
                raise ValueError("Worker flow changed")
            registration = await run_in_threadpool(runtime.store._read, f"TENANT#{flow.org_id}", f"REG#{run_id}#{record.current_attempt}")
            generation = int(registration["generation"]["N"])
            target = await control._resolve_agent_target(run_id=run_id, tenant_id=flow.org_id, generation=generation)
            if target.is_terminal or control.unavailable_reason(target):
                raise ValueError("Worker unavailable")
            result = await snapshot(control, target)
            current = await control._resolve_agent_target(run_id=run_id, tenant_id=flow.org_id, generation=generation)
            if current != target:
                raise ValueError("Worker registration changed")
            return dict(run_id=run_id, generation=generation, **result)
    except (BotoCoreError, ClientError, ControlError, httpx.HTTPError, TimeoutError, ValueError, KeyError, TypeError):
        # Never return private destinations, credentials, upstream bodies or an
        # old generation's text after a failed identity/transport check.
        return dict(status="unavailable", reason="Current worker explanations could not be verified")
