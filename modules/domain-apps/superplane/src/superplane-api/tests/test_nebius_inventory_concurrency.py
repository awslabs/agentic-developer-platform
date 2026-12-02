"""Bounded observations preserve the report boundary and shared request session."""

import asyncio
from builtins import ExceptionGroup
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.services.nebius_execution import NebiusFinalizer
from harness_jobs.identity import OperationRefused
from harness_jobs.inventory import (
    AllocationResource,
    ResourceObservation,
    ResourcePresence,
)


def resource(index, kind="instance"):
    ref = f"original-{index}"
    return AllocationResource(ref, "nebius", ref, kind, frozenset())


def finalizer():
    result = object.__new__(NebiusFinalizer)
    result.provider = SimpleNamespace(context=SimpleNamespace(session=AsyncMock()))
    return result


async def test_independent_reads_overlap_but_never_exceed_three():
    f = finalizer()
    active = peak = 0
    three_started = asyncio.Event()
    release = asyncio.Event()

    async def observe(_operation, _target, _plan, item):
        nonlocal active, peak
        f.provider.context.session.assert_awaited_once()
        active += 1
        peak = max(peak, active)
        if active == 3:
            three_started.set()
        try:
            await release.wait()
            return ResourceObservation(ResourcePresence.ABSENT, item.provider_reference)
        finally:
            active -= 1

    f.observe = observe
    resources = [resource(i) for i in range(8)]
    task = asyncio.create_task(f.observe_resources(None, None, None, resources))
    try:
        await asyncio.wait_for(three_started.wait(), 1)
        assert peak == 3
    finally:
        release.set()
    values = await task
    assert peak == 3 and active == 0
    assert [item for item, _ in values] == resources


async def test_kubernetes_checks_share_one_serial_authority_session():
    f = finalizer()
    active = peak = 0

    async def observe(_operation, _target, _plan, item):
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0)
        active -= 1
        return ResourceObservation(ResourcePresence.ABSENT, item.provider_reference)

    f.observe = observe
    await f.observe_resources(
        None, None, None, [resource(i, "kubernetes_node") for i in range(8)]
    )
    assert peak == 1


async def test_aws_group_finishes_before_kubernetes_client_construction():
    f = finalizer()
    aws_started = asyncio.Event()
    aws_finished = asyncio.Event()
    release = asyncio.Event()
    kubernetes_started = asyncio.Event()

    async def observe(_operation, _target, _plan, item):
        if item.kind == "kubernetes_node":
            assert aws_finished.is_set()
            kubernetes_started.set()
        else:
            aws_started.set()
            await release.wait()
            aws_finished.set()
        return ResourceObservation(ResourcePresence.ABSENT, item.provider_reference)

    f.observe = observe
    resources = [resource(0, "kubernetes_node"), resource(1, "hybrid_activation")]
    task = asyncio.create_task(f.observe_resources(None, None, None, resources))
    try:
        await asyncio.wait_for(aws_started.wait(), 1)
        assert not kubernetes_started.is_set()
    finally:
        release.set()
    observed = await task
    assert kubernetes_started.is_set()
    assert [item for item, _ in observed] == resources


@pytest.mark.parametrize("cancel", [False, True])
async def test_failure_or_cancellation_drains_reads_without_partial_result(cancel):
    f = finalizer()
    sibling_started = asyncio.Event()
    sibling_drained = asyncio.Event()

    async def observe(_operation, _target, _plan, item):
        if item.resource_id == "original-0":
            await sibling_started.wait()
            if not cancel:
                raise OperationRefused("read refused")
            await asyncio.Event().wait()
        sibling_started.set()
        try:
            await asyncio.Event().wait()
        finally:
            sibling_drained.set()

    f.observe = observe
    task = asyncio.create_task(
        f.observe_resources(None, None, None, [resource(0), resource(1)])
    )
    await asyncio.wait_for(sibling_started.wait(), 1)
    if cancel:
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
    else:
        with pytest.raises(ExceptionGroup) as error:
            await task
        assert isinstance(error.value.exceptions[0], OperationRefused)
    assert sibling_drained.is_set()


async def test_report_query_rechecks_authority_and_invokes_observation_again():
    f = finalizer()
    lease = SimpleNamespace(
        operation_id="op", attempt_id="attempt", fence_token=1, holder="owner"
    )
    operation = SimpleNamespace(grant=SimpleNamespace(lease=lease))
    f.context = AsyncMock(return_value=(operation, {}, None))
    item = resource(0)
    f.observe = AsyncMock(
        side_effect=[
            ResourceObservation(
                ResourcePresence.PRESENT, item.provider_reference, "RUNNING"
            ),
            ResourceObservation(ResourcePresence.ABSENT, item.provider_reference),
        ]
    )
    listing = await f.observe_resources(operation, {}, None, [item])
    report = await f.query(lease, [item], "new-query")
    assert listing[0][1].presence is ResourcePresence.PRESENT
    assert report[item.resource_id].presence is ResourcePresence.ABSENT
    f.context.assert_awaited_once_with("op")
    assert f.observe.await_count == 2
    lease.fence_token = 2
    with pytest.raises(OperationRefused, match="authority changed"):
        await f.query(
            SimpleNamespace(
                operation_id="op", attempt_id="attempt", fence_token=1, holder="owner"
            ),
            [item],
            "stale-query",
        )
    assert f.observe.await_count == 2
