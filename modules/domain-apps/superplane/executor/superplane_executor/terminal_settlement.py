"""Immutable terminal receipt persistence and delivery shared by original execution and recovery.

The trusted driver calls record_settlement inside the transaction that closes its
actual lease. Delivery never issues provider credentials or creates a recovery
claim; the existing receiver rechecks the original closed holder and fence.
"""

import json

from harness_jobs.execution import BudgetDisposition
from harness_jobs.identity import OperationRefused

from .recovery import MAX_RECOVERED_OPERATIONS, canonical, payload_digest


async def record_settlement(connection, lease, result, accounting, *, source=None):
    original = await connection.fetchrow(
        "SELECT job_id,attempt_id FROM harness_operations WHERE operation_id=$1 "
        "AND org_id=$2 AND workspace_id=$3",
        lease.operation_id,
        lease.org_id,
        lease.workspace_id,
    )
    if original is None:
        raise OperationRefused("original admission unavailable")
    payload = {
        **accounting,
        **({"source": source} if source is not None else {}),
        "version": 1,
        "operation_id": lease.operation_id,
        "job_id": original["job_id"],
        "attempt_id": original["attempt_id"],
        "org_id": lease.org_id,
        "workspace_id": lease.workspace_id,
        "claim": {
            "holder": lease.holder,
            "attempt_id": lease.attempt_id,
            "fence_token": lease.fence_token,
        },
        "action": result.action,
        "call_dispositions": {
            key: value.value for key, value in result.call_dispositions
        },
        # Mixed per-call accounting is not an aggregate billing settlement.
        # Preserve every disposition, retaining the envelope until costs resolve.
        "budget": "retain"
        if result.budget_disposition == "mixed"
        else result.budget_disposition,
    }
    # Call absence alone cannot return a reservation with unverified inventory.
    if (
        payload["budget"] == BudgetDisposition.RELEASE.value
        and not payload["release_permitted"]
    ):
        payload["budget"] = BudgetDisposition.RETAIN.value
    digest = payload_digest(payload)
    receipt_id = "recovery:" + digest
    await connection.execute(
        "INSERT INTO harness_recovery_settlements "
        "(receipt_id,operation_id,org_id,workspace_id,job_id,attempt_id,claim_holder,"
        "claim_attempt_id,claim_fence_token,payload_digest,accounting) "
        "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb)",
        receipt_id,
        lease.operation_id,
        lease.org_id,
        lease.workspace_id,
        original["job_id"],
        original["attempt_id"],
        lease.holder,
        lease.attempt_id,
        lease.fence_token,
        digest,
        canonical(payload),
    )


async def deliver_pending(provider, ledger, *, org_id, workspace_id, operation_id=None):
    if ledger is None:
        return ()
    async with provider.execution_pool.acquire() as connection:
        rows = await connection.fetch(
            "SELECT r.* FROM harness_recovery_settlements r "
            "JOIN harness_operations o USING(operation_id) "
            "JOIN harness_operation_leases l USING(operation_id) "
            "WHERE r.org_id=$1 AND r.workspace_id=$2 AND r.delivered_at IS NULL "
            "AND ($4::text IS NULL OR r.operation_id=$4) "
            "AND o.org_id=r.org_id AND o.workspace_id=r.workspace_id "
            "AND o.job_id=r.job_id AND o.attempt_id=r.attempt_id "
            "AND o.state=r.accounting->>'action' AND l.closed_at IS NOT NULL "
            "AND l.closed_holder=r.claim_holder AND l.closed_attempt_id=r.claim_attempt_id "
            "AND l.fence_token=r.claim_fence_token "
            "ORDER BY r.created_at LIMIT $3",
            org_id,
            workspace_id,
            MAX_RECOVERED_OPERATIONS,
            operation_id,
        )
    delivered = []
    for row in rows:
        payload = (
            json.loads(row["accounting"])
            if isinstance(row["accounting"], str)
            else row["accounting"]
        )
        if payload_digest(payload) != row["payload_digest"]:
            raise OperationRefused("settlement receipt digest mismatch")
        receipt = await ledger.deliver_settlement(
            **{
                key: row[key]
                for key in (
                    "receipt_id",
                    "payload_digest",
                    "operation_id",
                    "job_id",
                    "attempt_id",
                    "org_id",
                    "workspace_id",
                )
            },
            accounting=payload,
        )
        if receipt != row["receipt_id"]:
            raise OperationRefused(
                "ledger did not acknowledge exact settlement receipt"
            )
        from workspace_provisioning.recovery_receipts import project_and_acknowledge

        await project_and_acknowledge(
            provider.execution_pool.acquire,
            provider.domain_pool.acquire,
            row,
            payload,
        )
        delivered.append(row["operation_id"])
    return tuple(delivered)
