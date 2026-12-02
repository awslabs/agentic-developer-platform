"""Conservatively settle one interrupted ancillary plan, never its paid source."""

from harness_jobs.execution import CallOutcome, CallStage, read_call
from harness_jobs.execution_plan import step_key
from harness_jobs.identity import OperationRefused
from harness_jobs.recovery_grant import RecoveryGrant, lock_recovery_grant
from harness_jobs.store import OperationStore
from superplane_executor.recovery_authority import (
    same_recovery_claim,
    same_recovery_operation,
)

from .partial_apply_recovery_registration import registration_values
from .runtime import validate_phase


class InterruptedPreparationRecovery:
    def __init__(self, context):
        self.context = context

    async def verified(self, lease, key):
        operation = await self.context.authority.resolve_recovery(lease)
        if not isinstance(operation.grant, RecoveryGrant) or not same_recovery_claim(
            operation.grant.lease, lease
        ):
            raise OperationRefused("preparation recovery claim changed")
        _, _, _, _, step = await validate_phase(
            operation, self.context, require_fresh=False
        )
        if step.step_id != "prepare-partial-apply":
            raise OperationRefused(
                "interrupted observation requires original preparation"
            )
        async with self.context.connect() as connection, connection.transaction():
            if not await lock_recovery_grant(connection, operation.grant):
                raise OperationRefused("preparation recovery authority expired")
            record = await OperationStore().get(
                connection, operation.grant.principal, lease.operation_id
            )
            call = await read_call(connection, idempotency_key=key)
            if (
                record is None
                or call is None
                or (record.job_id, record.plan_digest, record.request_payload)
                != (operation.job_id, operation.plan_digest, operation.request_payload)
                or key != step_key(record, step)
                or (
                    call.operation_id,
                    call.org_id,
                    call.workspace_id,
                    call.job_id,
                    call.provider,
                    call.operation_kind,
                    call.target,
                )
                != (
                    lease.operation_id,
                    lease.org_id,
                    lease.workspace_id,
                    operation.job_id,
                    step.provider,
                    step.operation_kind,
                    step.target,
                )
                or call.fence_token >= lease.fence_token
                or call.provider_ref is not None
                or call.stage not in {CallStage.INTENDED, CallStage.UNRESOLVED}
                or (
                    call.stage is CallStage.UNRESOLVED
                    and call.outcome is not CallOutcome.UNKNOWN
                )
                or await connection.fetchval(
                    "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                    lease.operation_id,
                )
                != 1
                or await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM harness_provider_retries WHERE operation_id=$1)",
                    lease.operation_id,
                )
                or not await connection.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM harness_execution_audit WHERE operation_id=$1 "
                    "AND org_id=$2 AND workspace_id=$3 AND attempt_id=$4 AND fence_token=$5 "
                    "AND event='record_intent' AND allowed)",
                    lease.operation_id,
                    lease.org_id,
                    lease.workspace_id,
                    call.attempt_id,
                    call.fence_token,
                )
            ):
                raise OperationRefused(
                    "interrupted preparation intent or original audit changed"
                )
        async with (
            self.context.connect() as connection,
            self.context.domain_connect() as domain,
        ):
            registration, _ = await registration_values(
                connection,
                domain,
                operation_id=lease.operation_id,
                org_id=lease.org_id,
                workspace_id=lease.workspace_id,
            )
            if await domain.fetchval(
                "SELECT EXISTS(SELECT 1 FROM workspace_lifecycle_artifacts WHERE source_operation_id=$1) "
                "OR EXISTS(SELECT 1 FROM workspace_lifecycle_effects WHERE operation_id=$1)",
                lease.operation_id,
            ):
                raise OperationRefused(
                    "preparation now has proposal or mutation history"
                )
            if await connection.fetchval(
                "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3)",
                lease.org_id,
                lease.workspace_id,
                operation.request.parameters["allocation_id"],
            ):
                raise OperationRefused("preparation has provider allocation history")
        current = await self.context.authority.resolve_recovery(lease)
        if not same_recovery_operation(current, operation):
            raise OperationRefused("preparation changed during historical read")
        async with self.context.connect() as connection, connection.transaction():
            if (
                not await lock_recovery_grant(connection, current.grant)
                or await read_call(connection, idempotency_key=key) != call
            ):
                raise OperationRefused(
                    "preparation claim or intent changed during read"
                )
        return operation, call, registration

    async def observe(self, lease, key, provider, kind, target):
        _, call, _ = await self.verified(lease, key)
        if (provider, kind, target) != (
            call.provider,
            call.operation_kind,
            call.target,
        ):
            raise OperationRefused("preparation observation descriptor changed")
        return (
            CallOutcome.UNKNOWN,
            "interrupted preparation has no immutable proposal; original apply retained",
            None,
        )

    async def accounting(self, lease, calls):
        if len(calls) != 1:
            raise OperationRefused(
                "preparation accounting requires its one original call"
            )
        operation, call, registration = await self.verified(
            lease, calls[0].idempotency_key
        )
        if call != calls[0]:
            raise OperationRefused("preparation changed before accounting")
        return {
            "allocation_id": operation.request.parameters["allocation_id"],
            "inventory_complete": False,
            "release_permitted": False,
            "may_mark_released": False,
            "resource_dispositions": {},
            "unresolved_resources": [],
            "exposure": "unresolved",
            "reason": "interrupted ancillary preparation retained; source apply unchanged",
            "interrupted_preparation": {
                "operation_id": lease.operation_id,
                "source_operation_id": registration["source_operation_id"],
                "source_version": registration["source_version"],
                "source_fence": registration["source_fence"],
                "source_retained_receipt": registration.get("recovery_source_receipt"),
                "owner_evidence_sha256": registration["owner_evidence_sha256"],
                "original_allocation_id": registration["original_allocation_id"],
                "proposal_available": False,
                "provider_absence_verified": False,
                "source_apply_changed": False,
            },
        }
