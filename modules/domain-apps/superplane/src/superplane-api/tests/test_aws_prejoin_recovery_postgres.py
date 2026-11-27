"""Owner-triggered expired prejoin observation through actual fenced settlement."""
# ruff: noqa: F401,F811

import asyncio
import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from app.adapters.operation_dispatch import OperationDispatcher
from app.routers import controller_recovery as routes
from app.routers import heartbeat
from app.services import nebius_execution as neo
from app.services.lifecycle_observation import LifecycleObservationService
from app.services.operation_approvals import ApprovalDenied
from fastapi import HTTPException
from harness_jobs.identity import OperationRefused, ResolvedPrincipal
from harness_jobs.inventory import InventoryAuthority
from starlette.requests import Request
from superplane_executor.recovery import ScopedRecovery
from superplane_executor.recovery_authority import claim_identity
from superplane_executor.recovery_inventory import RecoveryFinalizer

from tests.test_nebius_execution_postgres import (
    installation_postgres_url,
    ledger,
    lifecycle,
    nebius_run,
    registered,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.fixture
async def expired_prejoin(nebius_run, monkeypatch):
    c = nebius_run
    await c.invoke("launch")
    c.hybrid_status = c.down_status = "FAILED"
    await c.invoke("wireguard-node-0")
    await c.invoke("down")
    original_report = InventoryAuthority.observe_report

    async def interrupt(*args, **kwargs):
        raise asyncio.CancelledError()

    monkeypatch.setattr(InventoryAuthority, "observe_report", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await c.invoke()
    monkeypatch.setattr(InventoryAuthority, "observe_report", original_report)
    original_discover = neo.NebiusFinalizer.discover
    calls = 0

    async def interrupt_listing(self, *args):
        nonlocal calls
        calls += 1
        if calls == 2:
            raise asyncio.CancelledError()
        return await original_discover(self, *args)

    monkeypatch.setattr(neo.NebiusFinalizer, "discover", interrupt_listing)
    with pytest.raises(asyncio.CancelledError):
        await c.invoke()
    monkeypatch.setattr(neo.NebiusFinalizer, "discover", original_discover)
    async with c.connections.connect() as connection:
        c.old_calls = [
            dict(r)
            for r in await connection.fetch(
                "SELECT * FROM harness_provider_call_intent ORDER BY created_at"
            )
        ]
        c.old_resources = [
            dict(r)
            for r in await connection.fetch(
                "SELECT * FROM harness_allocation_resource ORDER BY resource_id"
            )
        ]
        c.old_seal = dict(
            await connection.fetchrow("SELECT * FROM harness_allocation_seal")
        )
        c.old_listing = dict(
            await connection.fetchrow(
                "SELECT * FROM harness_provider_listing WHERE state='in_progress'"
            )
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second',runtime_deadline=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
        c.old_lease = dict(
            await connection.fetchrow(
                "SELECT * FROM harness_operation_leases WHERE operation_id=$1",
                c.operation_id,
            )
        )
        c.original = dict(
            await connection.fetchrow(
                "SELECT * FROM harness_operations WHERE operation_id=$1", c.operation_id
            )
        )
    c.provider_calls.clear()
    yield c


@pytest.mark.parametrize("nebius_run", ["aws-prejoin"], indirect=True)
@pytest.mark.parametrize(
    "scenario",
    [
        "absent",
        "owner",
        "version",
        "fence",
        "live",
        "attempts",
        "nodes",
        "activations",
        "gateway",
        "retention",
        "membership",
        "unresolved",
        "present",
        "unknown",
        "claim",
        "request",
        "settlement",
    ],
)
async def test_owner_observation_closes_expired_original_without_provider_replay(
    expired_prejoin, monkeypatch, scenario
):
    c = expired_prejoin
    from app.services import aws_prejoin_recovery

    monkeypatch.setattr(aws_prejoin_recovery, "SkyPilot", neo.SkyPilot)
    produced = []

    async def publish(route, body):
        assert route == "/dispatch" and body["mode"] == "recovery"
        assert body["expected_version"] == c.original["version"]
        assert body["expected_fence"] == c.old_lease["fence_token"]
        produced.append(body)
        return {
            "version": 1,
            "status": "pending",
            **{k: v for k, v in body.items() if not k.startswith("expected_")},
            "domain_org_id": str(c.org_id),
            "adp_org_id": "adp-test",
            "invocation_id": "authenticated-recovery",
            "principal": "authenticated-recovery#1",
            "not_after": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }

    dispatcher = OperationDispatcher(
        c.connections.connect,
        SimpleNamespace(post=publish),
        domain_connect=c.composition.domain_connect,
        enabled=False,
    )
    c.composition.dispatcher = dispatcher
    async with c.connections.connect() as connection:
        if scenario == "live":
            await connection.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()+interval '5 minutes',runtime_deadline=clock_timestamp()+interval '5 minutes'"
            )
        elif scenario == "attempts":
            await connection.execute(
                "UPDATE harness_operation_leases SET attempts=max_attempts"
            )
        elif scenario == "membership":
            await connection.execute(
                "DELETE FROM harness_allocation_resource WHERE kind='network-interface'"
            )
        elif scenario == "unresolved":
            await connection.execute(
                "UPDATE harness_provider_call_intent SET outcome='unknown:fixture unresolved effect' WHERE operation_kind='wireguard-node-0'"
            )
        elif scenario in {"nodes", "activations", "gateway", "retention"}:
            raw = json.loads(
                await connection.fetchval(
                    "SELECT observation::text FROM controller_execution_accounting"
                )
            )
            meta = raw["aws_hybrid_execution"]
            if scenario in {"nodes", "activations"}:
                meta[scenario] = {"0": {"fixture": "retained original effect"}}
            elif scenario == "gateway":
                meta["steps"]["wireguard-gateway-0"] = {
                    "request_id": "original-gateway"
                }
            else:
                meta["retention"]["network_interface_ids"] = []
            await connection.execute(
                "UPDATE controller_execution_accounting SET observation=$1::json",
                json.dumps(raw),
            )

    async def owner_observe():
        with c.actor(
            "foreign" if scenario == "owner" else "requester",
            workspace_id=c.workload_id,
        ):
            return await LifecycleObservationService(c.sessions, c.composition).observe(
                str(c.workload_id),
                c.operation_id,
                expected_version=c.original["version"] + int(scenario == "version"),
                expected_fence=c.old_lease["fence_token"] + int(scenario == "fence"),
            )

    async def assert_pending():
        async with c.connections.connect() as connection:
            assert (
                await connection.fetchval(
                    "SELECT state FROM harness_operations WHERE operation_id=$1",
                    c.operation_id,
                )
                == "running"
            )
            assert await connection.fetchval(
                "SELECT closed_at IS NULL FROM harness_operation_leases WHERE operation_id=$1",
                c.operation_id,
            )
            assert (
                await connection.fetchval(
                    "SELECT state FROM operation_budget_reservations"
                )
                == "confirmed"
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM harness_recovery_settlements"
                )
                == 0
            )

    if scenario in {
        "owner",
        "version",
        "fence",
        "live",
        "attempts",
        "nodes",
        "activations",
        "gateway",
        "retention",
        "membership",
        "unresolved",
    }:
        with pytest.raises((ApprovalDenied, OperationRefused)):
            await owner_observe()
        assert produced == [] and c.provider_calls == []
        await assert_pending()
        return
    result = await owner_observe()
    assert result["observer_kind"] == "failed-aws-prejoin" and len(produced) == 1

    submitter = SimpleNamespace(lease_scopes={"controller_recovery/" + str(c.org_id)})
    monkeypatch.setattr(
        routes, "_authenticated_submitter", AsyncMock(return_value=submitter)
    )
    monkeypatch.setattr(
        heartbeat, "_authenticated_submitter", AsyncMock(return_value=submitter)
    )
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/internal/controller/recovery/inventory",
            "headers": [],
            "app": SimpleNamespace(
                state=SimpleNamespace(trust_composition=c.composition)
            ),
        }
    )
    provider = SimpleNamespace(
        execution_pool=SimpleNamespace(acquire=c.connections.connect),
        domain_pool=SimpleNamespace(acquire=c.composition.domain_connect),
    )

    class Authority:
        async def resolve_recovery(self, lease):
            operation, _, _ = await routes.claim_context(
                request, routes.Claim(**claim_identity(lease))
            )
            return operation

        async def inventory(self, lease, allocation_id):
            result = await routes.inventory(
                routes.InventoryRequest(
                    claim=claim_identity(lease),
                    allocation_id=allocation_id,
                    query_id="fresh-query",
                ),
                request,
                submitter,
            )
            assert result["complete"] and result["observation_only"]
            return result["resources"]

        async def deliver_settlement(self, **receipt):
            return await c.composition.ledger.deliver_settlement(**receipt)

    authority = Authority()
    errors = []
    finalizer = RecoveryFinalizer(provider, authority)

    async def finalize(lease):
        try:
            if scenario == "present":
                c.cloud.exists = True
            elif scenario == "unknown":
                for value in c.hybrid_requests.values():
                    value["status"] = "UNKNOWN"
            elif scenario == "request":
                for value in c.hybrid_requests.values():
                    value["handle"]["operation_id"] = "foreign-operation"
            elif scenario == "claim":
                async with c.connections.connect() as connection:
                    await connection.execute(
                        "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'"
                    )
            accounting = await finalizer(lease)
            if scenario == "settlement":
                accounting["release_permitted"] = False
            return accounting
        except Exception as error:
            errors.append(error)
            raise

    recovery = ScopedRecovery(
        provider,
        principal=ResolvedPrincipal(
            str(c.org_id),
            str(c.workload_id),
            result["principal"],
            frozenset({"workspace:recover"}),
        ),
        finalize=finalize,
        ledger=authority,
        operation_id=c.operation_id,
    )
    if scenario == "settlement":
        with pytest.raises(OperationRefused):
            await asyncio.wait_for(recovery.run(), timeout=30)
        await assert_pending()
        return
    report = await asyncio.wait_for(recovery.run(), timeout=30)
    if scenario in {"present", "unknown", "claim", "request"}:
        assert report[0].action in {"deferred", "skipped"} and errors
        await assert_pending()
        return
    if errors:
        raise errors[0]
    assert len(report) == 1 and report[0].action == "failed", report
    assert await recovery.run() == ()
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "failed"
        )
        assert await connection.fetchval(
            "SELECT closed_at IS NOT NULL FROM harness_operation_leases WHERE operation_id=$1",
            c.operation_id,
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "released"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements WHERE delivered_at IS NOT NULL"
            )
            == 1
        )
        receipt = json.loads(
            await connection.fetchval(
                "SELECT accounting::text FROM harness_recovery_settlements"
            )
        )
        assert receipt["action"] == "failed" and receipt["budget"] == "release"
        assert sorted(receipt["call_dispositions"].values()) == [
            "release",
            "release",
            "settle",
        ]
        assert [
            dict(r)
            for r in await connection.fetch(
                "SELECT * FROM harness_provider_call_intent ORDER BY created_at"
            )
        ] == c.old_calls
        assert [
            dict(r)
            for r in await connection.fetch(
                "SELECT * FROM harness_allocation_resource ORDER BY resource_id"
            )
        ] == c.old_resources
        assert (
            dict(await connection.fetchrow("SELECT * FROM harness_allocation_seal"))
            == c.old_seal
        )
        listing = await connection.fetchrow("SELECT * FROM harness_provider_listing")
        assert (
            listing["query_id"] != c.old_listing["query_id"]
            and listing["state"] == "completed"
        )
        assert listing["fence_token"] > c.old_lease["fence_token"]
    assert c.provider_calls
    assert set(c.provider_calls) <= {
        "/internal/aws-hybrid/identity",
        "/internal/aws-hybrid/inventory",
        "/internal/aws-hybrid/hybrid-action-status",
        "/api/status",
    }
    assert not c.cloud.activations and not c.kube.nodes


