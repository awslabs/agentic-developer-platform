"""#10260 Gap 1: `recover_once` must stop retrying an operation once its bound
approval has expired, instead of redispatching it forever.

## What was actually happening

`recover_once` redispatches any operation whose lease looks abandoned on a 90s
cooldown, with no check on whether the approval that was supposed to authorize the
redispatch had already expired. Every such redispatch was refused by the gateway
(`evaluate_approval`'s own expiry step,
`modules/harness/jobs/harness_jobs/approval.py:428-431`), so the loop never stopped
on its own. Confirmed live: at least 9 distinct operations were still being retried
hours after expiry, each producing a full traceback, all landing on the same SQS
dispatch queue (284 messages deep, behind a `maxReplicaCount=1` worker) -- crowding
out brand-new, validly-approved operations.

## What these tests pin

1. An operation whose approval already expired is never redispatched, is flagged
   with `cancel_requested_at` (the existing first-class "stop this operation"
   mechanism, reused rather than reinvented), and the stop is logged once at
   ERROR -- distinct from the existing 90s-cooldown WARNING -- and not repeated on
   a second pass.
2. A still-valid approval's operation, with a genuinely abandoned (expired) lease,
   is recovered and redispatched exactly as before. This is the regression guard:
   the fix narrows the forever-retry case to *expired approval* specifically, and
   must not touch the legitimate crash-recovery path.
"""

import logging
import os
from datetime import UTC, datetime, timedelta

from tests.test_operation_dispatch_postgres import dispatch as dispatch  # noqa: F401
from tests.test_operation_dispatch_postgres import execution_lease
from tests.test_operation_settlement_postgres import (
    installation_postgres_url as installation_postgres_url,  # noqa: F401
)
from tests.test_operation_settlement_postgres import ledger as ledger  # noqa: F401
from tests.test_operation_settlement_postgres import postgres_available
from tests.test_operation_settlement_postgres import settlement as settlement  # noqa: F401

pytestmark = [] if os.environ.get("CI") else postgres_available


async def _seed_approval(dispatch, *, expires_at):
    """Insert the `operation_approvals` row `harness_approval_consumption` points at.

    Real admission always has one -- `ApprovalService.issue`/`.decide` write it
    before `admit_operation` ever consumes the approval id
    (`app/services/operation_approvals.py`) -- but the shared `dispatch` fixture
    admits directly against an in-memory `ApprovalRecord` (`settlement` fixture,
    `test_operation_settlement_postgres.py`) and never writes this row. Seeding it
    here, keyed off the real `approval_id` the admission already consumed, is what
    lets `_approval_expiry` find a real row to compare against.
    """
    _, _, connections, identity, _ = dispatch
    async with connections.connect() as connection:
        consumed = await connection.fetchrow(
            "SELECT a.approval_id, a.requester, a.max_resource_units, "
            "a.max_runtime_seconds, a.max_cost_micros, o.plan_digest, "
            "o.request_payload FROM harness_approval_consumption a "
            "JOIN harness_operations o USING(operation_id) WHERE a.operation_id=$1",
            identity["operation_id"],
        )
        await connection.execute(
            "INSERT INTO operation_approvals(approval_id, org_id, workspace_id, "
            "requester, plan_digest, request_payload, approvers_json, "
            "max_resource_units, max_runtime_seconds, max_cost_micros, result, "
            "decided_by, decided_at, expires_at, revoked, organization_scope, "
            "requires_distinct_approver) VALUES "
            "($1,$2,$3,$4,$5,$6,'[\"approver\"]',$7,$8,$9,'allowed-once',"
            "'approver',now(),$10,false,false,true)",
            consumed["approval_id"],
            identity["org_id"],
            identity["workspace_id"],
            consumed["requester"],
            consumed["plan_digest"],
            consumed["request_payload"],
            consumed["max_resource_units"],
            consumed["max_runtime_seconds"],
            consumed["max_cost_micros"],
            expires_at,
        )
        return consumed["approval_id"]


