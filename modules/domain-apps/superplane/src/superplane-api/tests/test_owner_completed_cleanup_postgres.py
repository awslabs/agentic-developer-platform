"""Completed original hybrid plans finalize under fresh owner recovery authority."""

# ruff: noqa: F811
import json
from unittest.mock import AsyncMock

import pytest
from sqlalchemy import select

from app.adapters import owner_cleanup_aws
from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.models.deployment import Deployment
from app.services import cancelled_execution_cleanup as cleanup
from app.services import deployment_operations, nebius_execution
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize("nebius_run", ["nebius", "aws", "aws-native"], indirect=True)
@pytest.mark.parametrize("retained", [False, True])
async def test_owner_finalizes_original_complete_plan(
    nebius_run, monkeypatch, retained
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    await c.invoke("launch")
    for i in range(2):
        for action in (
            "wireguard-node",
            "wireguard-gateway",
            "join-node",
            "finalize-node",
        ):
            await c.invoke(f"{action}-{i}")
    await c.invoke("down")
    c.kube.nodes.clear()
    for i in range(2):
        await c.invoke(f"cleanup-node-{i}")
    # Old API request rows can expire. Complete native outcomes still retain
    # their original provenance; fresh resource observations remain mandatory.
    monkeypatch.setattr(
        nebius_execution,
        "status_for",
        AsyncMock(
            side_effect=AssertionError("expired SkyPilot request must not be needed")
        ),
    )
    if retained:
        for command in c.cloud.commands.values():
            if "shared_gateway_preserved" in command["StandardOutputContent"]:
                command["Status"] = "InProgress"
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    monkeypatch.setattr(owner_cleanup_aws, "session", AsyncMock(return_value=c.cloud))
    monkeypatch.setattr(owner_cleanup_aws, "metadata", AsyncMock())
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            await cleanup.observe_cancelled(
                c.api_request,
                c.composition,
                intent,
                deployment_operations.stored_preview(intent),
                c.operation_id,
            )
    assert not any(
        p
        in {
            "/launch",
            "/down",
            "/internal/nebius/hybrid-action",
            "/internal/aws-hybrid/hybrid-action",
        }
        for p in c.provider_calls[len(before) :]
    )
    assert owner_cleanup_aws.session.await_count == 1
    async with c.connections.connect() as connection:
        state = await connection.fetchval(
            "SELECT state FROM harness_operations WHERE operation_id=$1", c.operation_id
        )
        if retained:
            assert state == "running"
            assert (
                await connection.fetchval(
                    "SELECT closed_at FROM harness_operation_leases WHERE operation_id=$1",
                    c.operation_id,
                )
                is None
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
                    c.operation_id,
                )
                == 0
            )
        else:
            assert state == "cancelled"
            raw = await connection.fetchval(
                "SELECT accounting FROM harness_recovery_settlements WHERE operation_id=$1",
                c.operation_id,
            )
            value = json.loads(raw) if isinstance(raw, str) else raw
            assert value["inventory_complete"] and value["may_mark_released"]
            assert value["release_permitted"] is False
            assert (
                await connection.fetchval(
                    "SELECT status FROM deployments WHERE id=$1", c.deployment_id
                )
                == "Deleted"
            )


