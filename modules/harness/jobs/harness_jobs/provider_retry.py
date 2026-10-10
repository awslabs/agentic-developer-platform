"""One freshly authorized retry after the credential owner proves no delivery.

The original call remains in the intent ledger, reconciled with owner evidence.
An immutable receipt selects one new key for the same admitted descriptor. Worker
restarts, lease acquisition and arbitrary provider failures never create keys.
"""

import hashlib
import json
from datetime import UTC, datetime, timedelta

from .identity import OperationRefused


async def receipt_for(connection, operation_id):
    return await connection.fetchrow(
        "SELECT * FROM harness_provider_retries WHERE operation_id=$1", operation_id
    )


async def effective_step_key(connection, record, step):
    from .execution_plan import step_key

    original = step_key(record, step)
    receipt = await receipt_for(connection, record.operation_id)
    if receipt is None or receipt["original_key"] != original:
        return original
    if any(
        receipt[key] != getattr(record, key)
        for key in ("org_id", "workspace_id", "plan_digest")
    ):
        raise OperationRefused("provider retry differs from original admission")
    await active_call_rows(connection, record.operation_id, [])
    return receipt["replacement_key"]


async def active_call_rows(connection, operation_id, rows):
    """Exclude only the exact original call covered by an immutable refusal proof."""
    from .store import stored_outcome

    receipt = await receipt_for(connection, operation_id)
    if receipt is None:
        return rows
    original = await connection.fetchrow(
        "SELECT * FROM harness_provider_call_intent WHERE idempotency_key=$1",
        receipt["original_key"],
    )
    source = json.loads(receipt["source_intent"])
    if (
        original is None
        or original["operation_id"] != operation_id
        or original["stage"] != "reconciled"
        or stored_outcome(original["outcome"]) != "failed"
        or original["provider_ref"] is not None
        or any(original[key] != receipt[key] for key in ("org_id", "workspace_id"))
        or original["fence_token"] != receipt["source_fence"]
        or original["attempt_id"] != receipt["source_attempt_id"]
        or any(
            original[key] != source[key]
            for key in ("job_id", "provider", "operation_kind", "target")
        )
    ):
        raise OperationRefused("original credential refusal evidence changed")
    return [row for row in rows if row["idempotency_key"] != receipt["original_key"]]