async def test_recover_once_stops_expired_approval_instead_of_redispatching(
    dispatch, caplog, monkeypatch
):
    # Alembic's fileConfig (run by this module's own fixtures, and by any migration
    # test that happened to run earlier in this worker, per `test_runtime_logging.py`'s
    # own note) calls `logging.config.fileConfig(..., disable_existing_loggers=True)`,
    # which disables every Logger object that already existed -- including this
    # module's, created at import time -- unless it is named in alembic's own config.
    # Once disabled, nothing re-enables it, so a caplog assertion here is a coin flip
    # on full-suite test order rather than a real signal. Same fix
    # `test_lifespan_scrubs_real_outputs_after_handler_replacement` already applies.
    monkeypatch.setattr(
        logging.getLogger("app.adapters.operation_dispatch"), "disabled", False
    )
    dispatcher, transport, connections, identity, register = dispatch
    await register()
    await execution_lease(dispatch)
    await _seed_approval(dispatch, expires_at=datetime.now(UTC) - timedelta(hours=1))

    async with connections.connect() as connection:
        before = await connection.fetchrow(
            "SELECT cancel_requested_at, state FROM harness_operations "
            "WHERE operation_id=$1",
            identity["operation_id"],
        )
    assert before["cancel_requested_at"] is None

    with caplog.at_level(logging.WARNING, logger="app.adapters.operation_dispatch"):
        assert await dispatcher.recover_once() == ()
    assert transport.calls == []

    errors = [r for r in caplog.records if r.levelno == logging.ERROR]
    assert len(errors) == 1
    assert identity["operation_id"] in errors[0].getMessage()
    assert "approval expired" in errors[0].getMessage()

    async with connections.connect() as connection:
        after = await connection.fetchrow(
            "SELECT cancel_requested_at, cancel_requested_by, cancel_reason, state "
            "FROM harness_operations WHERE operation_id=$1",
            identity["operation_id"],
        )
    assert after["cancel_requested_at"] is not None
    assert after["cancel_requested_by"] == "system:recover_once"
    assert "approval expired" in after["cancel_reason"]
    # Transitioned *toward* cancellation, not forced into a terminal state here --
    # this sweep has no principal entitled to fence a held/expired lease, and doing
    # that is explicitly out of scope for this fix.
    assert after["state"] in ("pending", "running")

    # Second pass: the row no longer matches `_RECOVERABLE` at all (cancel_requested_at
    # is now set), so it is not re-evaluated, not redispatched, and does not log a
    # second ERROR -- unlike the existing 90s-cooldown WARNING, which recurs forever.
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="app.adapters.operation_dispatch"):
        assert await dispatcher.recover_once() == ()
    assert transport.calls == []
    assert not [r for r in caplog.records if r.levelno == logging.ERROR]


async def test_recover_once_still_redispatches_valid_approval_with_abandoned_lease(
    dispatch,
):
    """Regression guard: a genuinely crashed worker with a still-valid approval must
    still be recovered exactly as before. This is the case the fix must not touch.
    """
    dispatcher, transport, connections, identity, register = dispatch
    await register()
    await execution_lease(dispatch)
    await _seed_approval(dispatch, expires_at=datetime.now(UTC) + timedelta(hours=1))

    assert await dispatcher.recover_once() == (identity["operation_id"],)
    assert transport.calls == [
        ("/dispatch", {"domain": "superplane", "mode": "recovery", **identity})
    ]
    async with connections.connect() as connection:
        cancel_requested_at = await connection.fetchval(
            "SELECT cancel_requested_at FROM harness_operations WHERE operation_id=$1",
            identity["operation_id"],
        )
    assert cancel_requested_at is None


async def test_recover_once_unaffected_when_no_approval_row_exists(dispatch):
    """No seeded `operation_approvals` row at all (today's every existing test in
    `test_operation_dispatch_postgres.py`): `_approval_expiry` must return `None`
    and behave exactly as it did before this fix, not raise and not block dispatch.
    """
    dispatcher, transport, connections, identity, register = dispatch
    await register()
    await execution_lease(dispatch)
    assert await dispatcher.recover_once() == (identity["operation_id"],)
    assert transport.calls == [
        ("/dispatch", {"domain": "superplane", "mode": "recovery", **identity})
    ]
