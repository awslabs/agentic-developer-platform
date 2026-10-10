"""Fresh decisions for the original planning call rejected before credentials."""

from datetime import UTC, datetime

from app.services.dispatch_recovery import DispatchRecoveryService
from app.services.operation_approvals import ApprovalDenied


class ProviderRecoveryService(DispatchRecoveryService):
    recovery_scope = "uncredentialed-planning"
    recoverable_state = "running"
    recovery_endpoint = "/recover-uncredentialed"
    recovery_description = (
        "One retry of the same initial infrastructure planning operation, only after "
        "the credential owner proves every original execution grant expired and no "
        "AWS session was delivered. Original intent, approvals and budget are retained."
    )

    async def request(self, workspace_id, *, expected_version, idempotency_key):
        _, operation = await self.original(workspace_id)
        async with self.composition.operation_connect() as connection:
            lease = await connection.fetchrow(
                "SELECT * FROM harness_operation_leases WHERE operation_id=$1",
                operation["operation_id"],
            )
            calls = await connection.fetch(
                "SELECT stage,provider_ref FROM harness_provider_call_intent WHERE operation_id=$1",
                operation["operation_id"],
            )
        if (
            lease is None
            or lease["closed_at"] is not None
            or lease["runtime_deadline"] is None
            or lease["runtime_deadline"] > datetime.now(UTC)
            or len(calls) != 1
            or calls[0]["stage"] != "intended"
            or calls[0]["provider_ref"] is not None
        ):
            raise ApprovalDenied(
                "original planning attempt is not eligible for credential recovery"
            )
        return await super().request(
            workspace_id,
            expected_version=expected_version,
            idempotency_key=idempotency_key,
        )
