"""The Smart Endpoint's four arms for the evaluation harness (#9710).

Reuses exactly the gateway calls `modules/smart-gateway/endpoint/scripts/live_verify.py`
already uses: `PUT /me/smart-endpoint` for the per-user preference, admin
`POST /admin/smart-endpoint/operations` to enable/disable the module, and the
native `POST /model/{id}/invoke` path for the actual completion.

Four arms, built from two primitives:

- `PinnedArm("opus")` / `PinnedArm("sonnet")` / `PinnedArm("haiku")`: opts the
  test principal out of the Smart Endpoint and requests one tier directly.
  Resolve_model_family_from_classification short-circuits on a disabled
  observed state before reading any preference, so these are correct whether
  or not another arm left the module globally enabled.
- `RoutedArm()`: enables the module, opts the test principal in, and always
  *requests* the cheapest tier (Haiku) -- exactly what a real caller who never
  thinks about tiers would send -- letting the classifier decide what actually
  answers. This is the arm whose pass rate and cost are compared against the
  three pinned arms.
"""

from __future__ import annotations

import json
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from dataclasses import dataclass

from harness import Answer, Task

TIER_MODELS = {
    "haiku": "claude-haiku-4-5",
    "sonnet": "claude-sonnet-5",
    "opus": "claude-opus-5",
}
MAX_TOKENS = 1024
REQUEST_TIMEOUT_SECONDS = 60
POLL_TIMEOUT_SECONDS = 900  # a cold GPU node plus model load took ~6 min in integration-test; live_verify.py allows the same 900s


def _prompt(task: Task, *, retry_hint: str | None) -> str:
    text = (
        f"{task.instructions}\n\n"
        "Complete this stub exactly. Return only the finished Python file in a single "
        f"```python code block, no explanation:\n\n```python\n{task.stub}\n```"
    )
    if retry_hint:
        text += f"\n\nYour previous attempt failed these tests:\n{retry_hint}\n\nFix it and return the complete corrected file the same way."
    return text


def _request(
    url: str,
    *,
    method: str = "GET",
    token: str,
    body: dict | None = None,
    extra_headers: dict | None = None,
) -> dict:
    data = json.dumps(body).encode() if body is not None else None
    headers = {"Authorization": f"Bearer {token}"}
    if data is not None:
        headers["Content-Type"] = "application/json"
    headers.update(extra_headers or {})
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(
            request, timeout=REQUEST_TIMEOUT_SECONDS
        ) as response:  # noqa: S310 - fixed https gateway URL
            return json.loads(response.read() or b"{}")
    except urllib.error.HTTPError as error:
        raise ValueError(
            f"{method} {url} -> HTTP {error.code}: {error.read()[:500]!r}"
        ) from error


@dataclass(frozen=True)
class GatewaySession:
    """The gateway base URL plus the two tokens a Smart Endpoint arm needs."""

    gateway_url: str
    admin_token: str
    test_token: str

    def preference_url(self) -> str:
        return self.gateway_url.rstrip("/") + "/me/smart-endpoint"

    def invoke_url(self, model_id: str) -> str:
        return (
            self.gateway_url.rstrip("/")
            + "/model/"
            + urllib.parse.quote(model_id, safe="")
            + "/invoke"
        )

    def admin_operations_url(self) -> str:
        return self.gateway_url.rstrip("/") + "/admin/smart-endpoint/operations"

    def admin_status_url(self) -> str:
        return self.gateway_url.rstrip("/") + "/admin/smart-endpoint"


def _set_preference(session: GatewaySession, enabled: bool) -> None:
    preference = _request(
        session.preference_url(),
        method="PUT",
        token=session.test_token,
        body={"persona_key": "claude-code", "enabled": enabled},
    )
    if preference.get("enabled") is not enabled:
        raise ValueError(
            f"Preference did not take effect: expected enabled={enabled}, got {preference}"
        )


