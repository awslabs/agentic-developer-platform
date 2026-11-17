"""A failed preflight is retryable; a possibly submitted association is not."""

import asyncio

import pytest
import test_devops_access as access_fixtures
from botocore.exceptions import ClientError

from l5_services.adapters.devops.aws_access import AccessDenied
from l5_services.models import DevopsSpaceIntent
from l5_services.devops.resource_verification import association_journal
from test_devops_access import _verify

access_scenario = access_fixtures.access_scenario


@pytest.mark.parametrize("journal", [{}, {"version": 2, "state": "submission_started"}, {"version": 1, "state": "unknown"}])
def test_unknown_journal_cannot_be_interpreted_as_preflight(journal):
    with pytest.raises(AccessDenied, match="association_journal_invalid"):
        association_journal({"reason": "resource_verification_interrupted", "association_journal": journal})


async def retained(sessions, binding):
    async with sessions() as session:
        receipt = await session.get(DevopsSpaceIntent, (binding.tenant_id, "operation-example"))
        return receipt.resource_observation


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", [PermissionError, RuntimeError, asyncio.CancelledError])
async def test_interrupted_preflight_does_not_poison_the_next_check(access_scenario, failure):
    sessions, lifecycle, binding, resource, adapter, *_ = access_scenario

    class Interrupted:
        async def verify(self, selection, **target):
            raise failure("reader session unavailable before any association call")

    with pytest.raises(failure):
        await _verify(lifecycle, binding, resource, Interrupted())
    assert (await retained(sessions, binding))["association_journal"]["state"] == "not_submitted"
    assert lifecycle.adapter.client.creates_for_association == 0
    observed = await _verify(lifecycle, binding, resource, adapter)
    assert observed["association_status"] == "valid"
    assert observed["association_journal"]["state"] == "observed"
    assert lifecycle.adapter.client.creates_for_association == 1


@pytest.mark.asyncio
async def test_discovery_denial_before_submission_is_retryable(access_scenario, monkeypatch):
    sessions, lifecycle, binding, resource, adapter, *_ = access_scenario
    native = lifecycle.adapter.client
    original = native.list_associations

    def denied(**kwargs):
        raise ClientError({"Error": {"Code": "AccessDeniedException"}}, "ListAssociations")

    monkeypatch.setattr(native, "list_associations", denied)
    result = await _verify(lifecycle, binding, resource, adapter)
    assert result["reason"] == "association_discovery_denied"
    assert result["association_journal"]["state"] == "not_submitted"
    assert native.creates_for_association == 0
    monkeypatch.setattr(native, "list_associations", original)
    assert (await _verify(lifecycle, binding, resource, adapter))["association_status"] == "valid"
    assert native.creates_for_association == 1


@pytest.mark.asyncio
async def test_later_preflight_failure_cannot_erase_an_uncertain_write(access_scenario):
    sessions, lifecycle, binding, resource, adapter, *_ = access_scenario
    native = lifecycle.adapter.client
    native.fail_before_association = True
    first = await _verify(lifecycle, binding, resource, adapter)
    assert first["reason"] == "association_outcome_unknown"
    assert first["association_journal"]["state"] == "submission_started"

    class Denied:
        async def verify(self, selection, **target):
            raise AccessDenied("selected_connection_revoked")

    denied = await _verify(lifecycle, binding, resource, Denied())
    assert denied["association_journal"] == first["association_journal"]
    native.fail_before_association = False
    assert (await _verify(lifecycle, binding, resource, adapter))["reason"] == "association_outcome_unknown"
    assert native.creates_for_association == 1


@pytest.mark.asyncio
async def test_cancelled_submitted_call_is_journaled_before_native_execution(access_scenario, monkeypatch):
    sessions, lifecycle, binding, resource, adapter, *_ = access_scenario
    native = lifecycle.adapter.client
    loop = asyncio.get_running_loop()
    original = native.associate_service

    def interrupted(**kwargs):
        observation = asyncio.run_coroutine_threadsafe(retained(sessions, binding), loop).result(timeout=5)
        assert observation["association_journal"]["state"] == "submission_started"
        native.creates_for_association += 1
        raise asyncio.CancelledError()

    monkeypatch.setattr(native, "associate_service", interrupted)
    with pytest.raises(asyncio.CancelledError):
        await _verify(lifecycle, binding, resource, adapter)
    monkeypatch.setattr(native, "associate_service", original)
    assert (await _verify(lifecycle, binding, resource, adapter))["reason"] == "association_outcome_unknown"
    assert native.creates_for_association == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("reason", ["rechecking_current_access", "association_outcome_unknown"])
async def test_legacy_ambiguity_is_not_silently_reset(access_scenario, reason):
    sessions, lifecycle, binding, resource, adapter, *_ = access_scenario
    async with sessions() as session:
        receipt = await session.get(DevopsSpaceIntent, (binding.tenant_id, "operation-example"))
        receipt.resource_observation = {"status": "blocked", "reason": reason,
                                        "scope_fingerprint": resource.fingerprint()}
        await session.commit()
    result = await _verify(lifecycle, binding, resource, adapter)
    assert result["reason"] == "association_outcome_unknown"
    assert result["association_journal"]["state"] == "legacy_unknown"
    assert lifecycle.adapter.client.creates_for_association == 0
