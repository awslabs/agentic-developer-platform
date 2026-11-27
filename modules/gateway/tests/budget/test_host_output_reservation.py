"""Ordinary Dev Box output limits reach admission without changing forwarded bytes."""

import json
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from unittest.mock import AsyncMock

import pytest

from src.budget.enforcement_middleware import BudgetEnforcementMiddleware
from src.budget.enforcement_service import BudgetEnforcementService
from src.budget.host_model_request import HOST_BODY_BYTES
from src.shared.schemas.auth import TokenContext
from src.shared.schemas.budget import EnforcementResult

MODEL = "global.anthropic.claude-sonnet-5"


def context(**overrides):
    return TokenContext(
        user_id="host",
        org_id="test-org",
        team_id="",
        department_id="",
        is_admin=False,
        expires_at=datetime.now(UTC) + timedelta(hours=1),
        **{"account_type": "service", "auth_source": "iam", "requires_host_identity": True, **overrides},
    )


async def exercise(payload, *, path=None, caller=None, frames=None, content_length=None, cap=None, off=False):
    body = payload if isinstance(payload, bytes) else json.dumps(payload).encode()
    source_frames = frames or [
        {"type": "http.request", "body": body[:7], "more_body": True},
        {"type": "http.request", "body": body[7:], "more_body": False},
    ]
    remaining = iter(source_frames)
    seen, sent, estimates = [], [], []
    service = BudgetEnforcementService()
    service.prepare_enforcement_context = AsyncMock(return_value=None)
    service.reconcile_reservation = AsyncMock()

    async def check(caller, estimate, **kwargs):
        estimates.append(estimate)
        return EnforcementResult(allowed=cap is None or estimate <= cap, deny_reason="budget_exceeded")

    service.check_budget_hierarchy = AsyncMock(side_effect=check)

    async def receive():
        return next(remaining, {"type": "http.disconnect"})

    async def app(scope, read, send):
        scope["state"]["token_context"]._budget_provider_started = True
        while True:
            message = await read()
            seen.append(message)
            if not message.get("more_body", False):
                break
        await send({"type": "http.response.start", "status": 200, "headers": []})
        await send({"type": "http.response.body", "body": b"ok"})

    caller = caller or context()
    caller._budget_enforcement_enabled = not off
    scope = {
        "type": "http",
        "method": "POST",
        "path": path or f"/model/{MODEL}/invoke",
        "headers": [],
        "state": {"token_context": caller, "request_id": "test-request"},
    }
    if content_length is not None:
        scope["headers"] = [(b"content-length", str(content_length).encode())]
    await BudgetEnforcementMiddleware(app, service)(scope, receive, AsyncMock(side_effect=sent.append))
    status = next((item["status"] for item in sent if item["type"] == "http.response.start"), None)
    return status, seen, source_frames, estimates, service


@pytest.mark.parametrize("suffix", ["invoke", "invoke-with-response-stream"])
@pytest.mark.parametrize("content_length", [None, 1, 999999999])
async def test_full_output_bound_and_actual_size_are_reserved_with_exact_frame_replay(suffix, content_length):
    payload = {"max_tokens": 32000, "messages": [{"role": "user", "content": "hello"}]}
    status, seen, frames, estimates, service = await exercise(payload, path=f"/model/{MODEL}/{suffix}", content_length=content_length)
    assert status == 200 and seen == frames
    expected = service._pricing.calculate_cost(MODEL, len(json.dumps(payload).encode()) // 4, 32000)
    assert estimates == [expected]
    assert expected >= Decimal("0.32")


async def test_small_explicit_output_fits_where_default_host_ceiling_is_denied():
    small = await exercise({"max_tokens": 64, "messages": []}, cap=Decimal("0.10"))
    large = await exercise({"max_tokens": 32000, "messages": []}, cap=Decimal("0.10"))
    assert small[0] == 200 and small[1]
    assert large[0] == 402 and not large[1]
    assert small[3][0] < Decimal("0.10") < large[3][0]


@pytest.mark.parametrize(
    "payload",
    [
        b"broken",
        [],
        {},
        {"max_tokens": None},
        {"max_tokens": True},
        {"max_tokens": "64"},
        {"max_tokens": 0},
        {"max_tokens": -1},
        {"max_tokens": 1.5},
        {"max_tokens": 32001},
    ],
)
async def test_unbounded_or_invalid_host_requests_never_reserve_or_dispatch(payload):
    status, seen, _, estimates, service = await exercise(payload)
    assert status == 400 and not seen and not estimates
    service.check_budget_hierarchy.assert_not_awaited()


async def test_oversize_body_and_disconnect_never_dispatch():
    large = await exercise(b"x" * (HOST_BODY_BYTES + 1))
    assert large[0] == 413 and not large[1] and not large[3]
    disconnected = await exercise(b"", frames=[{"type": "http.disconnect"}])
    assert disconnected[0] is None and not disconnected[1] and not disconnected[3]


@pytest.mark.parametrize(
    "caller,path,off",
    [
        (context(account_type="human", auth_source="jwt", requires_host_identity=False), f"/model/{MODEL}/invoke", False),
        (context(auth_source="jwt"), f"/model/{MODEL}/invoke", False),
        (context(account_type="human"), f"/model/{MODEL}/invoke", False),
        (context(requires_host_identity=False), f"/model/{MODEL}/invoke", False),
        (context(), "/openai/v1/responses", False),
        (context(), f"/model/{MODEL}/invoke", True),
    ],
)
async def test_other_routes_callers_and_disabled_enforcement_keep_existing_behavior(caller, path, off):
    status, seen, frames, estimates, _ = await exercise(b"unparsed-original", caller=caller, path=path, off=off)
    assert status == 200 and seen == frames
    assert estimates == [Decimal(0) if off else Decimal("0.05")]
