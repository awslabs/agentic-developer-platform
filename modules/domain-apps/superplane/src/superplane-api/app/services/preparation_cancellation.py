"""Cancel only an exact unheld, unstarted ancillary preparation through native fences."""

from harness_jobs.identity import decode_payload
from harness_jobs.recovery import request_cancellation, settle_unheld_cancellation
from workspace_provisioning.partial_apply_recovery_registration import (
    registration_values,
)

from app.operation_activation import dispatch_enabled
from app.services.lifecycle_observation import LifecycleObservationService
from app.services.operation_approvals import ApprovalDenied


class PreparationCancellationService(LifecycleObservationService):
    async def cancel(
        self, workspace_id, operation_id, *, expected_version, expected_fence
    ):
        principal, original = await self.original(workspace_id, operation_id)
        request = decode_payload(original["request_payload"])
        dispatcher = self.composition.dispatcher
        if (
            request.parameters.get("lifecycle_phase") != "prepare-partial-apply"
            or dispatcher is None
            or dispatcher.enabled
            or dispatch_enabled()
            or self.composition.ledger is None
        ):
            raise ApprovalDenied(
                "unstarted preparation cancellation requires paused native composition"
            )
        reason = (
            f"superplane:unstarted-preparation:v1:{expected_version}:{expected_fence}"
        )
        async with self.composition.operation_connect() as connection:
            async with connection.transaction():
                row = await connection.fetchrow(
                    "SELECT o.*,a.reservation_id,a.reservation_state,a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros "
                    "FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) "
                    "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3 "
                    "AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id AND a.plan_digest=o.plan_digest FOR UPDATE OF o,a",
                    operation_id,
                    principal.org_id,
                    workspace_id,
                )
                lease = await connection.fetchrow(
                    "SELECT * FROM harness_operation_leases WHERE operation_id=$1 AND org_id=$2 AND workspace_id=$3 FOR UPDATE",
                    operation_id,
                    principal.org_id,
                    workspace_id,
                )
                if row is None or lease is None:
                    raise ApprovalDenied("original preparation or lease unavailable")
                repeated = (
                    row["cancel_requested_at"] is not None
                    and row["cancel_requested_by"] == principal.subject
                    and row["cancel_reason"] == reason
                )
                if (
                    any(
                        row[key] != original[key]
                        for key in (
                            "job_id",
                            "attempt_id",
                            "plan_digest",
                            "request_payload",
                        )
                    )
                    or row["max_resource_units"] != 0
                    or row["max_cost_micros"] != 0
                    or lease["fence_token"] != expected_fence
                    or lease["holder"] is not None
                    or row["cleanup_required"]
                    or (row["cancel_requested_at"] is not None and not repeated)
                    or not (
                        (
                            row["state"] in {"pending", "running"}
                            and row["version"] == expected_version
                            and lease["closed_at"] is None
                        )
                        or (
                            repeated
                            and row["state"] == "cancelled"
                            and row["version"] == expected_version + 1
                            and lease["closed_at"] is not None
                        )
                    )
                    or await connection.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM harness_provider_call_intent WHERE operation_id=$1)",
                        operation_id,
                    )
                    or await connection.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM harness_allocation_resource WHERE org_id=$1 AND workspace_id=$2 AND allocation_id=$3)",
                        principal.org_id,
                        workspace_id,
                        request.parameters["allocation_id"],
                    )
                ):
                    raise ApprovalDenied(
                        "preparation is not the exact unheld unstarted operation"
                    )
                async with self.composition.domain_connect() as domain:
                    registered, _ = await registration_values(
                        connection,
                        domain,
                        operation_id=operation_id,
                        org_id=principal.org_id,
                        workspace_id=workspace_id,
                    )
                    if await domain.fetchval(
                        "SELECT EXISTS(SELECT 1 FROM workspace_lifecycle_artifacts WHERE source_operation_id=$1) "
                        "OR EXISTS(SELECT 1 FROM workspace_lifecycle_effects WHERE operation_id=$1)",
                        operation_id,
                    ):
                        raise ApprovalDenied(
                            "preparation has proposal or mutation history"
                        )
                if not await dispatcher._budget_current(
                    {**dict(row), "mode": "recovery"}
                ):
                    raise ApprovalDenied("preparation budget changed")
                # Native code owns the only mutation here, while the checked row
                # and lease remain locked. No new lease/attempt/dispatch is made.
                await request_cancellation(
                    connection,
                    operation_id=operation_id,
                    principal=principal,
                    reason=reason,
                )
            # The native settlement commits its fence before ledger delivery.
            # A lost delivery is reconciled by the same exact reason/version.
            await settle_unheld_cancellation(
                connection,
                self.composition.ledger,
                operation_id=operation_id,
                principal=principal,
                reason=reason,
            )
            result = await connection.fetchrow(
                "SELECT o.state,o.version,o.cancel_requested_at,o.cleanup_required,l.closed_at,l.fence_token,a.reservation_state "
                "FROM harness_operations o JOIN harness_operation_leases l USING(operation_id) "
                "JOIN harness_approval_consumption a USING(operation_id) WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3",
                operation_id,
                principal.org_id,
                workspace_id,
            )
        return {
            "operation_id": operation_id,
            "workspace_id": workspace_id,
            "source_operation_id": registered["source_operation_id"],
            "source_apply_changed": False,
            **dict(result),
        }
