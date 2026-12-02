# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Native ancillary closure keeps historical paid apply admission and budget intact.

Only the protected authority transport is replaced with a real scoped SQL reader.
Claims, audit, provider intent, cancellation, settlement and ledger are maintained
implementations against disposable PostgreSQL; no cloud or executor can run.
"""

import json
import asyncio
from datetime import UTC, datetime, timedelta
from dataclasses import replace
from types import SimpleNamespace

import pytest
from harness_jobs.execution import CallOutcome, OperationExecutor
from harness_jobs.execution_plan import admitted_steps, step_key
from harness_jobs.identity import OperationRefused, ResolvedPrincipal
from harness_jobs.leases import read_lease
from harness_jobs.recovery import sweep_scoped_expired_leases
from harness_jobs.recovery_grant import RecoveryGrant, lock_recovery_grant
from harness_jobs.store import _record
from superplane_executor.authority import VerifiedOperation
from superplane_executor.recovery import ScopedRecovery
from workspace_provisioning.partial_apply_recovery_registration import (
    registration_values,
)
from workspace_provisioning.partial_apply_request import (
    registration_values as execution_registration,
)
from workspace_provisioning.recovery import LifecycleRecovery
from workspace_provisioning.runtime import validate_phase
from workspace_provisioning.runtime_config import LifecycleRefused

from app.models.controller_execution import ControllerExecutionAccounting
from app.models.operation_approval import OperationSettlementReceipt
from app.models.lifecycle import WorkspaceLifecycleEffect
from app.services.preparation_cancellation import PreparationCancellationService
from app.services.operation_approvals import ApprovalDenied
from tests.test_lifecycle_api_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
    lifecycle as lifecycle,
    pytestmark as pytestmark,
)
from tests.test_partial_apply_preparation_postgres import partial as base_partial  # noqa: F401
from tests.test_lifecycle_observer_postgres import observation as observation, snapshot


@pytest.fixture(params=[1, 2])
async def partial(base_partial, request):
    if request.param == 2:
        evidence = base_partial[3]
        evidence.update(
            version=2,
            inspection_id="1" * 16,
            checked_at=(datetime.now(UTC) - timedelta(hours=2)).isoformat(),
            expires_at=(datetime.now(UTC) - timedelta(hours=1)).isoformat(),
        )
    return base_partial


async def expire(context, operation_id):
    async with context.connections.connect() as db:
        await db.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour', "
            "runtime_deadline=clock_timestamp()-interval '1 hour' WHERE operation_id=$1",
            operation_id,
        )
        await db.execute(
            "UPDATE harness_provider_call_intent SET reconcile_after=clock_timestamp()-interval '1 hour' WHERE operation_id=$1",
            operation_id,
        )


async def intent(context, operation_id):
    async with context.connections.connect() as db:
        await db.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()+interval '1 hour', "
            "runtime_deadline=clock_timestamp()+interval '1 hour' WHERE operation_id=$1",
            operation_id,
        )
        lease = await read_lease(db, operation_id=operation_id)
        record = _record(
            await db.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1", operation_id
            )
        )
        (step,) = admitted_steps(record)
    await OperationExecutor(lease, connect=context.connections.connect).record_intent(
        idempotency_key=step_key(record, step),
        provider=step.provider,
        operation_kind=step.operation_kind,
        target=step.target,
    )
    await expire(context, operation_id)


async def protected_source(context, source_id):
    async with context.connections.connect() as db:
        return {
            table: [
                dict(r)
                for r in await db.fetch(
                    "SELECT * FROM " + table + " WHERE operation_id=$1 ORDER BY 1",
                    source_id,
                )
            ]
            for table in (
                "harness_operations",
                "harness_operation_leases",
                "harness_approval_consumption",
                "harness_provider_call_intent",
                "harness_recovery_settlements",
            )
        } | {
            "workspace": dict(await db.fetchrow("SELECT * FROM workspaces")),
            "budget": dict(
                await db.fetchrow(
                    "SELECT b.* FROM operation_budget_reservations b JOIN harness_approval_consumption a USING(reservation_id) WHERE a.operation_id=$1",
                    source_id,
                )
            ),
            "registration": [
                dict(r)
                for r in await db.fetch(
                    "SELECT * FROM workspace_partial_apply_preparations"
                )
            ],
        }


@pytest.fixture
async def closed_preparation(observation, ledger):
    context, workspace, source_id, preparation_id, _, _ = observation
    context.composition.ledger = ledger[0]
    async with context.sessions.kw["bind"].begin() as db:
        for model in (
            WorkspaceLifecycleEffect,
            ControllerExecutionAccounting,
            OperationSettlementReceipt,
        ):
            await db.run_sync(model.__table__.create)
    await intent(context, source_id)
    principal = ResolvedPrincipal(
        str(context.org_id),
        workspace,
        "fresh-recovery#1",
        frozenset({"workspace:recover"}),
    )
    pool = SimpleNamespace(acquire=context.connections.connect)
    provider = SimpleNamespace(domain_pool=pool, execution_pool=pool)
    source_recovery = ScopedRecovery(
        provider, principal=principal, operation_id=source_id, ledger=ledger[0]
    )

    async def observe(*_):
        return CallOutcome.UNKNOWN, "original retained apply fixture", None

    async def prepare(lease, _):
        source_recovery.prepared[lease.operation_id, lease.fence_token] = {
            "inventory_complete": False,
            "release_permitted": False,
            "may_mark_released": False,
            "resource_dispositions": {},
            "exposure": "unresolved",
        }
        return False

    for _ in range(3):
        await expire(context, source_id)
        async with context.connections.connect() as db:
            result = await sweep_scoped_expired_leases(
                db,
                principal=principal,
                candidates={source_id},
                observe_claim=observe,
                prepare_settlement=prepare,
                on_settled=source_recovery._settled,
                max_operations=1,
            )
    assert result.results[0].action == "unknown"
    assert await source_recovery.deliver_pending() == (source_id,)

    async def resolve_recovery(lease):
        grant = RecoveryGrant(principal, lease)
        async with context.connections.connect() as db, db.transaction():
            if not await lock_recovery_grant(db, grant):
                raise OperationRefused("fixture protected recovery authority refused")
            row = await db.fetchrow(
                "SELECT o.job_id,o.plan_digest,o.request_payload,a.reservation_state,a.max_resource_units,a.max_runtime_seconds,a.max_cost_micros "
                "FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) WHERE o.operation_id=$1 AND o.org_id=$2 AND o.workspace_id=$3",
                lease.operation_id,
                lease.org_id,
                lease.workspace_id,
            )
        return VerifiedOperation(grant, **dict(row))

    worker = SimpleNamespace(
        policy_file=context.config,
        connect=context.connections.connect,
        domain_connect=context.connections.connect,
        authority=SimpleNamespace(resolve_recovery=resolve_recovery),
    )
    recovery = LifecycleRecovery(
        provider,
        principal=principal,
        operation_id=preparation_id,
        context=worker,
        ledger=ledger[0],
    )
    return context, workspace, source_id, preparation_id, recovery


async def cancellation(case, *, version=None, fence=None, actor="requester"):
    context, workspace, _, preparation_id, _ = case
    async with context.connections.connect() as db:
        row = await db.fetchrow(
            "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
            preparation_id,
        )
    with context.actor(actor, workspace):
        return await PreparationCancellationService(
            context.sessions, context.composition
        ).cancel(
            workspace,
            preparation_id,
            expected_version=row["version"] if version is None else version,
            expected_fence=row["fence_token"] if fence is None else fence,
        )


async def test_historical_registration_is_recovery_only(closed_preparation):
    context, workspace, source_id, preparation_id, recovery = closed_preparation
    before = await protected_source(context, source_id)
    async with context.connections.connect() as db:
        values, _ = await registration_values(
            db,
            db,
            operation_id=preparation_id,
            org_id=str(context.org_id),
            workspace_id=workspace,
        )
        assert (
            values["recovery_source_receipt"]
            == before["harness_recovery_settlements"][0]["receipt_id"]
        )
        with pytest.raises(LifecycleRefused):
            await execution_registration(
                db,
                db,
                operation_id=preparation_id,
                org_id=str(context.org_id),
                workspace_id=workspace,
            )
        row = dict(
            await db.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1", preparation_id
            )
        )
    assert await context.composition.dispatcher._registration(
        {**row, "mode": "recovery"}
    )
    with pytest.raises(LifecycleRefused):
        await context.composition.dispatcher._registration(row)
    operation = await recovery._paid_operation()
    await validate_phase(operation, recovery.context, require_fresh=False)
    from harness_jobs.execution_rpc import ExecutionGrant

    with pytest.raises(LifecycleRefused):
        await validate_phase(
            replace(
                operation,
                grant=ExecutionGrant(
                    replace(
                        operation.grant.principal,
                        subject=operation.grant.lease.holder,
                        permissions=frozenset({"workspace:provision"}),
                    ),
                    operation.grant.lease,
                ),
            ),
            recovery.context,
            require_fresh=False,
        )
    assert await protected_source(context, source_id) == before


@pytest.mark.parametrize("delivered", [False, True])
async def test_native_empty_observation_then_cancellation_is_exact_and_idempotent(
    closed_preparation, delivered
):
    context, _, source_id, preparation_id, recovery = closed_preparation
    if delivered:
        async with context.connections.connect() as db:
            await db.execute(
                "UPDATE harness_dispatch_outbox SET delivered_at=clock_timestamp() WHERE operation_id=$1",
                preparation_id,
            )
    before = await protected_source(context, source_id)
    (observed,) = await recovery.run(limit=1)
    assert observed.action == "retried" and observed.budget_disposition == "retain"
    result = await cancellation(closed_preparation)
    assert result["state"] == "cancelled" and result["closed_at"] is not None
    assert (
        result["source_apply_changed"] is False and result["cleanup_required"] is False
    )
    assert result["reservation_state"] == ("retained" if delivered else "released")
    repeated = await cancellation(
        closed_preparation, version=result["version"] - 1, fence=result["fence_token"]
    )
    assert repeated == result
    async with context.connections.connect() as db:
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                preparation_id,
            )
            == 0
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
                preparation_id,
            )
            == 0
        )
        assert await db.fetchval(
            "SELECT state FROM operation_budget_reservations b JOIN harness_approval_consumption a USING(reservation_id) WHERE a.operation_id=$1",
            preparation_id,
        ) == ("retained" if delivered else "released")
    assert await protected_source(context, source_id) == before


async def test_interrupted_intent_closes_unknown_and_retains_both_budgets(
    closed_preparation,
):
    context, _, source_id, preparation_id, recovery = closed_preparation
    await intent(context, preparation_id)
    before = await protected_source(context, source_id)
    for index in range(3):
        await expire(context, preparation_id)
        (result,) = await recovery.run(limit=1)
        if index == 2 and result.action != "unknown":
            from harness_jobs.execution import read_call

            async with context.connections.connect() as db:
                lease = await read_lease(db, operation_id=preparation_id)
                key = await db.fetchval(
                    "SELECT idempotency_key FROM harness_provider_call_intent WHERE operation_id=$1",
                    preparation_id,
                )
                call = await read_call(db, idempotency_key=key)
            await recovery.proposals.accounting(lease, [call])
        assert result.action == ("deferred" if index < 2 else "unknown")
        assert result.budget_disposition == "retain"
    async with context.connections.connect() as db:
        row = await db.fetchrow(
            "SELECT o.state,o.cleanup_required,l.closed_at,a.reservation_state FROM harness_operations o JOIN harness_operation_leases l USING(operation_id) JOIN harness_approval_consumption a USING(operation_id) WHERE o.operation_id=$1",
            preparation_id,
        )
        assert (
            row["state"] == "unknown"
            and row["cleanup_required"] is False
            and row["closed_at"] is not None
        )
        receipt = await db.fetchrow(
            "SELECT * FROM harness_recovery_settlements WHERE operation_id=$1",
            preparation_id,
        )
        assert receipt["delivered_at"] is not None
        payload = json.loads(receipt["accounting"])
        assert payload["budget"] == "retain" and payload["inventory_complete"] is False
        assert payload["interrupted_preparation"]["source_apply_changed"] is False
        assert (
            payload["interrupted_preparation"]["source_retained_receipt"]
            == before["harness_recovery_settlements"][0]["receipt_id"]
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1",
                preparation_id,
            )
            == 1
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_retries WHERE operation_id=$1",
                preparation_id,
            )
            == 0
        )
    assert await recovery.run(limit=1) == ()
    assert await protected_source(context, source_id) == before


@pytest.mark.parametrize(
    "change",
    [
        "source-version",
        "source-claim",
        "source-budget",
        "shared-budget",
        "source-cleanup",
        "source-cancel",
        "workspace",
        "registry-fence",
        "registry-evidence",
        "accepted-receipt",
        "preparation-runtime",
        "requester",
    ],
)
async def test_changed_retained_source_or_registration_never_publishes_or_claims(
    closed_preparation, change
):
    context, workspace, source_id, preparation_id, recovery = closed_preparation
    async with context.connections.connect() as db:
        if change == "source-version":
            await db.execute(
                "UPDATE harness_operations SET version=version+1 WHERE operation_id=$1",
                source_id,
            )
        elif change == "source-claim":
            await db.execute(
                "UPDATE harness_operation_leases SET closed_holder='other-recovery' WHERE operation_id=$1",
                source_id,
            )
        elif change == "source-budget":
            await db.execute(
                "UPDATE operation_budget_reservations SET state='confirmed' WHERE reservation_id=(SELECT reservation_id FROM harness_approval_consumption WHERE operation_id=$1)",
                source_id,
            )
        elif change == "shared-budget":
            await db.execute(
                "UPDATE harness_approval_consumption SET max_cost_micros=max_cost_micros+1 WHERE operation_id=$1",
                source_id,
            )
            await db.execute(
                "UPDATE operation_budget_reservations SET max_cost_micros=max_cost_micros+1 WHERE reservation_id=(SELECT reservation_id FROM harness_approval_consumption WHERE operation_id=$1)",
                source_id,
            )
        elif change == "source-cleanup":
            await db.execute(
                "UPDATE harness_operations SET cleanup_required=true WHERE operation_id=$1",
                source_id,
            )
        elif change == "source-cancel":
            await db.execute(
                "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
                source_id,
            )
        elif change == "workspace":
            await db.execute(
                "UPDATE workspaces SET provisioning_operation_id='different-operation'"
            )
        elif change == "registry-fence":
            await db.execute(
                "UPDATE workspace_partial_apply_preparations SET source_fence=source_fence+1"
            )
        elif change == "registry-evidence":
            await db.execute(
                "UPDATE workspace_partial_apply_preparations SET owner_evidence_sha256=$1",
                "0" * 64,
            )
        elif change == "accepted-receipt":
            await db.execute(
                "DELETE FROM operation_settlement_receipts WHERE operation_id=$1",
                source_id,
            )
        elif change == "preparation-runtime":
            await db.execute(
                "UPDATE harness_approval_consumption SET max_runtime_seconds=max_runtime_seconds+1 WHERE operation_id=$1",
                preparation_id,
            )
        elif change == "requester":
            await db.execute(
                "UPDATE harness_approval_consumption SET requester='different-human' WHERE operation_id=$1",
                preparation_id,
            )
    before = await snapshot(context)
    with pytest.raises((LifecycleRefused, ApprovalDenied)):
        await recovery.run(limit=1)
    assert await snapshot(context) == before
    with (
        context.actor(workspace_id=workspace),
        pytest.raises((LifecycleRefused, ApprovalDenied)),
    ):
        from app.services.lifecycle_observation import LifecycleObservationService

        service = LifecycleObservationService(context.sessions, context.composition)
        async with context.connections.connect() as db:
            row = await db.fetchrow(
                "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
                preparation_id,
            )
        await service.observe(
            workspace,
            preparation_id,
            expected_version=row["version"],
            expected_fence=row["fence_token"],
        )
    assert await snapshot(context) == before


@pytest.mark.parametrize(
    "change",
    [
        "held",
        "version",
        "fence",
        "requester",
        "call",
        "artifact",
        "effect",
        "allocation",
        "cleanup",
        "enabled",
    ],
)
async def test_cancellation_refuses_any_execution_or_changed_selection(
    closed_preparation, change, monkeypatch
):
    context, _, source_id, preparation_id, recovery = closed_preparation
    if change == "call":
        await intent(context, preparation_id)
    if change not in {"held", "call"}:
        (result,) = await recovery.run(limit=1)
        assert result.action == "retried"
    kwargs = {}
    if change == "version":
        kwargs["version"] = 999
    elif change == "fence":
        kwargs["fence"] = 999
    elif change == "requester":
        kwargs["actor"] = "approver"
    elif change == "enabled":
        from app.config import settings

        monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    else:
        async with context.connections.connect() as db:
            if change == "artifact":
                # Isolated fixture only: model an immutable output now present.
                await db.execute(
                    "UPDATE workspace_lifecycle_artifacts SET source_operation_id=$1",
                    preparation_id,
                )
            elif change == "effect":
                await db.execute(
                    "INSERT INTO workspace_lifecycle_effects(operation_id,org_id,workspace_id,source_payload_digest,source_job_id,phase,effect_key,event,fence_token,holder,attempt_id,recipe_digest,descriptor_digest,descriptor_json,result_json,event_digest) SELECT operation_id,org_id,workspace_id,plan_digest,job_id,'prepare-partial-apply','unexpected','intended',1,'old-worker','old-attempt',plan_digest,plan_digest,'{}','null',plan_digest FROM harness_operations WHERE operation_id=$1",
                    preparation_id,
                )
            elif change == "allocation":
                await db.execute(
                    "INSERT INTO harness_allocation_resource(org_id,workspace_id,allocation_id,resource_id,provider,kind,provider_reference,operation_id,attempt_id,fence_token) SELECT org_id,workspace_id,request_payload::jsonb->'parameters'->>'allocation_id','unexpected','aws','compute','resource',operation_id,'old-attempt',1 FROM harness_operations WHERE operation_id=$1",
                    preparation_id,
                )
            elif change == "cleanup":
                await db.execute(
                    "UPDATE harness_operations SET cleanup_required=true WHERE operation_id=$1",
                    preparation_id,
                )
    before = await snapshot(context)
    source_before = await protected_source(context, source_id)
    with pytest.raises((ApprovalDenied, LifecycleRefused)):
        await cancellation(closed_preparation, **kwargs)
    assert await snapshot(context) == before
    assert await protected_source(context, source_id) == source_before


async def test_cancel_recovers_delivery_loss_without_second_admission(
    closed_preparation, monkeypatch
):
    context, _, source_id, preparation_id, recovery = closed_preparation
    await recovery.run(limit=1)
    async with context.connections.connect() as db:
        selector = await db.fetchrow(
            "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
            preparation_id,
        )
    before = await protected_source(context, source_id)
    ledger = context.composition.ledger
    real = ledger.release

    async def lost_reply(**kwargs):
        await real(**kwargs)
        raise OSError("lost budget acknowledgement")

    monkeypatch.setattr(ledger, "release", lost_reply)
    with pytest.raises(OSError, match="lost budget acknowledgement"):
        await cancellation(closed_preparation)
    monkeypatch.setattr(ledger, "release", real)
    result = await cancellation(
        closed_preparation, version=selector["version"], fence=selector["fence_token"]
    )
    assert result["state"] == "cancelled" and result["reservation_state"] == "released"
    assert await protected_source(context, source_id) == before


async def test_simultaneous_exact_cancellations_close_once(closed_preparation):
    context, _, source_id, preparation_id, recovery = closed_preparation
    await recovery.run(limit=1)
    async with context.connections.connect() as db:
        selector = await db.fetchrow(
            "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
            preparation_id,
        )
    before = await protected_source(context, source_id)
    results = await asyncio.gather(
        *(
            cancellation(
                closed_preparation,
                version=selector["version"],
                fence=selector["fence_token"],
            )
            for _ in range(2)
        )
    )
    assert results[0] == results[1]
    assert results[0]["version"] == selector["version"] + 1
    assert await protected_source(context, source_id) == before


@pytest.mark.parametrize(
    "change",
    [
        "stale-claim",
        "revoked-subject",
        "provider-ref",
        "call-target",
        "missing-audit",
        "artifact",
        "completed-without-artifact",
    ],
)
async def test_interrupted_reader_requires_current_exact_claim_and_original_intent(
    closed_preparation, change
):
    context, _, source_id, preparation_id, recovery = closed_preparation
    await intent(context, preparation_id)
    async with context.connections.connect() as db:
        original = await read_lease(db, operation_id=preparation_id)
    (result,) = await recovery.run(limit=1)
    assert result.action == "deferred"
    async with context.connections.connect() as db:
        lease = await read_lease(db, operation_id=preparation_id)
        key = await db.fetchval(
            "SELECT idempotency_key FROM harness_provider_call_intent WHERE operation_id=$1",
            preparation_id,
        )
        if change == "completed-without-artifact":
            from harness_jobs.execution import reconcile

            await reconcile(
                db,
                idempotency_key=key,
                outcome=CallOutcome.SUCCEEDED,
                detail="fixture completed without available artifact",
                provider_ref=None,
            )
        elif change == "revoked-subject":
            await db.execute(
                "UPDATE harness_recovery_claim_bindings SET subject='other-subject' WHERE operation_id=$1 AND fence_token=$2",
                preparation_id,
                lease.fence_token,
            )
        elif change == "provider-ref":
            await db.execute(
                "UPDATE harness_provider_call_intent SET provider_ref='unexpected-result' WHERE operation_id=$1",
                preparation_id,
            )
        elif change == "missing-audit":
            await db.execute(
                "DELETE FROM harness_execution_audit WHERE operation_id=$1 AND event='record_intent'",
                preparation_id,
            )
        elif change == "artifact":
            await db.execute(
                "UPDATE workspace_lifecycle_artifacts SET source_operation_id=$1",
                preparation_id,
            )
    before = await protected_source(context, source_id)
    with pytest.raises((OperationRefused, LifecycleRefused)):
        if change == "call-target":
            await recovery.proposals.observe(
                lease,
                key,
                "different-provider",
                "prepare-partial-apply",
                "different-target",
            )
        else:
            await recovery.proposals.verified(
                original if change == "stale-claim" else lease, key
            )
    async with context.connections.connect() as db:
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
                preparation_id,
            )
            == 0
        )
        assert (
            await db.fetchval(
                "SELECT closed_at FROM harness_operation_leases WHERE operation_id=$1",
                preparation_id,
            )
            is None
        )
    assert await protected_source(context, source_id) == before
