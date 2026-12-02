"""#9710: the admin operation's completion signal is the reconciler's observed state, not the admission response.

Also #9710 R3: RoutedArm.cleanup() must always attempt the admin disable, even
when unsetting the per-user preference fails first -- the disable is the call
that actually releases the GPU node, and a failed preference call (e.g. an
expired test token) must not leave the module enabled.
"""

import json
from unittest.mock import patch

import pytest

from arms.smart_endpoint import (
    GatewaySession,
    RoutedArm,
    _admin_operation,
    _wait_for_observed,
)


class _FakeResponse:
    status = 200

    def __init__(self, body: dict):
        self._body = json.dumps(body).encode()

    def read(self) -> bytes:
        return self._body

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> bool:
        return False


def _session() -> GatewaySession:
    return GatewaySession(
        gateway_url="https://gateway.example.test/api",
        admin_token="admin-tok",
        test_token="test-tok",
    )


def test_a_pending_admission_is_not_a_failure_and_the_real_wait_is_on_observed_state():
    responses = iter(
        [
            _FakeResponse(
                {"id": "op1", "action": "enable", "status": "pending"}
            ),  # the POST
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "disabled",
                    "active_operation_id": "op1",
                }
            ),  # first poll: op1 still in flight
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "enabled",
                    "active_operation_id": None,
                }
            ),  # second poll: op1 no longer active
            _FakeResponse(
                {"id": "op1", "action": "enable", "status": "succeeded"}
            ),  # replay: op1's OWN record confirms it actually succeeded
        ]
    )
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        side_effect=lambda *a, **k: next(responses),
    ) as mocked:
        with patch("arms.smart_endpoint.time.sleep"):
            _admin_operation(_session(), "enable")
    assert mocked.call_count == 4


def test_a_stale_observed_match_does_not_count_while_the_new_operation_is_still_active():
    """#9710 F1: enabling an already-enabled endpoint.

    `observed` reflects only the last *succeeded* operation, so it already
    reads "enabled" from a previous run while the freshly admitted op2 is
    still pending. The original observed-only check returned on the very first
    poll, before op2 had finished; cleanup's disable then raced op2 and got
    HTTP 409. The wait must stay in the loop until op2 is no longer active.
    """
    responses = iter(
        [
            _FakeResponse(
                {"id": "op2", "action": "enable", "status": "pending"}
            ),  # the POST
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "enabled",  # stale: from the PREVIOUS successful enable
                    "active_operation_id": "op2",  # op2 itself is still running
                }
            ),
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "enabled",  # also stale-looking, but op2 is active
                    "active_operation_id": "op2",
                }
            ),
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "enabled",
                    "active_operation_id": None,
                }
            ),  # op2 no longer active
            _FakeResponse(
                {"id": "op2", "action": "enable", "status": "succeeded"}
            ),  # replay: op2's OWN record confirms it actually succeeded
        ]
    )
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        side_effect=lambda *a, **k: next(responses),
    ) as mocked:
        with patch("arms.smart_endpoint.time.sleep"):
            _admin_operation(_session(), "enable")
    # POST + all three polls + the replay: the two stale "observed=enabled"
    # polls were NOT accepted as completion while active_operation_id still
    # pointed at op2, and completion itself was confirmed by op2's own record.
    assert mocked.call_count == 5


