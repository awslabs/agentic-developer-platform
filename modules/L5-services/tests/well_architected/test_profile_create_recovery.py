"""A positively rejected Create permits one fenced retry of that exact intent."""

import hashlib
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
from botocore.exceptions import ClientError, ReadTimeoutError
from fastapi import HTTPException
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

from l5_services.adapters.well_architected.binding import ProfileBindingProvider, ProfileIdentityError, ProfileSelection
from l5_services.adapters.well_architected.create_recovery import (
    create_request, initial_rejection, rejection_binding,
)
from l5_services.api.bindings import BindingStore
from l5_services.models.base import Base
from l5_services.models.binding import Binding
from l5_services.models.configuration import Configuration, ConfigurationVersion
from l5_services.models.run import Run
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.workers.bindings import execute_setup_work


def denial(*, code="AccessDeniedException", operation="CreateAgentProfile", status=403,
           request_id="original-provider-request", retries=0):
    metadata = {"HTTPStatusCode": status, "RequestId": request_id}
    if retries is not None:
        metadata["RetryAttempts"] = retries
    return ClientError({"Error": {"Code": code, "Message": "PRIVATE provider message"},
                        "ResponseMetadata": metadata}, operation)


@pytest.fixture
async def setup(tmp_path):
    engine = create_async_engine(f"sqlite+aiosqlite:///{tmp_path / 'setup.sqlite'}")
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    async with engine.begin() as connection:
        await connection.run_sync(Base.metadata.create_all)
    account, region = "000000000000", "us-east-1"
    role = f"arn:aws:iam::{account}:role/broker-example"
    execution = f"arn:aws:iam::{account}:role/source-only-example"
    qualification = {"account_id": account, "region": region, "broker_role_arn": role,
                     "execution_role_arn": execution, "trust": "qualified",
                     "source_permissions": "qualified", "support": "eligible"}
    selection = ProfileSelection("tenant-example", "product-example", "project-example", account,
                                 region, role, execution, ("SECURITY",), qualification)
    connection_ref = {"tenant_id": selection.tenant_id, "project_id": selection.project_id,
        "source_connection_id": "connection-example", "record_type": "connection",
        "record_id": "connection-example", "record_revision": "1"}
    verified = {"configuration_id": "configuration-example", "configuration_revision": 1,
        "scope": {"tenant_id": selection.tenant_id, "product_id": selection.product_id,
                  "project_id": selection.project_id, "relationship_revision": "1",
                  "owner_id": "owner-example", "visibility": "only_me"},
        "connection_ref": connection_ref, "account_id": account, "region": region, "role_arn": role,
        "source_role_qualification": qualification,
        "authorization": {"actor_id": "owner-example", "delegation_id": "delegation-example",
                          "delegation_revision": 1}}
    client = Mock()
    client.create_agent_profile.side_effect = denial()
    client.get_agent_profile.side_effect = denial(code="ResourceNotFoundException", operation="GetAgentProfile", status=404)
    client.list_agent_profiles.return_value = {"items": []}
    client.list_agent_contexts.return_value = {"items": []}
    provider = ProfileBindingProvider(client, selection, connection_ref)
    h = SimpleNamespace(sessions=sessions, selection=selection, verified=verified, client=client, provider=provider)

    def store(session):
        return BindingStore(session, selection.tenant_id, selection.product_id, selection.project_id, "well_architected")

    async with sessions() as session:
        session.add(Configuration(tenant_id=selection.tenant_id, configuration_id=verified["configuration_id"],
            product_id=selection.product_id, project_id=selection.project_id, service_id="well_architected",
            relationship_revision="1", owner_id="owner-example", current_revision=1, handoff_state="linked"))
        session.add(ConfigurationVersion(tenant_id=selection.tenant_id, configuration_id=verified["configuration_id"],
            revision=1, settings={"well_architected": {"execution_role_ref": {"record_id": execution}, "pillars": ["SECURITY"]}},
            inherited_fields=[], gaps=[], state="ready", hash="a" * 64))
        await session.commit()
        operation = await store(session).start({"action": "create", "configuration_revision": 1}, "original-create", verified)
        h.operation_id = operation.operation_id
        h.intent = await session.get(SetupIntent, (selection.tenant_id, h.operation_id))
        h.original_request, h.original_hash = deepcopy(h.intent.request), h.intent.intent_hash
    h.request = create_request(selection, h.operation_id)
    h.arn = rejection_binding(h.intent, selection)["profile_arn"]
    h.store = store

    async def latest(session):
        return await session.scalar(select(SetupWork).where(SetupWork.operation_id == h.operation_id)
                                    .order_by(SetupWork.generation.desc()).limit(1))

    async def run():
        async with sessions() as session:
            work = await latest(session)
            envelope = {"schema_version": "1.0", "work_id": work.work_id, "generation": work.generation}
        h.current = datetime.now(UTC)

        async def authorize(intent, claim):
            return verified, provider

        return await execute_setup_work(sessions, envelope, authorize, now=h.current, clock=lambda: h.current)

    async def reconcile(key="reconcile-1"):
        async with sessions() as session:
            # Advance the previous lease for tests that model a later owner request.
            work = await latest(session)
            if work.completed_at is None:
                work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
                await session.commit()
            return await store(session).request_reconcile(h.operation_id, "Permission repaired", key, verified)

    async def snapshot():
        async with sessions() as session:
            operation = await session.get(BindingOperation, (selection.tenant_id, h.operation_id))
            intent = await session.get(SetupIntent, (selection.tenant_id, h.operation_id))
            assert intent.request == h.original_request and intent.intent_hash == h.original_hash
            assert await session.scalar(select(func.count()).select_from(SetupIntent)) == 1
            return operation

    def succeed():
        client.create_agent_profile.side_effect = lambda **request: {"arn": h.arn}
        client.get_agent_profile.side_effect = lambda **request: {
            "arn": h.arn, "name": h.request["name"], "tags": h.request["tags"],
            "pillars": ["SECURITY"], "executionRoleArn": execution, "aggregationConfiguration": [],
            "eligibleForArchitectureGeneration": True, "fieldErrors": [],
        }

    h.run, h.reconcile, h.snapshot, h.latest, h.succeed = run, reconcile, snapshot, latest, succeed
    try:
        yield h
    finally:
        await engine.dispose()


