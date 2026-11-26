"""Owner recovery proves missing join identities from complete target inventory."""

# ruff: noqa: F811
import copy
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import httpx
import pytest
from harness_jobs.identity import OperationRefused, decode_payload

from app.adapters import owner_cleanup_aws
from app.models.controller_workload_submission import ControllerWorkloadSubmission
from app.services import nebius_execution
from tests.test_nebius_execution_postgres import (
    nebius_run as nebius_run,
    registered as registered,
    lifecycle as lifecycle,
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
)
from tests.test_owner_historical_cleanup_postgres import recover

pytest_plugins = ("tests.test_controller_deployment_postgres",)


@pytest.mark.parametrize("nebius_run", ["aws-native"], indirect=True)
@pytest.mark.parametrize(
    "barrier",
    [
        None,
        "managed",
        "hybrid",
        "metadata",
        "duplicate",
        "partial",
        "forbidden",
        "active",
        "missing-handle",
        "foreign-handle",
        "compute",
        "activation",
        "ssm",
        "receipt",
        "reappeared",
    ],
)
async def test_owner_failed_join_requires_complete_fresh_absence(
    nebius_run, monkeypatch, barrier
):
    c = nebius_run
    async with c.sessions.kw["bind"].begin() as connection:
        await connection.run_sync(ControllerWorkloadSubmission.__table__.create)
    for action in ("launch", "wireguard-node-0", "wireguard-gateway-0"):
        await c.invoke(action)
    c.hybrid_status = c.down_status = "FAILED"
    joined = await c.invoke("join-node-0")
    await c.invoke("down")
    request_id = joined["requests"][-1]["request_id"]
    if barrier != "activation":
        c.cloud.activations.clear()
    if barrier != "ssm":
        c.cloud.managed.clear()
    c.kube.nodes.clear()
    c.cloud.exists = barrier == "compute"
    async with c.connections.connect() as db:
        raw = await db.fetchval(
            "SELECT observation FROM controller_execution_accounting"
        )
        meta = (json.loads(raw) if isinstance(raw, str) else raw)[
            "aws_hybrid_execution"
        ]
        original_meta = copy.deepcopy(meta)
        payload = await db.fetchval("SELECT request_payload FROM harness_operations")
        plan = SimpleNamespace(
            hybrid=json.loads(decode_payload(payload).parameters["registered_hybrid"])
        )
        if barrier == "missing-handle":
            await db.execute(
                "UPDATE controller_provider_requests SET request_id=NULL WHERE operation_kind='join-node-0'"
            )
    if barrier == "active":
        c.hybrid_requests[request_id]["status"] = "RUNNING"
    if barrier == "foreign-handle":
        c.hybrid_requests[request_id]["handle"]["operation_id"] = "foreign"
    original_id = meta["steps"]["wireguard-gateway-0"]["request_id"]
    c.cloud.commands[original_id]["ExecutionEndDateTime"] = "2026-01-02T12:00:00Z"
    command, _ = nebius_execution.gateway_command(
        plan, {"operation_id": c.operation_id}, meta, 0, remove=True
    )
    cleanup_id = "operator-cleanup"
    commands = [
        dict(
            CommandId=cleanup_id,
            InstanceIds=[plan.hybrid["gateway"]["instance_id"]],
            DocumentName="AWS-RunShellScript",
            Status="Success",
            Parameters={"commands": [command], "executionTimeout": ["120"]},
        )
    ]
    c.cloud.commands[cleanup_id] = dict(
        CommandId=cleanup_id,
        InstanceId=plan.hybrid["gateway"]["instance_id"],
        Status="Success",
        ResponseCode=0,
        ExecutionStartDateTime="2026-01-02T12:00:01Z",
        StandardOutputContent='{"status":"gateway-peer-removed","shared_gateway_preserved":true}',
    )
    c.cloud.list_commands = lambda **kw: {
        "Commands": [] if barrier == "receipt" else commands
    }
    monkeypatch.setattr(owner_cleanup_aws, "session", AsyncMock(return_value=c.cloud))
    monkeypatch.setattr(owner_cleanup_aws, "metadata", AsyncMock())
    original_request = c.kube.request
    lists = 0

    async def kube_request(operation, target, method, path, **kwargs):
        nonlocal lists
        if path != "/api/v1/nodes?limit=500":
            return await original_request(operation, target, method, path, **kwargs)
        assert method == "GET" and "labelSelector" not in path
        lists += 1
        node = {"metadata": {"name": "cpu-node", "uid": "cpu-uid"}}
        if barrier == "managed" or (barrier == "reappeared" and lists > 1):
            # Nodeadm names managed nodes mi-<SSM identity>. Reject the entire
            # prefix, including malformed names; no lost identity is guessed.
            node["metadata"]["name"] = "mi-ambiguous"
        if barrier == "hybrid":
            node["metadata"]["labels"] = {"eks.amazonaws.com/compute-type": "hybrid"}
        if barrier == "metadata":
            node["metadata"].pop("uid")
        body = {
            "kind": "NodeList",
            "apiVersion": "v1",
            "metadata": {"resourceVersion": str(lists)},
            "items": [node],
        }
        if barrier == "duplicate":
            body["items"].append(copy.deepcopy(node))
        if barrier == "partial":
            body["metadata"]["continue"] = "next-page"
        return httpx.Response(403 if barrier == "forbidden" else 200, json=body)

    monkeypatch.setattr(c.kube, "request", kube_request)
    actions, provider_calls = list(c.cloud.actions), list(c.provider_calls)
    try:
        await recover(c, monkeypatch, nebius_execution.SkyPilot)
    except OperationRefused:
        assert barrier is not None
    assert c.cloud.actions == actions
    assert not any(
        path in {"/launch", "/down", "/internal/aws-hybrid/hybrid-action"}
        for path in c.provider_calls[len(provider_calls) :]
    )
    async with c.connections.connect() as db:
        state = await db.fetchval("SELECT state FROM harness_operations")
        assert state == ("cancelled" if barrier is None else "running")
        assert (
            await db.fetchval(
                "SELECT count(*) FROM harness_provider_call_intent WHERE operation_kind LIKE 'cleanup-node-%'"
            )
            == 0
        )
        raw = await db.fetchval(
            "SELECT observation FROM controller_execution_accounting"
        )
        assert (json.loads(raw) if isinstance(raw, str) else raw)[
            "aws_hybrid_execution"
        ] == original_meta
        if barrier is None:
            assert lists >= 2  # Recheck full Node absence in the finalizer.
            assert (
                await db.fetchval(
                    "SELECT outcome FROM harness_provider_call_intent WHERE operation_kind='join-node-0'"
                )
            ).startswith("absent:")
            assert await db.fetchval("SELECT status FROM deployments") == "Deleted"
        else:
            assert (
                await db.fetchval("SELECT count(*) FROM harness_recovery_settlements")
                == 0
            )
            assert (
                await db.fetchval("SELECT state FROM operation_budget_reservations")
                == "confirmed"
            )
    assert c.hybrid_requests[request_id]["status"] == (
        "RUNNING" if barrier == "active" else "FAILED"
    )
