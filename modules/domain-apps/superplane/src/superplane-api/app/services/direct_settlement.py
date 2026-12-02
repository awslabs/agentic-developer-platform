"""Original execution reuses the existing immutable receipt and budget receiver."""

import json
import logging
from types import SimpleNamespace

from harness_jobs.admission import BudgetDenied, BudgetUnavailable
from harness_jobs.execution import BudgetDisposition
from harness_jobs.identity import OperationRefused, OperationState
from superplane_executor.terminal_settlement import deliver_pending, record_settlement

logger = logging.getLogger(__name__)


def provider_for(context):
    return SimpleNamespace(
        execution_pool=SimpleNamespace(acquire=context.owner.operation_connect),
        domain_pool=SimpleNamespace(acquire=context.owner.domain_connect),
    )


async def deliver(context):
    """Retry committed receipts only; never recreate authority or provider effects."""
    ledger = getattr(context.owner, "ledger", None)
    if ledger is None:
        return False
    try:
        await deliver_pending(
            provider_for(context),
            ledger,
            org_id=context.record.org_id,
            workspace_id=context.record.workspace_id,
            operation_id=context.record.operation_id,
        )
    except (BudgetDenied, BudgetUnavailable, OperationRefused) as error:
        logger.warning(
            "Original settlement delivery pending exception_type=%s operation_id=%s",
            type(error).__name__,
            context.record.operation_id,
        )
        return False
    async with context.owner.domain_connect() as connection:
        return (
            await connection.fetchval(
                "SELECT state='released' FROM operation_budget_reservations "
                "WHERE job_id=$1 AND attempt_id=$2 AND org_id=$3 AND workspace_id=$4",
                context.record.job_id,
                context.record.attempt_id,
                context.record.org_id,
                context.record.workspace_id,
            )
            is True
        )


async def settle(context, *, state, detail):
    """Commit original close and receipt atomically after real finalizer proof."""
    if state not in {OperationState.SUCCEEDED, OperationState.FAILED}:
        raise OperationRefused("Original cleanup outcome is unresolved")
    async with context.owner.domain_connect() as connection:
        accounting = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting "
            "WHERE operation_id=$1 AND org_id::text=$2 AND workspace_id::text=$3",
            context.record.operation_id,
            context.record.org_id,
            context.record.workspace_id,
        )
    if isinstance(accounting, str):
        accounting = json.loads(accounting)
    if (
        not isinstance(accounting, dict)
        or accounting.get("operation_id") != context.record.operation_id
        or accounting.get("allocation_id")
        != context.original.request.parameters["allocation_id"]
        or accounting.get("inventory_complete") is not True
        or accounting.get("may_mark_released") is not True
    ):
        raise OperationRefused("Original complete cleanup accounting unavailable")
    result = SimpleNamespace(
        action=state.value,
        call_dispositions=tuple(
            (key, BudgetDisposition(value))
            for key, value in accounting["call_dispositions"].items()
        ),
        budget_disposition="release"
        if accounting.get("release_permitted") is True
        else "retain",
    )

    async def recorded(connection, lease, actual_state):
        if actual_state is not state:
            raise OperationRefused("Original settlement outcome changed")
        await record_settlement(
            connection, lease, result, accounting, source="original_execution"
        )

    await context.verify()
    context.settled = await context.runtime.settle(
        state=state, detail=detail, on_settled=recorded
    )
    context.budget_released = await deliver(context) if context.settled else False
    return context.settled