@pytest.mark.asyncio
async def test_initial_rejection_is_durable_and_never_automatically_retried(setup):
    h = setup
    assert await h.run()
    op = await h.snapshot()
    assert (op.state, op.attempts, op.reconcile_checks, op.gaps) == ("outcome_unknown", 1, 0, ["native_create_rejected"])
    record = op.readback_ref["rejections"][0]
    assert record["attempt"] == 1 and record["consumed_by_work_id"] is None
    assert record["receipt"]["proof"]["provider_request_id"] == "original-provider-request"
    assert "PRIVATE" not in str(op.readback_ref)
    async with h.sessions() as session:
        assert (await h.latest(session)).completed_at is not None
    assert not await h.run()
    assert h.client.create_agent_profile.call_count == 1
    assert "deletionProtection" not in h.client.create_agent_profile.call_args.kwargs


@pytest.mark.asyncio
async def test_explicit_reconcile_consumes_proof_before_same_request_and_completes_latest_work(setup):
    h = setup
    await h.run()
    await h.reconcile()
    original = h.provider.create

    async def retry(intent, verified):
        op = await h.snapshot()
        assert op.attempts == 2 and op.readback_ref["rejections"][0]["consumed_by_work_id"] is not None
        h.succeed()
        return await original(intent, verified)

    h.provider.create = retry
    assert await h.run()
    op = await h.snapshot()
    assert (op.state, op.attempts, op.reconcile_checks) == ("succeeded", 2, 1)
    assert [call.kwargs for call in h.client.create_agent_profile.call_args_list] == [h.request, h.request]
    assert h.request["clientToken"] == hashlib.sha256(f"{h.selection.scope_fingerprint()}:{h.operation_id}".encode()).hexdigest()
    async with h.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Binding)) == 1
        works = (await session.scalars(select(SetupWork).order_by(SetupWork.generation))).all()
        assert len(works) == 2 and all(work.completed_at is not None for work in works)
    assert h.client.delete_agent_profile.call_count == h.client.update_agent_profile.call_count == 0


