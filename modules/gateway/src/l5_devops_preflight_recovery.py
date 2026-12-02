"""Prove one narrowly identifiable legacy managed-reader preflight interruption.

The installed setup client commits a vault audit before issuing a session and
refreshes through that broker before every SDK call. In the affected path the
sixth issuance obtains the separate reader-setup session; even its first IAM
read needs a seventh issuance. Exactly six retained issuances therefore cannot
have reached AssociateService. Missing audits, retries, other failures, changed
scope, or any new submission journal do not qualify for this compatibility path.
"""

from datetime import UTC, datetime, timedelta

from l5_services.devops.resource_scope import ResourceSelection, policy_digest
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import or_, select

from src.shared.models.audit import AuditLog


def utc(value):
    return value.replace(tzinfo=UTC) if value.tzinfo is None else value


async def legacy_preflight_recovery(db, intent, binding):
    raw = intent.request.get("resource_selection") or {}
    if not (
        intent.service_id == "devops"
        and intent.request.get("action") == "check"
        and raw.get("manage_role") is True
        and binding is not None
        and binding.ownership == "adp_created"
        and binding.binding_id == intent.request.get("binding_id")
        and binding.generation == intent.binding_generation
        and binding.scope == intent.scope
    ):
        return None
    rows = (
        await db.execute(
            select(SetupIntent, BindingOperation)
            .join(
                BindingOperation,
                (BindingOperation.tenant_id == SetupIntent.tenant_id) & (BindingOperation.operation_id == SetupIntent.operation_id),
            )
            .where(
                SetupIntent.tenant_id == intent.tenant_id,
                BindingOperation.binding_id == binding.binding_id,
                SetupIntent.binding_generation < intent.binding_generation,
            )
            .order_by(SetupIntent.binding_generation)
            .limit(10)
        )
    ).all()
    # The original creation and a bounded chain of read-only reconciliations.
    if not 2 <= len(rows) <= 9:
        return None
    original, creation = rows[0]
    if (
        original.operation_id != (binding.creation_receipt or {}).get("operation_id")
        or original.request.get("action") != "create"
        or creation.state != "succeeded"
        or original.binding_generation != 1
    ):
        return None
    first, failed = rows[1]
    if failed.state != "failed" or failed.gaps != ["native_scope_mismatch"]:
        return None
    history = []
    first_work = None
    now = datetime.now(UTC)
    for number, (previous, operation) in enumerate(rows[1:], start=2):
        if (
            previous.binding_generation != number
            or previous.service_id != "devops"
            or previous.actor_id != intent.actor_id
            or previous.scope != intent.scope
            or previous.configuration_id != intent.configuration_id
            or previous.request != intent.request
            or operation.attempts != 1
            or operation.reconcile_checks != 0
            or operation.readback_ref is not None
            or (number > 2 and (operation.state != "blocked" or operation.gaps != ["association_outcome_unknown"]))
        ):
            return None
        work = (
            await db.scalars(
                select(SetupWork)
                .where(
                    SetupWork.tenant_id == intent.tenant_id,
                    SetupWork.operation_id == previous.operation_id,
                )
                .limit(2)
            )
        ).all()
        if len(work) != 1:
            return None
        work = work[0]
        finished = work.blocked_at if number == 2 else work.completed_at
        if (
            work.attempts != 1
            or work.fence != 1
            or finished is None
            or work.lease_until is None
            or utc(work.lease_until) >= now
            or not now - timedelta(hours=24) <= utc(work.due_at) <= utc(finished) <= now
        ):
            return None
        if number == 2:
            first_work = work
        history.append(
            {
                "operation_id": previous.operation_id,
                "intent_hash": previous.intent_hash,
                "revision": operation.revision,
                "state": operation.state,
                "work_id": work.work_id,
                "fence": work.fence,
            }
        )
    if intent.binding_generation != len(rows) + 1:
        return None
    audits = (
        await db.scalars(
            select(AuditLog)
            .where(
                AuditLog.org_id == intent.tenant_id,
                or_(
                    AuditLog.details["l5_operation_id"].as_string() == first.operation_id,
                    AuditLog.details["task_id"].as_string() == first.operation_id,
                ),
            )
            .order_by(AuditLog.created_at, AuditLog.id)
            .limit(7)
        )
    ).all()
    if len(audits) != 6:
        return None
    for audit in audits:
        details = audit.details or {}
        expected = {
            "success": True,
            "agent_id": "l5-devops-worker",
            "service": "aws",
            "l5_operation_id": first.operation_id,
            "task_id": first.operation_id,
            "l5_attempt_id": first_work.work_id,
            "l5_delegation_id": first.authorization["delegation_id"],
            "authorized_user_id": intent.actor_id,
            "credential_id": raw["connection_ref"]["record_id"],
            "role_arn": raw["setup_role_arn"],
        }
        if (
            audit.event_type != "vault_aws_role_assumed"
            or audit.actor_id != "l5-devops-worker"
            or any(details.get(key) != value for key, value in expected.items())
            or not utc(first_work.due_at) <= utc(audit.created_at) <= utc(first_work.blocked_at)
        ):
            return None
    proof = {
        "version": 1,
        "kind": "legacy_managed_reader_preflight",
        "retry_operation_id": intent.operation_id,
        "original_setup_operation_id": original.operation_id,
        "binding_id": binding.binding_id,
        "scope_fingerprint": ResourceSelection(**raw).fingerprint(),
        "history": history,
        "audit_ids": [audit.id for audit in audits],
    }
    return {**proof, "digest": policy_digest(proof)}
