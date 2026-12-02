"""Scheduled branch capture keeps service identity, immutable occurrence and consent."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.continuum_target import BRANCH_SELECTORS, branch_selection
from l5_services.events.schedules import receive_schedule_tick
from l5_services.events.sources import admit_source_receipt
from l5_services.models.configuration import ConfigurationVersion
from l5_services.models.event import semantic_key
from l5_services.models.run import Run
from sqlalchemy import func, select

from src.auth import l5_continuum_branch_scope as branch
from src.l5_integration import GatewayConfigurationBackend
from src.l5_security_schedule import freeze_branch_occurrence, schedule_authority
from src.products.models import ProductOperation, ProductSourceBinding, Project
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_capture_continuation_authority import capture_authority, retained_subject  # noqa: F401
from tests.products.test_security_capture_continuation import admitted_run, durable_review, finish_capture, queued_capture  # noqa: F401


@pytest.fixture(params=["code_review", "vulnerability_remediation"])
async def scheduled_branch(durable_review, db_session, test_client, monkeypatch, request):  # noqa: F811
    fixture, capability = durable_review, request.param
    grant = fixture.grant
    version = await db_session.get(ConfigurationVersion, (grant.tenant_id, fixture.configuration.configuration_id, 1))
    path = f"/v1/products/{grant.product_id}/projects/{grant.project_id}"
    profile = (await test_client.get(path)).json()
    selected = await test_client.patch(
        path + "/configuration",
        json={"configuration": {"selected_capabilities": [{"capability": "code_review", "ownership_mode": "managed"}]}},
        headers={"Idempotency-Key": f"scheduled-branch-{capability}", "If-Profile-Revision": str(profile["revision"])},
    )
    assert selected.status_code == 200, selected.text
    profile = (await test_client.get(path)).json()
    selector = {**fixture.source, "record_type": "repository_branch", "record_revision": "release/current"}
    trigger, now = {**fixture.scheduled, "capability": capability}, datetime.now(UTC)
    continuum = {
        "integration_ref": {
            **fixture.connection,
            "record_type": "continuum_integration",
            "record_id": "selectedintegration",
            "record_revision": now.isoformat(),
        },
        "source_bucket": "selected-continuum-source",
    }
    version.settings = {
        **version.settings,
        "capabilities": [capability],
        BRANCH_SELECTORS[capability]: selector,
        "triggers": [trigger],
        "profile_ref": {**version.settings["profile_ref"], "record_revision": str(profile["revision"])},
        **({"continuum": continuum} if capability == "vulnerability_remediation" else {}),
    }
    grant.capabilities = [capability]
    grant.execution_scope = {
        **grant.execution_scope,
        "capabilities": [capability],
        branch.consent_key(capability): branch_selection(version.settings, grant.tenant_id, grant.project_id, capability),
    }
    project = await db_session.get(Project, (grant.tenant_id, grant.project_id))
    project.configuration = {**project.configuration, "basic": {**project.configuration.get("basic", {}), "repositories": [fixture.source]}}
    source_binding = await db_session.scalar(
        select(ProductSourceBinding).where(ProductSourceBinding.project_id == grant.project_id, ProductSourceBinding.kind == "repository")
    )
    await db_session.commit()
    monkeypatch.setattr("src.products.l5_branch_sources.assert_installation_owned_by", AsyncMock())
    resolver = AsyncMock(return_value={**fixture.source, "record_revision": "b" * 40})
    monkeypatch.setattr("src.l5_security_branch.resolve_branch", resolver)
    enrollment = AsyncMock(return_value={"repository_alias": "selected", "base_branch": "release/current"})
    monkeypatch.setattr("src.l5_security_remediation.ensure_continuum_branch_enrollment", enrollment)
    import src.l5_security_schedule as schedules

    existing_native, reads = schedules._provider_session.return_value, []

    class Continuum:
        def get_integration(self, **kwargs):
            reads.append(kwargs)
            return {
                "integrationId": "selectedintegration",
                "integrationType": "S3",
                "createdAt": now,
                "integrationArn": "arn:aws:continuum:us-east-1:123456789012:integrations/selectedintegration",
                "providerDetails": {
                    "s3": {"bucket": continuum["source_bucket"], "roleArn": "arn:aws:iam::123456789012:role/continuum/integrations/source"}
                },
            }

    monkeypatch.setattr(
        schedules,
        "_provider_session",
        AsyncMock(
            return_value=SimpleNamespace(client=lambda name, **kwargs: Continuum() if name == "continuum" else existing_native.client(name, **kwargs))
        ),
    )
    tick = datetime.now(UTC).replace(second=0, microsecond=0)
    receipt = await receive_schedule_tick(
        db_session,
        tenant_id=grant.tenant_id,
        product_id=grant.product_id,
        project_id=grant.project_id,
        service_id="security",
        trigger_id=trigger["trigger_id"],
        scheduled_at=tick,
        now=tick,
    )
    assert receipt.state == "pending", receipt.reason
    service = GatewayConfigurationBackend(db_session, retained_subject(fixture.owner, scheduled=True), publish=fixture.publish)
    return SimpleNamespace(
        fixture=fixture,
        receipt=receipt,
        service=service,
        version=version,
        source_binding=source_binding,
        selector=selector,
        resolver=resolver,
        enrollment=enrollment,
        capability=capability,
        reads=reads,
    )


async def test_replay_uses_first_pin_and_owner_stays_service(scheduled_branch, db_session):
    selected = scheduled_branch
    await freeze_branch_occurrence(selected.service, selected.receipt)
    first, target = deepcopy(selected.receipt.run_input), selected.receipt.target[branch.TARGET]
    assert first["sources"][0]["record_revision"] == "b" * 40
    assert target["capability"] == selected.capability and target["idempotency_key"] == selected.receipt.idempotency_key
    selected.resolver.return_value = {**first["sources"][0], "record_revision": "c" * 40}
    await freeze_branch_occurrence(selected.service, selected.receipt)
    assert selected.receipt.run_input == first and selected.resolver.await_count == 1
    verified, _ = await schedule_authority(selected.service, selected.receipt)
    child = await db_session.get(CredentialServiceDelegation, verified["delegation_id"])
    assert verified["actor_type"] == "service" and selected.service.actor.account_type == "service"
    assert verified["actor_id"] == selected.fixture.grant.created_by
    assert child.sources == [selected.fixture.grant.sources[0], target["source_ref"]]
    assert child.execution_scope[branch.OCCURRENCE] == target
    assert bool(selected.reads) == (selected.capability == "vulnerability_remediation")
    assert selected.enrollment.await_count == (1 if selected.capability == "vulnerability_remediation" else 0)
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0


@pytest.mark.parametrize("scheduled_branch", ["vulnerability_remediation"], indirect=True)
@pytest.mark.parametrize("failure", ["identity", "timeout", "sdk"])
async def test_current_integration_failure_prevents_child_and_admission(scheduled_branch, db_session, monkeypatch, failure):
    from botocore.exceptions import ClientError

    import src.l5_security_schedule as schedules

    selected = scheduled_branch
    await freeze_branch_occurrence(selected.service, selected.receipt)
    native = schedules._provider_session.return_value
    original_client = native.client

    class UnqualifiedContinuum:
        def get_integration(self, **kwargs):
            if failure == "timeout":
                raise TimeoutError("integration read timed out")
            if failure == "sdk":
                raise ClientError({"Error": {"Code": "AccessDeniedException", "Message": "denied"}}, "GetIntegration")
            observed = original_client("continuum").get_integration(**kwargs)
            observed["providerDetails"]["s3"]["bucket"] = "unselected-source-bucket"
            return observed

    monkeypatch.setattr(native, "client", lambda name, **kwargs: UnqualifiedContinuum() if name == "continuum" else original_client(name, **kwargs))
    children = select(func.count()).select_from(CredentialServiceDelegation).where(CredentialServiceDelegation.parent_delegation_id.is_not(None))
    before = await db_session.scalar(children)
    with pytest.raises(HTTPException) as caught:
        await schedule_authority(selected.service, selected.receipt)
    assert caught.value.status_code == (409 if failure == "identity" else 503)
    assert caught.value.detail["code"] == (
        "continuum_integration_unqualified" if failure == "identity" else "continuum_integration_refresh_unavailable"
    )
    assert await db_session.scalar(children) == before
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0


@pytest.mark.parametrize("change", ["consent", "revoked", "future", "late"])
async def test_denials_precede_branch_resolution(scheduled_branch, db_session, change):
    selected, grant = scheduled_branch, scheduled_branch.fixture.grant
    if change == "consent":
        grant.execution_scope = {key: value for key, value in grant.execution_scope.items() if key != branch.consent_key(selected.capability)}
    elif change == "revoked":
        grant.revoked_at = datetime.now(UTC)
    else:
        tick = datetime.now(UTC).replace(second=0, microsecond=0) + timedelta(minutes=2 if change == "future" else -6)
        selected.receipt.event_id = "schedule:" + tick.isoformat().replace("+00:00", "Z")
        selected.receipt.target = {**selected.receipt.target, "scheduled_at": tick.isoformat().replace("+00:00", "Z")}
        selected.receipt.idempotency_key = semantic_key(selected.receipt)
    await db_session.commit()
    with pytest.raises(HTTPException):
        await freeze_branch_occurrence(selected.service, selected.receipt)
    selected.resolver.assert_not_awaited()
    assert not await db_session.scalar(select(ProductOperation.id).where(ProductOperation.operation == branch.OPERATION))


async def test_revocation_during_resolution_cannot_retain_target(scheduled_branch, db_session):
    selected = scheduled_branch

    async def revoke(*args):
        selected.fixture.grant.revoked_at = datetime.now(UTC)
        await db_session.commit()
        return {**selected.fixture.source, "record_revision": "b" * 40}

    selected.resolver.side_effect = revoke
    with pytest.raises(HTTPException):
        await freeze_branch_occurrence(selected.service, selected.receipt)
    assert not await db_session.scalar(select(ProductOperation.id).where(ProductOperation.operation == branch.OPERATION))
    assert selected.receipt.run_input.get(branch.TARGET) is None


async def test_capture_continues_same_target_and_deadline(scheduled_branch, db_session):
    selected, fixture = scheduled_branch, scheduled_branch.fixture
    await freeze_branch_occurrence(selected.service, selected.receipt)
    fixture.run_input = deepcopy(selected.receipt.run_input)

    async def admit():
        return await admit_source_receipt(
            db_session, selected.service.sessions, selected.receipt, lambda receipt: schedule_authority(selected.service, receipt), fixture.publish
        )

    identifier, request, deadline = await queued_capture(admit(), fixture, "submit", selected.receipt.idempotency_key)
    assert request["subject"]["account_type"] == "service"
    await finish_capture(fixture, identifier)
    run = await admitted_run(fixture, "submit", selected.receipt.idempotency_key, deadline)
    assert run.input[branch.TARGET] == fixture.run_input[branch.TARGET]
    selected.resolver.return_value = {**fixture.source, "record_revision": "c" * 40}
    await db_session.refresh(selected.receipt)
    await freeze_branch_occurrence(selected.service, selected.receipt)
    replay = await admit()
    assert replay.run_id == run.run_id and selected.resolver.await_count == 1
    fixture.publish.assert_awaited_once()


async def test_another_delivery_wins_while_first_branch_read_is_in_flight(scheduled_branch, db_session):
    selected = scheduled_branch
    count = 0

    async def moving_branch(*args):
        nonlocal count
        count += 1
        if count == 1:
            # The first delivery has released its read transaction. Deliver the
            # same tick while its metadata response is still in flight.
            await freeze_branch_occurrence(selected.service, selected.receipt)
            return {**selected.fixture.source, "record_revision": "b" * 40}
        return {**selected.fixture.source, "record_revision": "c" * 40}

    selected.resolver.side_effect = moving_branch
    await freeze_branch_occurrence(selected.service, selected.receipt)
    assert count == 2
    assert selected.receipt.run_input["sources"][0]["record_revision"] == "c" * 40
    assert await db_session.scalar(select(func.count()).select_from(ProductOperation).where(ProductOperation.operation == branch.OPERATION)) == 1
    assert await db_session.scalar(select(func.count()).select_from(Run)) == 0


async def test_selected_branch_cannot_admit_before_immutable_capture(scheduled_branch):
    selected = scheduled_branch
    with pytest.raises(HTTPException) as error:
        await schedule_authority(selected.service, selected.receipt)
    assert error.value.detail["code"] == "continuum_branch_target_required"
    selected.resolver.assert_not_awaited()