@pytest.mark.asyncio
async def test_historical_audit_receipt_reopens_the_original_attempt_without_replacing_it(setup):
    h = setup
    h.client.create_agent_profile.side_effect = denial(retries=None)
    await h.run()
    assert (await h.snapshot()).readback_ref is None
    receipt = {"binding": rejection_binding(h.intent, h.selection), "proof": {
        "source": "independent_cloudtrail_read", "provider_request_id": "original-provider-request",
        "error_code": "AccessDenied", "event_id": "original-audit-event", "event_sha256": "b" * 64,
        "event_time": datetime.now(UTC).isoformat(), "observed_at": datetime.now(UTC).isoformat(),
    }}
    async with h.sessions() as session:
        work = await h.latest(session)
        work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
        await session.commit()
        await h.store(session).request_reconcile(h.operation_id, "Verified original denial", "historical-reconcile",
                                                 {**h.verified, "profile_create_rejection": receipt})
    original = h.provider.create

    async def retry(intent, verified):
        h.succeed()
        return await original(intent, verified)

    h.provider.create = retry
    await h.run()
    op = await h.snapshot()
    assert op.state == "succeeded" and op.attempts == 2 and op.reconcile_checks == 1
    assert op.readback_ref["rejections"][0]["receipt"] == receipt
    assert op.readback_ref["rejections"][0]["consumed_by_work_id"] is not None
    assert [call.kwargs for call in h.client.create_agent_profile.call_args_list] == [h.request, h.request]


async def retain_blocked_profile(h, *, rejected_first=False):
    if rejected_first:
        await h.run()
        await h.reconcile()
    original_create = h.provider.create

    async def blocked_readback(intent, verified):
        # The old validator retained successful native creation but rejected
        # the basic Profile representation. Correcting it must only reread.
        h.succeed()
        native = await original_create(intent, verified)
        return {**native, "state": "blocked", "gaps": ["resource_discovery_enabled"]}

    h.provider.create = blocked_readback
    await h.run()
    operation = await h.snapshot()
    assert operation.state == "blocked" and operation.creation_receipt is not None
    h.client.list_agent_profiles.return_value = {"items": [{"arn": h.arn, "name": h.request["name"]}]}
    h.provider.create = original_create
    return operation


@pytest.mark.asyncio
@pytest.mark.parametrize("rejected_first", [False, True])
async def test_blocked_created_profile_reconciles_read_only_preserving_receipt_and_history(setup, rejected_first):
    h = setup
    before = await retain_blocked_profile(h, rejected_first=rejected_first)
    async with h.sessions() as session:
        assert (await h.latest(session)).completed_at is not None
    assert not await h.run()
    await h.reconcile("read-existing-profile")
    await h.reconcile("read-existing-profile")
    assert await h.run()
    after = await h.snapshot()
    assert after.state == "succeeded" and after.gaps == []
    assert after.attempts == before.attempts == (2 if rejected_first else 1)
    assert after.reconcile_checks == before.reconcile_checks + 1
    assert after.creation_receipt == before.creation_receipt
    assert after.native_resource_ref == before.native_resource_ref
    assert after.readback_ref == before.readback_ref
    async with h.sessions() as session:
        binding = await session.get(Binding, (h.selection.tenant_id, after.binding_id))
        assert binding.state == "ready" and binding.ownership == "adp_created"
        assert binding.creation_receipt == before.creation_receipt
        assert await session.scalar(select(func.count()).select_from(Binding)) == 1
        works = (await session.scalars(select(SetupWork).order_by(SetupWork.generation))).all()
        assert len(works) == before.attempts + 1 and all(w.completed_at is not None for w in works)
    assert h.client.create_agent_profile.call_count == before.attempts
    assert h.client.update_agent_profile.call_count == h.client.delete_agent_profile.call_count == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("failure", ["absent", "denied", "drift", "different_profile"])