def test_a_failed_reenable_is_not_mistaken_for_success_via_stale_observed():
    """#9710 F1-2 (second review pass): the exact repro the reviewer gave.

    Re-enabling an already-enabled endpoint admits op4, which itself fails
    (recovery_exhausted). active_operation_id clears to None, but `observed`
    still reads "enabled" -- stale from the EARLIER successful enable, not
    evidence that op4 succeeded. Checking observed==desired at that point
    returns a false success; RoutedArm.prepare() would then believe routing
    was enabled when it was not. Only replaying op4's own Idempotency-Key
    reveals its real, failed status.
    """
    responses = iter(
        [
            _FakeResponse(
                {"id": "op4", "action": "enable", "status": "pending"}
            ),  # the POST
            _FakeResponse(
                {
                    "desired": "enabled",
                    "observed": "enabled",  # stale: from the prior successful enable
                    "active_operation_id": None,  # op4 already concluded (fast failure)
                }
            ),
            _FakeResponse(
                {"id": "op4", "action": "enable", "status": "failed"}
            ),  # replay: op4's OWN record says it failed
        ]
    )
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        side_effect=lambda *a, **k: next(responses),
    ):
        with patch("arms.smart_endpoint.time.sleep"):
            with pytest.raises(ValueError, match="not succeeded"):
                _admin_operation(_session(), "enable")


def test_an_operation_that_concludes_without_reaching_desired_raises_not_hangs():
    """The operation_id=None fallback path (no Idempotency-Key to replay) still
    surfaces a stale-observed mismatch as an error immediately, rather than
    accepting it or waiting out the full poll timeout."""
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        return_value=_FakeResponse(
            {
                "desired": "enabled",
                "observed": "disabled",
                "active_operation_id": None,
            }
        ),
    ):
        with patch("arms.smart_endpoint.time.sleep"):
            with pytest.raises(ValueError, match="concluded without reaching"):
                _wait_for_observed(_session(), "enabled", "op3")


def test_an_immediately_failed_admission_raises_without_ever_polling():
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        return_value=_FakeResponse(
            {"id": "op1", "action": "enable", "status": "failed"}
        ),
    ) as mocked:
        with pytest.raises(ValueError, match="failed immediately"):
            _admin_operation(_session(), "enable")
    assert mocked.call_count == 1  # the POST only; no poll was attempted


def test_wait_for_observed_times_out_if_the_reconciler_never_catches_up(monkeypatch):
    from arms import smart_endpoint

    monkeypatch.setattr(smart_endpoint, "POLL_TIMEOUT_SECONDS", 0)
    with patch(
        "arms.smart_endpoint.urllib.request.urlopen",
        return_value=_FakeResponse({"desired": "enabled", "observed": "disabled"}),
    ):
        with pytest.raises(TimeoutError):
            _wait_for_observed(_session(), "enabled")


def _arm() -> RoutedArm:
    return RoutedArm(_session())


def test_cleanup_disables_after_a_successful_preference_unset():
    with (
        patch("arms.smart_endpoint._set_preference") as set_pref,
        patch("arms.smart_endpoint._admin_operation") as admin_op,
    ):
        _arm().cleanup()

    set_pref.assert_called_once()
    assert set_pref.call_args.kwargs["enabled"] is False
    admin_op.assert_called_once()
    assert admin_op.call_args[0][1] == "disable"


def test_cleanup_still_disables_when_the_preference_unset_fails_and_then_reraises_it():
    preference_error = ValueError("preference call failed: token expired")
    order: list[str] = []

    def _failing_preference(*args, **kwargs):
        order.append("preference")
        raise preference_error

    def _succeeding_disable(*args, **kwargs):
        order.append("disable")

    with (
        patch("arms.smart_endpoint._set_preference", side_effect=_failing_preference),
        patch("arms.smart_endpoint._admin_operation", side_effect=_succeeding_disable),
    ):
        with pytest.raises(ValueError, match="token expired"):
            _arm().cleanup()

    # The disable must still have been attempted even though the preference call failed first.
    assert order == ["preference", "disable"]


def test_cleanup_raises_an_exception_group_when_both_calls_fail():
    preference_error = ValueError("preference call failed")
    disable_error = TimeoutError("disable never reached observed=disabled")

    with (
        patch("arms.smart_endpoint._set_preference", side_effect=preference_error),
        patch("arms.smart_endpoint._admin_operation", side_effect=disable_error),
    ):
        with pytest.raises(ExceptionGroup) as excinfo:
            _arm().cleanup()

    assert excinfo.value.exceptions == (preference_error, disable_error)
