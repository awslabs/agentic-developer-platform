"""A failed EC2 waiter can leave no compute but still owe gateway/SSM cleanup."""

# ruff: noqa: F811
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from harness_jobs.identity import OperationRefused
from harness_jobs.leases import LeaseRefused

from app.services import nebius_execution as hybrid
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)

pytest_plugins = ("tests.test_controller_deployment_postgres",)


async def failed_join_and_down(c, *, down_status="FAILED"):
    await c.invoke("launch")
    await c.invoke("wireguard-node-0")
    await c.invoke("wireguard-gateway-0")
    c.hybrid_status = "FAILED"
    await c.invoke("join-node-0")
    c.hybrid_status = "SUCCEEDED"
    c.down_status = down_status
    return await c.invoke("down")


@pytest.mark.parametrize("nebius_run", ["aws", "aws-native", "nebius"], indirect=True)
@pytest.mark.parametrize("registered_with_ssm", [False, True])
async def test_failed_join_and_down_only_settle_after_original_cleanup(
    nebius_run, registered_with_ssm
):
    c = nebius_run
    before = await failed_join_and_down(c)
    if not registered_with_ssm:
        c.cloud.managed.clear()  # The failed join stopped before nodeadm.
        for activation in c.cloud.activations.values():
            activation["RegistrationsCount"] = 0
    assert not c.cloud.exists and c.cloud.activations
    original_requests = [(r["action"], r["request_id"]) for r in before["requests"]]
    pending = await c.invoke()
    assert pending["operation_state"] == "running" and not pending["cleanup_confirmed"]
    async with c.connections.connect() as db:
        assert await db.fetchval("SELECT count(*) FROM harness_allocation_seal") == 0
        assert (
            await db.fetchval(
                "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='delete_cluster'"
            )
            is None
        )
    cleaned = await c.invoke("cleanup-node-0")
    assert cleaned["requests"][-1]["observed"]
    assert not c.cloud.activations and not c.cloud.managed
    # Idempotent repeated cleanup must neither launch nor repeat its SSM command.
    commands = len(c.cloud.commands)
    await c.invoke("cleanup-node-0")
    assert len(c.cloud.commands) == commands
    final = await c.invoke()
    assert final["operation_state"] == "failed" and final["cleanup_confirmed"]
    assert [
        (r["action"], r["request_id"]) for r in final["requests"][:-1]
    ] == original_requests
    failed = [r for r in final["requests"] if r["action"] in {"join-node-0", "down"}]
    assert len(failed) == 2 and all(
        r["status"] == "FAILED" and not r["observed"] for r in failed
    )
    assert c.cloud.launches == 1 and c.provider_calls.count("/down") == 1
    async with c.connections.connect() as db:
        outcomes = await db.fetch(
            "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind IN ('join-node-0','delete_cluster')"
        )
        assert len(outcomes) == 2 and all(
            row["outcome"].startswith("absent:") for row in outcomes
        )
        assert await db.fetchval("SELECT count(*) FROM harness_allocation_seal") > 0


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
@pytest.mark.parametrize(
    "barrier",
    [
        "instance",
        "eni",
        "spot",
        "inventory-error",
        "active-down",
        "missing-down",
        "expired-lease",
        "lost-registration",
        "missing-activation",
    ],
)
async def test_cleanup_refuses_remaining_or_unresolved_original_compute(
    nebius_run, monkeypatch, barrier
):
    c = nebius_run
    await failed_join_and_down(
        c, down_status="RUNNING" if barrier == "active-down" else "FAILED"
    )
    commands, calls = len(c.cloud.commands), list(c.cloud.actions)
    if barrier == "instance":
        c.cloud.exists = True
    elif barrier in {"eni", "spot"}:
        c.leaked_collection = (
            "network_interfaces" if barrier == "eni" else "spot_requests"
        )
    elif barrier == "inventory-error":
        from superplane_executor.aws_hybrid_backend import AWSHybridBackend

        monkeypatch.setattr(
            AWSHybridBackend,
            "inventory",
            AsyncMock(side_effect=OperationRefused("partial inventory")),
        )
    elif barrier == "missing-down":
        async with c.connections.connect() as db:
            await db.execute(
                "UPDATE controller_provider_requests SET request_id=NULL WHERE operation_kind='delete_cluster'"
            )
    elif barrier == "expired-lease":
        async with c.connections.connect() as db:
            await db.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 second'"
            )
    elif barrier in {"lost-registration", "missing-activation"}:
        c.cloud.managed.clear()
        for activation in c.cloud.activations.values():
            activation["RegistrationsCount"] = 1
        if barrier == "missing-activation":
            c.cloud.activations.clear()
    with pytest.raises((OperationRefused, HTTPException, LeaseRefused)):
        await c.invoke("cleanup-node-0")
    assert len(c.cloud.commands) == commands and c.cloud.actions == calls
    assert c.cloud.activations or barrier == "missing-activation"
    async with c.connections.connect() as db:
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_kind='cleanup-node-0'"
            )
            == 0
        )
        assert await db.fetchval("SELECT count(*) FROM harness_allocation_seal") == 0


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
async def test_successful_join_failed_down_requires_original_node_removal(nebius_run):
    c = nebius_run
    await c.invoke("launch")
    for action in (
        "wireguard-node-0",
        "wireguard-gateway-0",
        "join-node-0",
        "finalize-node-0",
    ):
        await c.invoke(action)
    c.down_status = "FAILED"
    await c.invoke("down")
    assert c.kube.nodes and not c.cloud.exists
    commands = len(c.cloud.commands)
    with pytest.raises(OperationRefused, match="Kubernetes node"):
        await c.invoke("cleanup-node-0")
    assert len(c.cloud.commands) == commands and c.cloud.activations
    c.kube.nodes.clear()  # The existing UID-bound workload cleanup owns this delete.
    await c.invoke("cleanup-node-0")
    final = await c.invoke()
    assert final["operation_state"] == "failed" and final["cleanup_confirmed"]
    assert (
        next(r for r in final["requests"] if r["action"] == "down")["status"]
        == "FAILED"
    )


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
async def test_failed_down_does_not_authorize_missing_creating_steps(nebius_run):
    c = nebius_run
    await failed_join_and_down(c)
    calls = list(c.provider_calls)
    with pytest.raises(OperationRefused, match="preceding original action"):
        await c.invoke("finalize-node-0")
    assert c.provider_calls == calls


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
async def test_full_finalizer_rechecks_compute_after_cleanup_before_settlement(
    nebius_run,
):
    c = nebius_run
    await failed_join_and_down(c)
    await c.invoke("cleanup-node-0")
    c.cloud.exists = True
    final = await c.invoke()
    assert final["operation_state"] == "running"
    assert not final["cleanup_confirmed"] and not final["budget_released"]


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
async def test_partial_finalizer_never_resolves_failed_calls_or_budget(
    nebius_run, monkeypatch
):
    c = nebius_run
    await failed_join_and_down(c)
    original = hybrid.NebiusFinalizer.observe_resources

    async def partial(self, *args):
        result = await original(self, *args)
        assert result
        return result[:-1]

    monkeypatch.setattr(hybrid.NebiusFinalizer, "observe_resources", partial)
    await c.invoke("cleanup-node-0")
    final = await c.invoke()
    assert final["operation_state"] == "running" and not final["cleanup_confirmed"]
    async with c.connections.connect() as db:
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_kind IN ('join-node-0','delete_cluster') AND outcome IS NOT NULL"
            )
            == 0
        )
        assert await db.fetchval("SELECT count(*) FROM harness_allocation_seal") == 0