@pytest.mark.parametrize("nebius_run", ["nebius", "aws", "aws-native"], indirect=True)
@pytest.mark.parametrize("missing_status", [False, True, "not-found"])
async def test_owner_resolves_interrupted_failed_prejoin_step(
    nebius_run, monkeypatch, missing_status
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.hybrid_status = "FAILED"
    c.down_status = "FAILED"
    monkeypatch.setattr(
        nebius_execution,
        "reconcile_failed_step",
        AsyncMock(return_value=(False, False)),
    )
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    await c.invoke("down")
    if missing_status == "not-found":
        original_status = nebius_execution.status_for

        async def disappeared(provider, row):
            if row["operation_kind"].startswith("wireguard-node-"):
                return "NOT_FOUND", None
            return await original_status(provider, row)

        monkeypatch.setattr(nebius_execution, "status_for", disappeared)
    elif missing_status:
        monkeypatch.setattr(
            nebius_execution,
            "status_for",
            AsyncMock(
                side_effect=RuntimeError(
                    "Original provider request identity unavailable"
                )
            ),
        )
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            await cleanup.observe_cancelled(
                c.api_request,
                c.composition,
                intent,
                deployment_operations.stored_preview(intent),
                c.operation_id,
            )
    assert not any(
        p
        in {
            "/launch",
            "/down",
            "/internal/nebius/hybrid-action",
            "/internal/aws-hybrid/hybrid-action",
        }
        for p in c.provider_calls[len(before) :]
    )
    async with c.connections.connect() as connection:
        if missing_status is True:
            claim_seconds = await connection.fetchval(
                "SELECT EXTRACT(EPOCH FROM runtime_deadline-acquired_at) "
                "FROM harness_operation_leases WHERE operation_id=$1",
                c.operation_id,
            )
            assert abs(float(claim_seconds) - 300) < 0.1
            assert (
                await connection.fetchval(
                    "SELECT state FROM harness_operations WHERE operation_id=$1",
                    c.operation_id,
                )
                == "running"
            )
            assert (
                await connection.fetchval(
                    "SELECT closed_at FROM harness_operation_leases WHERE operation_id=$1",
                    c.operation_id,
                )
                is None
            )
            assert (
                await connection.fetchval(
                    "SELECT count(*) FROM harness_recovery_settlements WHERE operation_id=$1",
                    c.operation_id,
                )
                == 0
            )
            return
        assert (
            await connection.fetchval(
                "SELECT state FROM harness_operations WHERE operation_id=$1",
                c.operation_id,
            )
            == "cancelled"
        )
        assert (
            await connection.fetchval(
                "SELECT status FROM deployments WHERE id=$1", c.deployment_id
            )
            == "Deleted"
        )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_allocation_resource WHERE operation_id=$1",
                c.operation_id,
            )
            > 0
        )


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
@pytest.mark.parametrize("receipt", [True, False, "earlier"])
@pytest.mark.parametrize(
    "cancelled_prefix", [False, True, "unfinished-finalize", "partial-teardown"]
)
async def test_joined_history_uses_real_operator_gateway_receipt(
    nebius_run, monkeypatch, receipt, cancelled_prefix
):
    from app.services.nebius_execution import gateway_command
    from types import SimpleNamespace

    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    await c.invoke("launch")
    for i in range(1 if cancelled_prefix == "partial-teardown" else 2):
        for action in (
            "wireguard-node",
            "wireguard-gateway",
            "join-node",
            "finalize-node",
        ):
            await c.invoke(f"{action}-{i}")
    c.down_status = "SUCCEEDED" if cancelled_prefix == "partial-teardown" else "FAILED"
    monkeypatch.setattr(
        nebius_execution,
        "reconcile_failed_step",
        AsyncMock(return_value=(False, False)),
    )
    if cancelled_prefix and cancelled_prefix != "partial-teardown":
        # The operator removed compute after setup stopped. No synthetic down
        # call may be inserted to turn the confirmed prefix into a complete plan.
        c.cloud.exists = False
    else:
        await c.invoke("down")
    if cancelled_prefix in {"unfinished-finalize", "partial-teardown"}:
        # Simulate interruption after provider completion, before outcome commit.
        async with c.connections.connect() as connection:
            await connection.execute(
                "UPDATE harness_provider_call_intent SET stage='intended',outcome=NULL "
                "WHERE operation_id=$1 AND operation_kind=$2",
                c.operation_id,
                "finalize-node-0"
                if cancelled_prefix == "partial-teardown"
                else "finalize-node-1",
            )
            if cancelled_prefix == "partial-teardown":
                await connection.execute(
                    "UPDATE harness_provider_call_intent SET stage='intended',outcome=NULL "
                    "WHERE operation_id=$1 AND operation_kind='delete_cluster'",
                    c.operation_id,
                )
    c.kube.nodes.clear()
    c.cloud.activations.clear()
    c.cloud.managed.clear()
    async with c.connections.connect() as connection:
        raw = await connection.fetchval(
            "SELECT observation FROM controller_execution_accounting WHERE operation_id=$1",
            c.operation_id,
        )
        data = json.loads(raw) if isinstance(raw, str) else raw
        meta = data["aws_hybrid_execution" if c.aws_hybrid else "nebius_execution"]
        payload = await connection.fetchval(
            "SELECT request_payload FROM harness_operations WHERE operation_id=$1",
            c.operation_id,
        )
        from harness_jobs.identity import decode_payload

        request = decode_payload(payload)
        plan = SimpleNamespace(
            hybrid=json.loads(request.parameters["registered_hybrid"])
        )
    commands = []
    for i in range(1 if cancelled_prefix == "partial-teardown" else 2):
        original_id = meta["steps"][f"wireguard-gateway-{i}"]["request_id"]
        c.cloud.commands[original_id]["ExecutionEndDateTime"] = "2026-01-02T12:00:00Z"
        command, _ = gateway_command(
            plan, {"operation_id": c.operation_id}, meta, i, remove=True
        )
        rid = f"cleanup-{i}"
        commands.append(
            dict(
                CommandId=rid,
                InstanceIds=[plan.hybrid["gateway"]["instance_id"]],
                DocumentName="AWS-RunShellScript",
                Status="Success",
                Parameters={"commands": [command], "executionTimeout": ["120"]},
            )
        )
        c.cloud.commands[rid] = dict(
            CommandId=rid,
            InstanceId=plan.hybrid["gateway"]["instance_id"],
            Status="Success",
            ResponseCode=0,
            ExecutionStartDateTime="2026-01-02T11:59:59Z"
            if receipt == "earlier"
            else "2026-01-02T12:00:01Z",
            StandardOutputContent='{"status":"gateway-peer-removed","shared_gateway_preserved":true}',
        )
    c.cloud.list_commands = lambda **kw: {"Commands": commands if receipt else []}
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    monkeypatch.setattr(owner_cleanup_aws, "session", AsyncMock(return_value=c.cloud))
    monkeypatch.setattr(owner_cleanup_aws, "metadata", AsyncMock())
    async with c.connections.connect() as connection:
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            await cleanup.observe_cancelled(
                c.api_request,
                c.composition,
                intent,
                deployment_operations.stored_preview(intent),
                c.operation_id,
                db=db,
            )
    assert not any(
        p in {"/launch", "/down", "/internal/aws-hybrid/hybrid-action"}
        for p in c.provider_calls[len(before) :]
    )
    async with c.connections.connect() as connection:
        assert await connection.fetchval(
            "SELECT state FROM harness_operations WHERE operation_id=$1", c.operation_id
        ) == ("cancelled" if receipt is True else "running")
        # Operator physical cleanup is evidence only, never a fabricated plan call.
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_id=$1 AND operation_kind LIKE 'cleanup-node-%'",
                c.operation_id,
            )
            == 0
        )


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
@pytest.mark.parametrize("retained", [False, True])
async def test_native_empty_without_recorded_placement_uses_current_aws_scan(
    nebius_run, monkeypatch, retained
):
    from app.adapters import owner_cleanup_aws_inventory
    from harness_jobs.identity import OperationRefused

    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    c.launch_status = c.down_status = "FAILED"
    c.empty_launch = True
    await c.invoke("launch")
    await c.invoke("down")
    # Simulate interrupted placement capture: the original calls remain intact,
    # and no synthetic region/VPC/AMI or resource membership may replace it.
    metadata = {"allocated_instance_ids": ["i-01234567890123456"]} if retained else {}
    async with c.connections.connect() as connection:
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM harness_allocation_resource WHERE operation_id=$1",
                c.operation_id,
            )
            == 0
        )
        await connection.execute(
            "UPDATE controller_execution_accounting SET observation=$2::json WHERE operation_id=$1",
            c.operation_id,
            json.dumps({"aws_hybrid_execution": metadata}),
        )
        await connection.execute(
            "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
            c.operation_id,
        )
        await connection.execute(
            "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second' WHERE operation_id=$1",
            c.operation_id,
        )
    scanner = AsyncMock(
        return_value={
            **{
                k: []
                for k in (
                    "instances",
                    "disks",
                    "network_interfaces",
                    "spot_requests",
                    "gpu_clusters",
                    "security_groups",
                )
            },
            "provider": "aws",
            "region": None,
            "complete": True,
        }
    )
    monkeypatch.setattr(owner_cleanup_aws_inventory, "absent_inventory", scanner)
    monkeypatch.setattr(owner_cleanup_aws, "session", AsyncMock(return_value=c.cloud))
    monkeypatch.setattr(owner_cleanup_aws, "metadata", AsyncMock())
    monkeypatch.setattr(cleanup, "async_session_factory", c.sessions)
    monkeypatch.setattr(cleanup, "SkyPilot", nebius_execution.SkyPilot)
    monkeypatch.setattr(cleanup.OwnerContext, "consent", AsyncMock())
    before = list(c.provider_calls)
    with c.actor(workspace_id=c.workload_id):
        async with c.sessions() as db:
            intent = await db.scalar(
                select(Deployment).where(Deployment.id == c.deployment_id)
            )
            try:
                await cleanup.observe_cancelled(
                    c.api_request,
                    c.composition,
                    intent,
                    deployment_operations.stored_preview(intent),
                    c.operation_id,
                )
            except OperationRefused:
                assert retained
    assert "/internal/aws-hybrid/placement" not in c.provider_calls[len(before) :]
    async with c.connections.connect() as connection:
        assert await connection.fetchval(
            "SELECT state FROM harness_operations WHERE operation_id=$1", c.operation_id
        ) == ("running" if retained else "cancelled")
    if retained:
        scanner.assert_not_called()
    else:
        assert scanner.await_count > 0
