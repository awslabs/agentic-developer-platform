"""Resolved failed work stays failed and still needs complete fenced inventory."""

import pytest

from harness_jobs.execution import (
    CallOutcome,
    OperationExecutor,
    ProviderCallRefused,
    observe,
    record_intent,
)
from harness_jobs.execution_plan import (
    PlanProgress,
    admitted_steps,
    confirmed_plan_progress,
    step_key,
)
from harness_jobs.identity import OperationRefused, OperationState

from .conftest import requires_postgres
from .test_inventory_postgres import (
    ALLOCATION,
    STEP,
    _publish,
    absent,
    authority,
    leased,
    present,
    resource,
    unknown,
)

pytestmark = requires_postgres
STEPS = (
    STEP,
    {**STEP, "step_id": "omitted", "operation_kind": "create_disk"},
    {**STEP, "step_id": "cleanup", "operation_kind": "delete_cluster"},
)


async def failed_calls(pool, record, lease, *, first=CallOutcome.ABSENT, change=None):
    steps = admitted_steps(record)
    async with pool.acquire() as connection:
        for index, outcome in ((0, first), (2, CallOutcome.SUCCEEDED)):
            step = steps[index]
            values = dict(
                provider=step.provider,
                operation_kind=step.operation_kind,
                target=step.target,
            )
            if index == 0 and change:
                values.update(change)
            key = step_key(record, step)
            await record_intent(connection, lease, idempotency_key=key, **values)
            if outcome is not None:
                await observe(connection, lease, idempotency_key=key, outcome=outcome)


@pytest.mark.parametrize("presence", [absent, present, unknown])
async def test_resolved_failure_requires_real_complete_absence(pool, presence):
    record, lease = await leased(pool, steps=STEPS)
    service = authority(pool, lease)
    async with pool.acquire() as connection:
        await service.enumerate_resources(
            connection, lease, resources=(resource("owned"),)
        )
    await failed_calls(pool, record, lease)
    async with pool.acquire() as connection:
        assert (
            await confirmed_plan_progress(connection, record.operation_id)
            is PlanProgress.RESOLVED_FAILURE
        )
        attempt = await service.begin_provider_enumeration(
            connection, lease, provider="aws"
        )
        await service.record_provider_enumeration(
            connection,
            lease,
            provider="aws",
            provider_references=frozenset(),
            attempt=attempt,
        )
        await service.seal_allocation(connection, lease)
        observations = {"owned": presence("owned")}
        await _publish(service, connection, lease, observations=observations)
    assessment = await service.assess_cleanup(
        executor_id=lease.holder,
        workspace_id=lease.workspace_id,
        allocation_id=ALLOCATION,
        operation_authority="authority-token",
        observations=observations,
    )
    assert assessment.may_mark_released is (presence is absent)
    runtime = OperationExecutor(lease, connect=pool.acquire)
    assert await runtime.settle(state=OperationState.SUCCEEDED) is False
    async with pool.acquire() as connection:
        # The missing creating step cannot run after failure inventory was sealed.
        missing = admitted_steps(record)[1]
        with pytest.raises(ProviderCallRefused):
            await record_intent(
                connection,
                lease,
                idempotency_key=step_key(record, missing),
                provider=missing.provider,
                operation_kind=missing.operation_kind,
                target=missing.target,
            )


@pytest.mark.parametrize(
    "first,change",
    [
        (None, None),
        (CallOutcome.UNKNOWN, None),
        (CallOutcome.SUCCEEDED, None),
        (CallOutcome.ABSENT, {"target": "foreign"}),
        (CallOutcome.ABSENT, {"provider": "foreign"}),
        (CallOutcome.ABSENT, {"operation_kind": "different"}),
    ],
)
async def test_partial_uncertain_or_mismatched_plan_cannot_close(pool, first, change):
    record, lease = await leased(pool, steps=STEPS)
    await failed_calls(pool, record, lease, first=first, change=change)
    async with pool.acquire() as connection:
        assert (
            await confirmed_plan_progress(connection, record.operation_id)
            is PlanProgress.UNKNOWN
        )
        service = authority(pool, lease)
        await service.enumerate_resources(
            connection, lease, resources=(resource("owned"),)
        )
        with pytest.raises(OperationRefused):
            await service.seal_allocation(connection, lease)


async def test_resolved_failure_cannot_seal_empty_or_other_inflight_creation(pool):
    record, lease = await leased(pool, steps=STEPS)
    await failed_calls(pool, record, lease)
    service = authority(pool, lease)
    async with pool.acquire() as connection:
        with pytest.raises(OperationRefused):
            await service.seal_allocation(connection, lease)
        await service.enumerate_resources(
            connection, lease, resources=(resource("owned"),)
        )
        attempt = await service.begin_provider_enumeration(
            connection, lease, provider="aws"
        )
        await service.record_provider_enumeration(
            connection,
            lease,
            provider="aws",
            provider_references=frozenset(),
            attempt=attempt,
        )
    other, other_lease = await leased(pool, key="other", holder="other", steps=STEPS)
    async with pool.acquire() as connection:
        step = admitted_steps(other)[0]
        await record_intent(
            connection,
            other_lease,
            idempotency_key=step_key(other, step),
            provider=step.provider,
            operation_kind=step.operation_kind,
            target=step.target,
        )
        with pytest.raises(OperationRefused):
            await service.seal_allocation(connection, lease)