@pytest.mark.parametrize("nebius_run", ["aws-prejoin"], indirect=True)
async def test_cancelled_original_preserves_generic_recovery_boundaries(
    expired_prejoin, monkeypatch
):
    """The new narrow closure must not intercept existing cancelled recovery.

    Generic recovery does not yet support this retained Spot/ENI shape. Check its
    original delegation/receipt boundary without inventing successful cleanup.
    """
    from app.services import aws_prejoin_recovery as api_prejoin
    from harness_jobs.leases import fence_expired_lease
    from harness_jobs.recovery import SweepResult
    from superplane_executor import aws_prejoin_recovery, terminal_settlement
    from superplane_executor.recovery_inventory import _ClaimFinalizer

    c = expired_prejoin
    principal = ResolvedPrincipal(
        str(c.org_id),
        str(c.workload_id),
        "current-recovery#1",
        frozenset({"workspace:recover"}),
    )
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        takeover = await fence_expired_lease(
            connection, operation_id=c.operation_id, recovery_principal=principal
        )
    lease = takeover.lease
    submitter = SimpleNamespace(lease_scopes={"controller_recovery/" + str(c.org_id)})
    request = Request(
        {
            "type": "http",
            "method": "POST",
            "path": "/internal/controller/recovery/inventory",
            "headers": [],
            "app": SimpleNamespace(
                state=SimpleNamespace(trust_composition=c.composition)
            ),
        }
    )
    operation, target, _ = await routes.claim_context(
        request, routes.Claim(**claim_identity(lease))
    )
    monkeypatch.setattr(
        api_prejoin,
        "inventory",
        AsyncMock(side_effect=AssertionError("cancelled operation intercepted")),
    )
    monkeypatch.setattr(
        aws_prejoin_recovery,
        "read",
        AsyncMock(side_effect=AssertionError("cancelled strict read")),
    )

    @asynccontextmanager
    async def generic_provider(*args):
        raise RuntimeError("existing generic observer selected")
        yield  # pragma: no cover

    monkeypatch.setattr(routes, "observation_provider", generic_provider)
    with pytest.raises(RuntimeError, match="existing generic observer selected"):
        await routes.inventory(
            routes.InventoryRequest(
                claim=claim_identity(lease),
                allocation_id=operation.request.parameters["allocation_id"],
                query_id="cancelled-query",
            ),
            request,
            submitter,
        )
    provider = SimpleNamespace(
        execution_pool=SimpleNamespace(acquire=c.connections.connect),
        domain_pool=SimpleNamespace(acquire=c.composition.domain_connect),
    )
    finalizer = _ClaimFinalizer(provider, None, lease)
    original_accounting = {
        "release_permitted": False,
        "inventory_complete": True,
        "may_mark_released": False,
    }
    monkeypatch.setattr(
        finalizer,
        "accounting_with_costs",
        AsyncMock(return_value=original_accounting.copy()),
    )
    projection = AsyncMock()
    monkeypatch.setattr(finalizer, "_persist_observation", projection)
    await finalizer.persist(
        operation, target, [], SimpleNamespace(inventory=SimpleNamespace(complete=True))
    )
    assert finalizer.payload == original_accounting and projection.await_count == 1
    recovery = ScopedRecovery(
        provider, principal=principal, operation_id=c.operation_id
    )
    recovery.prepared[c.operation_id, lease.fence_token] = original_accounting
    record = AsyncMock()
    monkeypatch.setattr(terminal_settlement, "record_settlement", record)
    result = SweepResult(
        c.operation_id, "unknown", "existing cancellation outcome", "mixed"
    )
    async with c.connections.connect() as connection:
        await recovery._settled(connection, lease, result)
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_recovery_settlements"
            )
            == 0
        )
        assert (
            await connection.fetchval("SELECT state FROM operation_budget_reservations")
            == "confirmed"
        )
    assert record.await_args.args[2] is result
    api_prejoin.inventory.assert_not_awaited()
    aws_prejoin_recovery.read.assert_not_awaited()