async def recover_uncredentialed(
    connection,
    *,
    principal,
    operation_id,
    expected_version,
    reauthorization_id,
    authorize,
    prove_not_started,
):
    """Trusted owner callbacks, never worker-supplied absence or approval claims.

    The source authority must have expired, including its maximum runtime. The
    callback proves all protected execution grants expired and no credential was
    delivered before those grants expired. A dispatch advisory lock and operation
    row lock serialize this decision with dispatch, provider calls and recovery.
    """
    from .execution import CallOutcome, audit, reconcile
    from .execution_plan import admitted_steps, step_key
    from .store import _record

    if (
        connection.is_in_transaction()
        or "workspace:provision" not in principal.permissions
    ):
        raise OperationRefused("original requester and owned transaction required")
    lock = f"harness-provider-dispatch:{operation_id}"
    if not await connection.fetchval(
        "SELECT pg_try_advisory_lock(hashtextextended($1,0))", lock
    ):
        raise OperationRefused("original provider dispatch is still active")
    try:
        async with connection.transaction():
            operation = await connection.fetchrow(
                (
                    "SELECT * FROM harness_operations WHERE operation_id=$1 AND "
                    "org_id=$2 AND workspace_id=$3 FOR UPDATE"
                ),
                operation_id,
                principal.org_id,
                principal.workspace_id,
            )
            paid = await connection.fetchrow(
                (
                    "SELECT * FROM harness_approval_consumption "
                    "WHERE operation_id=$1 FOR UPDATE"
                ),
                operation_id,
            )
            if (
                operation is None
                or paid is None
                or paid["requester"] != principal.subject
            ):
                raise OperationRefused("original requester admission unavailable")
            record = _record(operation)
            previous = await receipt_for(connection, operation_id)
            if previous is not None:
                if (
                    previous["reauthorization_id"],
                    previous["expected_version"],
                    previous["requester"],
                ) != (reauthorization_id, expected_version, principal.subject):
                    raise OperationRefused(
                        "original operation already used its credential recovery"
                    )
                return dict(previous)
            lease = await connection.fetchrow(
                (
                    "SELECT * FROM harness_operation_leases WHERE "
                    "operation_id=$1 FOR UPDATE"
                ),
                operation_id,
            )
            now = await connection.fetchval("SELECT clock_timestamp()")
            if (
                operation["state"] != "running"
                or operation["version"] != expected_version
                or operation["cancel_requested_at"] is not None
                or operation["cleanup_required"]
                or paid["reservation_state"] != "confirmed"
                or paid["plan_digest"] != record.plan_digest
                or (paid["org_id"], paid["workspace_id"])
                != (principal.org_id, principal.workspace_id)
                or lease is None
                or lease["closed_at"] is not None
                or lease["holder"] is None
                or lease["runtime_deadline"] is None
                or lease["runtime_deadline"] > now
                or lease["expires_at"] > now
                or lease["attempts"] >= lease["max_attempts"]
            ):
                raise OperationRefused(
                    "original execution is not eligible for credential recovery"
                )
            steps = admitted_steps(record)
            calls = await connection.fetch(
                "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1",
                operation_id,
            )
            if len(steps) != 1 or len(calls) != 1:
                raise OperationRefused(
                    "credential recovery requires one original admitted call"
                )
            call, step = calls[0], steps[0]
            if (
                call["idempotency_key"] != step_key(record, step)
                or (call["provider"], call["operation_kind"], call["target"])
                != (step.provider, step.operation_kind, step.target)
                or call["stage"] != "intended"
                or call["outcome"] is not None
                or call["provider_ref"] is not None
                or (call["org_id"], call["workspace_id"], call["job_id"])
                != (record.org_id, record.workspace_id, record.job_id)
                or call["fence_token"] != lease["fence_token"]
                or call["attempt_id"] != lease["attempt_id"]
            ):
                raise OperationRefused("original provider intent cannot be retried")
            for table in (
                "harness_provider_report",
                "harness_allocation_resource",
                "harness_recovery_settlements",
            ):
                if await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM " + table + " WHERE operation_id=$1)",
                    operation_id,
                ):
                    raise OperationRefused(
                        "provider or settlement evidence prevents credential recovery"
                    )
            deadline = await authorize(dict(operation), dict(paid))
            proof = await prove_not_started(dict(operation), dict(lease), dict(call))
            deadline = min(deadline, await authorize(dict(operation), dict(paid)))
            if (
                not isinstance(proof, dict)
                or proof.get("credentials_delivered") is not False
                or proof.get("original_authority_expired") is not True
                or proof.get("evidence_kind") != "credential-delivery-barrier-v1"
                or deadline <= datetime.now(UTC) + timedelta(seconds=900)
            ):
                raise OperationRefused(
                    "fresh authority or protected credential refusal proof unavailable"
                )
            # The provider owner has established rejection before credential delivery.
            # Preserve this original key/producer; the next worker uses a distinct,
            # receipt-bound key, never a deleted or rewritten original intent.
            await reconcile(
                connection,
                idempotency_key=call["idempotency_key"],
                outcome=CallOutcome.FAILED,
                detail=(
                    "credential owner proved no session delivery "
                    "before source authority expired"
                ),
            )
            replacement = (
                "operation-retry:"
                + hashlib.sha256(
                    (call["idempotency_key"] + ":" + reauthorization_id).encode()
                ).hexdigest()
            )
            receipt = await connection.fetchrow(
                "INSERT INTO harness_provider_retries("
                "operation_id,org_id,workspace_id,plan_digest,"
                "reauthorization_id,original_approval_id,requester,approved_by,"
                "expected_version,restored_version,"
                "original_key,replacement_key,source_fence,source_attempt_id,"
                "source_intent,proof) "
                "VALUES($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16) "
                "RETURNING *",
                operation_id,
                record.org_id,
                record.workspace_id,
                record.plan_digest,
                reauthorization_id,
                paid["approval_id"],
                principal.subject,
                paid["approved_by"],
                expected_version,
                expected_version + 1,
                call["idempotency_key"],
                replacement,
                lease["fence_token"],
                call["attempt_id"],
                json.dumps(dict(call), default=str),
                json.dumps(proof, default=str),
            )
            await connection.execute(
                "UPDATE harness_operation_leases SET "
                "fence_token=fence_token+1,holder=NULL,attempt_id=NULL,"
                "expires_at=NULL,runtime_deadline=NULL,acquired_at=NULL,"
                "updated_at=clock_timestamp() WHERE operation_id=$1",
                operation_id,
            )
            await connection.execute(
                "UPDATE harness_operations SET version=version+1,detail='Original "
                "planning retry authorized after credential refusal',"
                "updated_at=clock_timestamp() WHERE operation_id=$1",
                operation_id,
            )
            await audit(
                connection,
                operation_id=operation_id,
                org_id=record.org_id,
                workspace_id=record.workspace_id,
                attempt_id=call["attempt_id"],
                fence_token=lease["fence_token"] + 1,
                event="provider-credential-recovery",
                actor=principal.subject,
                allowed=True,
                detail=(
                    "Original intent reconciled from credential owner "
                    "evidence; fresh decision and retry key retained"
                ),
            )
            return dict(receipt)
    finally:
        await connection.execute(
            "SELECT pg_advisory_unlock(hashtextextended($1,0))", lock
        )
