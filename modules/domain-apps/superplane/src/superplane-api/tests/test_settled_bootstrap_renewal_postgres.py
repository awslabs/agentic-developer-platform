# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""A fresh human decision can renew only the unchanged, unused confirmation."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from harness_jobs.identity import OperationRefused

from app.services import dispatch_recovery, provider_recovery
from app.services.operation_approvals import ApprovalDenied
from app.services.provider_recovery import SettledBootstrapRecoveryService
from tests.test_settled_bootstrap_review_postgres import (
    installation_postgres_url as installation_postgres_url,
)
from tests.test_settled_bootstrap_review_postgres import (
    ledger as ledger,
)
from tests.test_settled_bootstrap_review_postgres import (
    lifecycle as lifecycle,
)
from tests.test_settled_bootstrap_review_postgres import (
    prepare_settled_bootstrap,
    pytestmark,  # noqa: F401
)
from tests.test_settled_bootstrap_review_postgres import (
    recovery as recovery,
)


async def native_snapshot(context):
    async with context.connections.connect() as db:
        return {
            table: [dict(row) for row in await db.fetch("SELECT * FROM " + table)]
            for table in (
                "harness_operations",
                "harness_operation_leases",
                "harness_provider_call_intent",
                "harness_provider_retries",
                "harness_approval_consumption",
                "operation_approvals",
            )
        }


@pytest.fixture
async def decided_bootstrap(recovery, monkeypatch):
    context, workspace_id, operation, _, _ = await prepare_settled_bootstrap(
        recovery, monkeypatch
    )

    class Clock(datetime):
        current = datetime.now(UTC)

        @classmethod
        def now(cls, tz=None):
            return (
                cls.current.astimezone(tz) if tz else cls.current.replace(tzinfo=None)
            )

    monkeypatch.setattr(dispatch_recovery, "datetime", Clock)
    monkeypatch.setattr(provider_recovery, "datetime", Clock)
    service = SettledBootstrapRecoveryService(context.sessions, context.composition)

    async def review(max_runtime_seconds=10800):
        with context.actor(workspace_id=workspace_id):
            return await service.request(
                workspace_id,
                expected_version=operation["version"],
                idempotency_key=str(uuid.uuid4()),
                max_runtime_seconds=max_runtime_seconds,
            )

    first = await review()
    with context.actor("approver", workspace_id):
        await service.decide(workspace_id, first["reauthorization_id"], "allowed-once")
    return context, service, workspace_id, Clock, first, review


async def test_expired_unused_decision_requires_a_fresh_selected_human(
    decided_bootstrap,
):
    context, service, workspace_id, clock, first, review = decided_bootstrap
    before = await native_snapshot(context)
    async with context.connections.connect() as db:
        previous = dict(await db.fetchrow("SELECT * FROM operation_reauthorizations"))
        budget = dict(await db.fetchrow("SELECT * FROM operation_budget_reservations"))
    clock.current = first["expires_at"] + timedelta(seconds=1)
    new = await review()
    assert new["result"] == "pending" and not new["can_decide"]
    assert new["closure_sha256"] == first["closure_sha256"]
    assert new["runtime_amendment"] == first["runtime_amendment"]
    with context.actor(workspace_id=workspace_id), pytest.raises(ApprovalDenied):
        await service.decide(workspace_id, new["reauthorization_id"], "allowed-once")
    with context.actor("approver", workspace_id):
        with pytest.raises(ApprovalDenied, match="current approval authority"):
            await service.decide(
                workspace_id, first["reauthorization_id"], "allowed-once"
            )
        result = await service.decide(
            workspace_id, new["reauthorization_id"], "allowed-once"
        )
    assert result["result"] == "allowed-once"
    assert result["decided_by"] == "approver"
    assert result["reauthorization_id"] != first["reauthorization_id"]
    assert await native_snapshot(context) == before
    async with context.connections.connect() as db:
        assert (
            dict(
                await db.fetchrow(
                    "SELECT * FROM operation_reauthorizations WHERE reauthorization_id=$1",
                    first["reauthorization_id"],
                )
            )
            == previous
        )
        after = dict(await db.fetchrow("SELECT * FROM operation_budget_reservations"))
    assert budget["state"] == after["state"] == "confirmed"
    assert (
        after["reason"]
        == "Fresh settled bootstrap decision " + new["reauthorization_id"]
    )
    assert {k: v for k, v in after.items() if k not in {"reason", "updated_at"}} == {
        k: v for k, v in budget.items() if k not in {"reason", "updated_at"}
    }