async def test_created_profile_failed_readback_never_recreates_or_rewrites_ownership(setup, failure):
    h = setup
    before = await retain_blocked_profile(h, rejected_first=True)
    if failure == "absent":
        h.client.list_agent_profiles.return_value = {"items": []}
    elif failure == "denied":
        h.client.get_agent_profile.side_effect = denial(operation="GetAgentProfile")
    elif failure == "drift":
        original_read = h.client.get_agent_profile.side_effect
        h.client.get_agent_profile.side_effect = lambda **kw: {**original_read(**kw), "aggregationConfiguration": [{}]}
    else:
        h.client.list_agent_profiles.return_value = {"items": [{"arn": h.arn + "-other", "name": h.request["name"]}]}
    await h.reconcile("read-existing-profile")
    assert await h.run()
    after = await h.snapshot()
    assert after.state == "outcome_unknown" and after.gaps == ["native_identity_unconfirmed"]
    assert after.attempts == before.attempts
    assert after.native_resource_ref == before.native_resource_ref
    assert after.creation_receipt == before.creation_receipt and after.readback_ref == before.readback_ref
    assert h.client.create_agent_profile.call_count == before.attempts
    async with h.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(Binding)) == 0


@pytest.mark.asyncio
@pytest.mark.parametrize("tamper", ["missing_receipt", "missing_reference", "wrong_intent", "wrong_arn", "wrong_role", "exhausted"])
async def test_blocked_profile_reconcile_requires_intact_receipt_and_remaining_attempts(setup, tamper):
    h = setup
    await retain_blocked_profile(h)
    async with h.sessions() as session:
        operation = await session.get(BindingOperation, (h.selection.tenant_id, h.operation_id))
        if tamper == "missing_receipt":
            operation.creation_receipt = None
        elif tamper == "missing_reference":
            operation.native_resource_ref = None
        elif tamper == "wrong_intent":
            operation.creation_receipt = {**operation.creation_receipt, "intent_hash": "f" * 64}
        elif tamper == "wrong_arn":
            operation.native_resource_ref = {**operation.native_resource_ref, "record_id": h.arn + "-other"}
            operation.creation_receipt = {**operation.creation_receipt, "native_resource_ref": operation.native_resource_ref}
        elif tamper == "wrong_role":
            operation.creation_receipt = {**operation.creation_receipt, "provider_identity": {}}
        else:
            operation.reconcile_checks = 3
        await session.commit()
    with pytest.raises(HTTPException):
        await h.reconcile("read-existing-profile")
    async with h.sessions() as session:
        assert await session.scalar(select(func.count()).select_from(SetupWork)) == 1
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.parametrize("change", [
    {"retries": 1}, {"retries": None}, {"retries": False}, {"request_id": None},
    {"request_id": "unsafe\nrequest"}, {"operation": "GetAgentProfile"}, {"status": 500}, {"code": "ThrottlingException"},
])
def test_only_exact_initial_sdk_denial_is_proof(change):
    assert initial_rejection(denial(**change), {"clientToken": "original"}) is None


@pytest.mark.asyncio
@pytest.mark.parametrize("error", [denial(retries=1), denial(retries=None), denial(request_id=None),
                                    TimeoutError("lost"), ReadTimeoutError(endpoint_url="https://example.test")])
async def test_ambiguous_create_has_no_rejection_proof(setup, error):
    h = setup
    h.client.create_agent_profile.side_effect = error
    await h.run()
    op = await h.snapshot()
    assert op.state == "outcome_unknown" and op.readback_ref is None and op.attempts == 1
    await h.reconcile()
    await h.run()
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.asyncio
async def test_denied_get_after_create_is_not_create_rejection(setup):
    h = setup
    h.client.create_agent_profile.side_effect = None
    h.client.create_agent_profile.return_value = {"arn": h.arn}
    h.client.get_agent_profile.side_effect = denial(operation="GetAgentProfile")
    await h.run()
    op = await h.snapshot()
    assert op.state == "outcome_unknown" and op.readback_ref is None


