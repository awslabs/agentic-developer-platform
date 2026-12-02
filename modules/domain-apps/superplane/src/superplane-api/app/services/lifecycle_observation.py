"""Select one original lifecycle admission without replacing current workspace state."""

from harness_jobs.identity import decode_payload

from app.adapters.bootstrap_observer import (
    lifecycle_admission,
    publish_lifecycle,
    cancelled_controller_admission,
    publish_cancelled_controller,
    publish_failed_prejoin,
    validate_prejoin,
)
from app.services.operation_approvals import ApprovalDenied, ApprovalService


class LifecycleObservationService(ApprovalService):
    def __init__(self, sessions, composition):
        super().__init__(sessions)
        self.composition = composition

    async def original(self, workspace_id, operation_id, *, cancelled_controller=False):
        principal = await self._principal(workspace_id)
        async with self.composition.operation_connect() as db:
            row = await db.fetchrow(
                "SELECT o.*,c.approval_id,c.requester,c.approved_by,c.reservation_state "
                "FROM harness_operations o JOIN harness_approval_consumption c "
                "ON c.operation_id=o.operation_id AND c.org_id=o.org_id "
                "AND c.workspace_id=o.workspace_id AND c.plan_digest=o.plan_digest "
                "WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3",
                operation_id,
                principal.org_id,
                workspace_id,
            )
        if row is None or row["requester"] != principal.subject:
            raise ApprovalDenied(
                "only the original requester can observe this admission"
            )
        original = dict(row)
        from superplane_executor.aws_prejoin_recovery import selected

        if original["cancel_requested_at"] is None and selected(
            decode_payload(original["request_payload"]).parameters
        ):
            await validate_prejoin(self.composition.dispatcher, original)
            return principal, original
        if cancelled_controller and decode_payload(
            original["request_payload"]
        ).parameters.get("controller_deployment_id"):
            cancelled_controller_admission(original)
        else:
            lifecycle_admission(original)
        return principal, original

    async def observe(
        self,
        workspace_id,
        operation_id,
        *,
        expected_version,
        expected_fence,
        observation_continuation=None,
    ):
        _, original = await self.original(
            workspace_id, operation_id, cancelled_controller=True
        )
        from superplane_executor.aws_prejoin_recovery import selected

        if original["cancel_requested_at"] is None and selected(
            decode_payload(original["request_payload"]).parameters
        ):
            if observation_continuation is not None:
                raise ApprovalDenied("prejoin observation does not accept continuation")
            return await publish_failed_prejoin(
                self.composition.dispatcher,
                original,
                expected_version=expected_version,
                expected_fence=expected_fence,
            )
        if decode_payload(original["request_payload"]).parameters.get(
            "controller_deployment_id"
        ):
            if observation_continuation is not None:
                raise ApprovalDenied(
                    "cancelled controller observation does not accept continuation"
                )
            return await publish_cancelled_controller(
                self.composition.dispatcher,
                original,
                expected_version=expected_version,
                expected_fence=expected_fence,
            )
        # The publisher re-reads the exact operation and expired lease. Existing
        # domain registration permits noncurrent partial-apply preparations only
        # through their immutable original source linkage. Gateway independently
        # checks current humans and takes its ordinary dispatch/operation locks.
        return await publish_lifecycle(
            self.composition.dispatcher,
            original,
            expected_version=expected_version,
            expected_fence=expected_fence,
            observation_continuation=observation_continuation,
        )
