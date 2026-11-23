"""Resolve only the original failed AWS launch after verified empty cleanup."""

from harness_jobs.execution import CallOutcome, read_call
from superplane_executor.provider import verify_sky_identity


async def reconcile_empty(
    context, provider, finalizer, plan, rows, observations, *, verify_identity=None
):
    if len(rows) != 2 or len(observations) != 2:
        return False
    by_kind = {row["operation_kind"]: row for row in rows}
    if set(by_kind) != {"launch", "delete_cluster"}:
        return False
    states = {item["request_id"]: item["status"] for item in observations}
    launch, down = by_kind["launch"], by_kind["delete_cluster"]
    if (
        not launch["request_id"]
        or not down["request_id"]
        or launch["request_id"] == down["request_id"]
        or states.get(launch["request_id"]) != "FAILED"
        or states.get(down["request_id"]) != "SUCCEEDED"
    ):
        return False
    async with context.owner.operation_connect() as connection:
        calls = await connection.fetch(
            "SELECT * FROM harness_provider_call_intent WHERE operation_id=$1",
            context.record.operation_id,
        )
        first = await read_call(connection, idempotency_key=launch["idempotency_key"])
        cleanup = await read_call(connection, idempotency_key=down["idempotency_key"])
    if (
        {row["idempotency_key"] for row in calls}
        != {launch["idempotency_key"], down["idempotency_key"]}
        or first is None
        or cleanup is None
        or cleanup.outcome is not CallOutcome.SUCCEEDED
        or (first.stage.value != "intended" and first.outcome is not CallOutcome.ABSENT)
    ):
        return False
    await context.verify()
    if verify_identity is None:
        _, role = await provider.session_for(context.operation, plan)
        verify_sky_identity(await provider.sky.identity(), plan, role)
    else:
        await verify_identity()
    # This complete discovery includes terminated instances and retained handles,
    # all approved regions, Kubernetes and dependent resources. Errors propagate.
    # An observed member, even if absent now, must use ordinary member accounting.
    if await finalizer.discover(context.operation, context.target, plan, calls):
        return False
    await context.verify()
    if first.stage.value == "intended":
        await context.runtime.observe(
            idempotency_key=launch["idempotency_key"],
            outcome=CallOutcome.ABSENT,
            detail="original failed launch and successful cleanup have no owned resources",
        )
    return True