@pytest.mark.asyncio
async def test_lost_retry_response_cannot_reuse_consumed_proof_and_limit_remains_three(setup):
    h = setup
    await h.run()
    h.client.create_agent_profile.side_effect = TimeoutError("response lost")
    for index in range(1, 4):
        await h.reconcile(f"reconcile-{index}")
        await h.run()
        op = await h.snapshot()
        assert op.attempts == 2 and op.reconcile_checks == index and op.state == "outcome_unknown"
        assert op.readback_ref["rejections"][0]["consumed_by_work_id"] is not None
    with pytest.raises(HTTPException) as exhausted:
        await h.reconcile("reconcile-4")
    assert exhausted.value.detail["code"] == "reconcile_not_available"
    assert h.client.create_agent_profile.call_count == 2


@pytest.mark.asyncio
async def test_denied_native_get_cannot_prove_absence_or_consume_receipt(setup):
    h = setup
    await h.run()
    await h.reconcile()
    h.client.get_agent_profile.side_effect = denial(operation="GetAgentProfile")
    with pytest.raises(ClientError):
        await h.run()
    op = await h.snapshot()
    assert op.attempts == 1 and op.readback_ref["rejections"][0]["consumed_by_work_id"] is None
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.asyncio
async def test_malformed_native_list_cannot_prove_absence(setup):
    h = setup
    await h.run()
    await h.reconcile()
    h.client.list_agent_profiles.return_value = {"items": [{"arn": "profile-with-unknown-name"}]}
    with pytest.raises(ProfileIdentityError):
        await h.run()
    op = await h.snapshot()
    assert op.attempts == 1 and op.readback_ref["rejections"][0]["consumed_by_work_id"] is None
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("change", ["expired", "fence", "generation", "blocked"])
async def test_claim_changed_after_absence_cannot_create(setup, change):
    h = setup
    await h.run()
    await h.reconcile()
    absence = h.provider.confirm_create_absent

    async def changed_after_absence(intent, verified):
        assert await absence(intent, verified)
        if change == "expired":
            h.current += timedelta(seconds=301)
        else:
            async with h.sessions() as session:
                work = await h.latest(session)
                if change == "fence":
                    work.fence += 1
                elif change == "generation":
                    work.generation += 1
                else:
                    work.blocked_at = h.current
                await session.commit()
        return True

    h.provider.confirm_create_absent = changed_after_absence
    await h.run()
    op = await h.snapshot()
    assert op.attempts == 1 and op.readback_ref["rejections"][0]["consumed_by_work_id"] is None
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.asyncio
async def test_native_generation_barrier_prevents_rejected_create_retry(setup):
    h = setup
    await h.run()
    await h.reconcile()
    async with h.sessions() as session:
        session.add(Run(tenant_id=h.selection.tenant_id, run_id="active-run", product_id=h.selection.product_id,
            project_id=h.selection.project_id, service_id="well_architected", configuration_id="configuration-example",
            configuration_revision=1, binding_id="binding-example", binding_generation=1, trigger_id="manual", input={},
            state="running", deadline_at=datetime.now(UTC) + timedelta(hours=1)))
        await session.commit()
    with pytest.raises(HTTPException) as barrier:
        await h.run()
    assert barrier.value.detail["code"] == "native_generation_active"
    assert h.client.create_agent_profile.call_count == 1
    assert (await h.snapshot()).attempts == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("field", ["intent_hash", "request_sha256", "provider_identity"])
async def test_mismatched_rejection_binding_cannot_create(setup, field):
    h = setup
    await h.run()
    async with h.sessions() as session:
        op = await session.get(BindingOperation, (h.selection.tenant_id, h.operation_id))
        history = deepcopy(op.readback_ref)
        history["rejections"][0]["receipt"]["binding"][field] = "foreign"
        op.readback_ref = history
        await session.commit()
    await h.reconcile()
    with pytest.raises(ValueError):
        await h.run()
    assert h.client.create_agent_profile.call_count == 1


@pytest.mark.asyncio
async def test_replayed_provider_request_id_cannot_supply_new_retry_evidence(setup):
    h = setup
    await h.run()
    await h.reconcile()
    with pytest.raises(HTTPException) as reused:
        await h.run()
    assert reused.value.detail["code"] == "create_rejection_already_recorded"
    op = await h.snapshot()
    assert op.attempts == 2 and len(op.readback_ref["rejections"]) == 1
    assert op.readback_ref["rejections"][0]["consumed_by_work_id"] is not None