def _admin_operation(session: GatewaySession, action: str) -> None:
    """Admit the operation, then wait for *this exact operation's own* terminal status.

    The admission response is a SmartEndpointOperation: status is "pending"
    immediately after admission (the reconciler has not run yet), "succeeded"
    on completion, or "failed"/"unknown" on a real problem. The Idempotency-Key
    used to admit it is kept so the wait can replay it later -- re-POSTing
    `/admin/smart-endpoint/operations` with that same key returns the stored
    OperationResponse for this exact operation id, independent of anything
    else that has happened since (confirmed against
    modules/gateway/src/admin/smart_endpoint/routes.py's `replay()` path).
    """
    idempotency_key = str(uuid.uuid4())
    result = _request(
        session.admin_operations_url(),
        method="POST",
        token=session.admin_token,
        body={"action": action},
        extra_headers={"Idempotency-Key": idempotency_key},
    )
    if result.get("status") in {"failed", "unknown"}:
        raise ValueError(f"admin {action} failed immediately: {result}")
    _wait_for_observed(
        session,
        "enabled" if action == "enable" else "disabled",
        result.get("id"),
        idempotency_key=idempotency_key,
        action=action,
    )


def _wait_for_observed(
    session: GatewaySession,
    desired: str,
    operation_id: str | None = None,
    *,
    idempotency_key: str | None = None,
    action: str | None = None,
) -> None:
    """Wait for `operation_id` itself to conclude, then verify it actually succeeded.

    Two layers of staleness, both found by review of #9710, both reproduced
    concretely:

    1. `observed` reflects only the most recent *successfully completed*
       operation -- not the one just admitted. If the endpoint was already
       `enabled` and this call re-admits another `enable`, `observed` can
       already read `"enabled"` from that earlier operation while the brand
       new one is still `pending`. Checking `observed` alone returned on
       exactly that stale match before the new operation had actually
       finished (`RoutedArm.cleanup()`'s `disable` then raced the still-active
       `enable` and got HTTP 409, leaving the endpoint enabled). Fixed by
       keying the wait on `active_operation_id` first: stay in the loop for
       as long as it still equals `operation_id`, regardless of `observed`.

    2. Once `operation_id` is no longer the active one, it has reached a
       terminal state -- but `observed` STILL doesn't distinguish "this
       operation succeeded" from "this operation failed, but observed is
       stale from the PREVIOUS successful operation" (e.g. a redundant
       `enable` on an already-enabled endpoint that itself fails via
       `recovery_exhausted`: `active_operation_id` clears, yet `observed`
       still reads `"enabled"` from before). Checking `desired == observed`
       at that point returned a false success. Fixed by replaying the
       admission's own Idempotency-Key once the operation is no longer
       active, which returns THIS operation's own `status` field directly
       (`succeeded` / `failed` / still `pending`/`unknown` if it fell out of
       `active_operation_id` only momentarily) -- the one source of truth for
       what actually happened to the operation this call admitted.

    `operation_id=None` (and therefore no `idempotency_key`/`action`) keeps
    the original un-keyed behavior -- checks `observed` on every poll, no
    operation tracking at all -- for a caller with no operation id to tie the
    wait to.
    """
    deadline = time.monotonic() + POLL_TIMEOUT_SECONDS
    while time.monotonic() < deadline:
        status = _request(session.admin_status_url(), token=session.admin_token)
        if (
            operation_id is not None
            and status.get("active_operation_id") == operation_id
        ):
            time.sleep(5)
            continue
        if operation_id is not None and idempotency_key is not None:
            operation = _request(
                session.admin_operations_url(),
                method="POST",
                token=session.admin_token,
                body={"action": action},
                extra_headers={"Idempotency-Key": idempotency_key},
            )
            op_status = operation.get("status")
            if op_status == "succeeded":
                return
            if op_status in {"failed", "unknown"}:
                raise ValueError(
                    f"operation {operation_id!r} concluded with "
                    f"status={op_status!r}, not succeeded: {operation}"
                )
            # Fell out of active_operation_id only momentarily; the
            # operation's own record still says it's in flight. Keep waiting.
            time.sleep(5)
            continue
        if status.get("observed") == desired:
            return
        if operation_id is not None:
            raise ValueError(
                f"operation {operation_id!r} concluded without reaching "
                f"observed={desired!r}: {status}"
            )
        time.sleep(5)
    raise TimeoutError(
        f"Smart Endpoint did not reach observed={desired!r} within {POLL_TIMEOUT_SECONDS}s"
    )


