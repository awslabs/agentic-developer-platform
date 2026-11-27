"""Failures remain refused while operators get phases without secret payloads."""

import asyncio
import logging
from builtins import ExceptionGroup
from contextlib import asynccontextmanager
from types import SimpleNamespace as NS
from unittest.mock import AsyncMock

import pytest
from harness_jobs.execution_plan import PlanProgress
from harness_jobs.identity import OperationRefused
from harness_jobs.inventory import ResourceObservation, ResourcePresence
from superplane_executor import inventory


@pytest.fixture
def finalization(monkeypatch):
    lease = NS(
        **dict.fromkeys(
            (
                "operation_id",
                "org_id",
                "workspace_id",
                "holder",
                "attempt_id",
                "fence_token",
            ),
            "correlation-example",
        )
    )
    operation = NS(
        grant=NS(lease=lease, principal=NS()),
        request=NS(parameters={"allocation_id": "allocation"}),
    )
    connection = NS(
        fetch=AsyncMock(return_value=[]), fetchval=AsyncMock(return_value="sealed")
    )

    @asynccontextmanager
    async def acquire():
        yield connection

    record = NS(action="teardown", admitted_request=lambda: operation.request)
    monkeypatch.setattr(
        inventory, "OperationStore", lambda: NS(get=AsyncMock(return_value=record))
    )
    monkeypatch.setattr(
        inventory,
        "confirmed_plan_progress",
        AsyncMock(return_value=PlanProgress.COMPLETE),
    )
    finalizer = object.__new__(inventory.Finalizer)
    finalizer.provider = NS(execution_pool=NS(acquire=acquire))
    finalizer.context = AsyncMock(return_value=(operation, {}, NS()))
    finalizer.persist = AsyncMock()
    resource = NS(resource_id="resource", provider_reference="resource", provider="aws")
    finalizer.discover = AsyncMock(return_value={"resource": resource})
    finalizer.observe_resources = AsyncMock(
        return_value=[
            (
                resource,
                ResourceObservation(ResourcePresence.ABSENT, "resource"),
            )
        ]
    )
    finalizer.listing_providers = AsyncMock(return_value=("aws",))
    finalizer.authority = NS(
        **{
            name: AsyncMock()
            for name in (
                "begin_provider_enumeration",
                "record_provider_enumeration",
                "seal_allocation",
                "observe_report",
                "publish_report",
                "assess_cleanup",
                "fail_provider_enumeration",
            )
        }
    )
    finalizer.authority.assess_cleanup.return_value = NS(
        inventory=NS(complete=True), may_mark_released=True
    )
    finalizer.token_for = lambda _: "DO-NOT-LOG-authority-token"
    finalizer.capture_cleanup = AsyncMock()
    return finalizer, operation.grant


@pytest.mark.parametrize(
    "phase", ["observe_listing", "observe_report", "publish_report", "assess_cleanup"]
)
async def test_failure_logs_stage_and_type_without_payload(finalization, caplog, phase):
    finalizer, grant = finalization
    failure = RuntimeError("DO-NOT-LOG-credential://user:password/private-request")
    target = (
        finalizer.observe_resources
        if phase == "observe_listing"
        else getattr(finalizer.authority, phase)
    )
    target.side_effect = failure
    with caplog.at_level(logging.ERROR), pytest.raises(OperationRefused) as refused:
        await finalizer(grant, {})
    assert str(refused.value) == "allocation reconciliation requires recovery"
    records = [r for r in caplog.records if r.name == inventory.__name__]
    assert len(records) == 1
    assert (
        records[0]
        .getMessage()
        .startswith(
            f"allocation reconciliation failed phase={phase} exception_types=RuntimeError "
            "operation_id=correlation-example locations="
        )
    )
    assert records[0].exc_info is None
    assert "DO-NOT-LOG" not in caplog.text
    assert "DO-NOT-LOG" not in repr(records[0].args)
    finalizer.capture_cleanup.assert_not_awaited()
    if phase == "observe_listing":
        finalizer.authority.fail_provider_enumeration.assert_awaited_once()
    else:
        finalizer.authority.fail_provider_enumeration.assert_not_awaited()


async def test_grouped_failures_reveal_types_without_messages(finalization, caplog):
    finalizer, grant = finalization
    finalizer.authority.observe_report.side_effect = ExceptionGroup(
        "DO-NOT-LOG-body",
        [
            ValueError("DO-NOT-LOG-password"),
            TimeoutError("DO-NOT-LOG-token"),
        ],
    )
    with caplog.at_level(logging.ERROR), pytest.raises(OperationRefused):
        await finalizer(grant, {})
    assert "exception_types=ExceptionGroup,ValueError,TimeoutError" in caplog.text
    assert "DO-NOT-LOG" not in caplog.text


async def test_success_does_not_log_a_failure(finalization, caplog):
    finalizer, grant = finalization
    result = await finalizer(grant, {})
    assert result.may_mark_released
    assert not [r for r in caplog.records if r.name == inventory.__name__]
    finalizer.capture_cleanup.assert_awaited_once()


async def test_cancellation_retains_interrupted_listing(finalization, caplog):
    finalizer, grant = finalization
    finalizer.observe_resources.side_effect = asyncio.CancelledError()
    with pytest.raises(asyncio.CancelledError):
        await finalizer(grant, {})
    finalizer.authority.fail_provider_enumeration.assert_not_awaited()
    assert not [r for r in caplog.records if r.name == inventory.__name__]


async def test_code_location_excludes_message_source_and_locals(finalization, caplog):
    finalizer, grant = finalization

    async def failing_provider(*args):
        credential = "DO-NOT-LOG-local-credential"
        raise OperationRefused("DO-NOT-LOG-message:" + credential)

    finalizer.authority.observe_report.side_effect = failing_provider
    with caplog.at_level(logging.ERROR), pytest.raises(OperationRefused):
        await finalizer(grant, {})
    assert "test_finalizer_diagnostics.py:failing_provider:" in caplog.text
    assert "DO-NOT-LOG" not in caplog.text
    assert "raise OperationRefused" not in caplog.text
    assert "credential =" not in caplog.text
    assert str(__file__) not in caplog.text
    assert all(record.exc_info is None for record in caplog.records)


def test_grouped_code_locations_are_bounded():
    def failed_leaf(depth):
        if depth:
            return failed_leaf(depth - 1)
        raise RuntimeError("DO-NOT-LOG-deep-secret")

    errors = []
    for _ in range(20):
        try:
            failed_leaf(80)
        except RuntimeError as error:
            errors.append(error)
    types, locations = inventory._failure_details(
        ExceptionGroup("DO-NOT-LOG-group", errors)
    )
    assert "RuntimeError" in types
    assert "failed_leaf" in locations
    assert len(types.split(",")) <= 8
    assert len(locations.split(",")) <= 8
    assert len(types) <= 8 * 81
    assert len(locations) <= 8 * 184
    assert "DO-NOT-LOG" not in types + locations