@pytest.mark.parametrize(
    "fault",
    [
        "unexpired",
        "review-before-expiry",
        "unknown-confirmation",
        "missing-previous-decision",
        "revoked-previous-decision",
        "different-runtime",
        "changed-budget",
        "changed-closure",
        "changed-operation-version",
    ],
)
async def test_renewal_refuses_unproven_or_changed_confirmation(
    decided_bootstrap, fault
):
    context, service, workspace_id, clock, first, review = decided_bootstrap
    if fault not in {"unexpired", "review-before-expiry"}:
        clock.current = first["expires_at"] + timedelta(seconds=1)
    new = await review(7200 if fault == "different-runtime" else 10800)
    if fault == "review-before-expiry":
        clock.current = first["expires_at"] + timedelta(seconds=1)
    async with context.connections.connect() as db:
        if fault in {"unknown-confirmation", "missing-previous-decision"}:
            reason = "Unrelated confirmation"
            if fault == "missing-previous-decision":
                reason = "Fresh settled bootstrap decision " + str(uuid.uuid4())
            await db.execute(
                "UPDATE operation_budget_reservations SET reason=$1", reason
            )
        elif fault == "revoked-previous-decision":
            await db.execute(
                "UPDATE operation_reauthorizations SET revoked=true WHERE reauthorization_id=$1",
                first["reauthorization_id"],
            )
        elif fault == "changed-budget":
            await db.execute(
                "UPDATE operation_budget_reservations SET max_cost_micros=max_cost_micros+1"
            )
        elif fault == "changed-closure":
            await db.execute(
                "UPDATE harness_operation_leases SET closed_reason='changed'"
            )
        elif fault == "changed-operation-version":
            await db.execute("UPDATE harness_operations SET version=version+1")
        budget = dict(await db.fetchrow("SELECT * FROM operation_budget_reservations"))
    before = await native_snapshot(context)
    with (
        context.actor("approver", workspace_id),
        pytest.raises((ApprovalDenied, OperationRefused)),
    ):
        await service.decide(workspace_id, new["reauthorization_id"], "allowed-once")
    assert await native_snapshot(context) == before
    async with context.connections.connect() as db:
        assert (
            dict(await db.fetchrow("SELECT * FROM operation_budget_reservations"))
            == budget
        )
        assert (
            await db.fetchval(
                "SELECT result FROM operation_reauthorizations WHERE reauthorization_id=$1",
                new["reauthorization_id"],
            )
            is None
        )


async def test_competing_renewals_cannot_both_confirm_the_same_budget(
    decided_bootstrap,
):
    context, service, workspace_id, clock, first, review = decided_bootstrap
    clock.current = first["expires_at"] + timedelta(seconds=1)
    first_new, second_new = await review(), await review()
    before = await native_snapshot(context)
    with context.actor("approver", workspace_id):
        results = await asyncio.wait_for(
            asyncio.gather(
                *[
                    service.decide(
                        workspace_id, ticket["reauthorization_id"], "allowed-once"
                    )
                    for ticket in [first_new, second_new]
                ],
                return_exceptions=True,
            ),
            timeout=10,
        )
    assert sum(isinstance(result, ApprovalDenied) for result in results) == 1
    accepted = [result for result in results if isinstance(result, dict)]
    assert len(accepted) == 1 and accepted[0]["result"] == "allowed-once"
    assert await native_snapshot(context) == before
    async with context.connections.connect() as db:
        assert await db.fetchval(
            "SELECT reason FROM operation_budget_reservations"
        ) == ("Fresh settled bootstrap decision " + accepted[0]["reauthorization_id"])