def _invoke(
    session: GatewaySession, model_id: str, task: Task, *, retry_hint: str | None
) -> Answer:
    payload = {
        "anthropic_version": "bedrock-2023-05-31",
        "max_tokens": MAX_TOKENS,
        "messages": [{"role": "user", "content": _prompt(task, retry_hint=retry_hint)}],
    }
    try:
        response = _request(
            session.invoke_url(model_id),
            method="POST",
            token=session.test_token,
            body=payload,
        )
    except ValueError as error:
        return Answer(
            code="",
            model_id=None,
            input_tokens=0,
            output_tokens=0,
            raw_detail=str(error),
        )
    text = "".join(
        block.get("text", "")
        for block in response.get("content", [])
        if block.get("type") == "text"
    )
    usage = response.get("usage") or {}
    return Answer(
        code=text,
        model_id=response.get("model"),
        input_tokens=int(usage.get("input_tokens", 0)),
        output_tokens=int(usage.get("output_tokens", 0)),
    )


class PinnedArm:
    """Opts the test principal out of the Smart Endpoint and requests one tier directly."""

    def __init__(self, tier: str, session: GatewaySession):
        if tier not in TIER_MODELS:
            raise ValueError(
                f"Unknown tier {tier!r}; choose one of {sorted(TIER_MODELS)}"
            )
        self.tier = tier
        self.name = f"{tier}-only"
        self.session = session

    def prepare(self) -> None:
        _set_preference(self.session, enabled=False)

    def answer(self, task: Task, *, retry_hint: str | None = None) -> Answer:
        return _invoke(
            self.session, TIER_MODELS[self.tier], task, retry_hint=retry_hint
        )


class RoutedArm:
    """Enables the Smart Endpoint, opts the test principal in, and always requests the cheapest tier."""

    name = "routed"

    def __init__(self, session: GatewaySession, *, requested_tier: str = "haiku"):
        self.session = session
        self.requested_model = TIER_MODELS[requested_tier]

    def prepare(self) -> None:
        _admin_operation(self.session, "enable")
        _set_preference(self.session, enabled=True)

    def cleanup(self) -> None:
        """Always attempt the global disable, even when unsetting the preference itself fails.

        A failed preference call (e.g. an expired test token) must not leave
        the module enabled -- the admin token is independent and the disable
        is the one that actually releases the GPU node.
        """
        preference_error: Exception | None = None
        try:
            _set_preference(self.session, enabled=False)
        except Exception as error:  # noqa: BLE001 - must not skip the disable attempt below
            preference_error = error
        try:
            _admin_operation(self.session, "disable")
        except Exception as disable_error:
            if preference_error is not None:
                raise ExceptionGroup(
                    "Smart Endpoint cleanup failed: both the preference unset and the admin disable failed",
                    [preference_error, disable_error],
                ) from disable_error
            raise
        if preference_error is not None:
            raise preference_error

    def answer(self, task: Task, *, retry_hint: str | None = None) -> Answer:
        return _invoke(self.session, self.requested_model, task, retry_hint=retry_hint)


def build_arms(session: GatewaySession) -> dict[str, object]:
    """The harness's own four named arms, in a stable report order."""
    return {
        "haiku-only": PinnedArm("haiku", session),
        "sonnet-only": PinnedArm("sonnet", session),
        "opus-only": PinnedArm("opus", session),
        "routed": RoutedArm(session),
    }
