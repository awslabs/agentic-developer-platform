"""The paid task consumes canonical registration without acquiring its lease."""

# Imported pytest fixtures are intentionally named by test parameters.
# ruff: noqa: F811

import json
from dataclasses import replace

import pytest
from harness_jobs.identity import OperationRefused, encode_payload, payload_digest
from superplane_executor import deployment_registry
from superplane_executor.task_registry import TaskRegistry
from superplane_executor.task_worker import write_private
from test_lifecycle_postgres import system as system


@pytest.mark.parametrize("registered_spot", ["true", "false", None, "on-demand"])
@pytest.mark.parametrize("shared", [False, True])
async def test_task_target_status_guard_accepts_only_explicit_registered_spot(
    system, tmp_path, monkeypatch, registered_spot, shared
):
    pool, admit, _, cloud, _, registry, _ = system
    parameters = (
        {"registered_spot": registered_spot} if registered_spot is not None else {}
    )
    operation, _ = await admit("provision")
    request = operation.request
    request.parameters.update(parameters)
    if registered_spot == "on-demand":
        import json

        request.parameters.update(
            {
                "registered_spot": "false",
                "provider": "aws",
                "registered_execution_mode": "issue-agent",
                "registered_bootstrap": "skypilot-hybrid",
                "controller_plan": json.dumps(
                    {
                        "version": 4,
                        "aws_native_placement": {"version": 1, "spot": False},
                    }
                ),
            }
        )
    operation = replace(
        operation,
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
    )

    async def verified_registration(_connection, _operation, *, operation_connection):
        return None

    monkeypatch.setattr(
        deployment_registry,
        "require_deployment_registration",
        verified_registration,
    )
    from superplane_executor import registered_target

    async def current_binding(_connection, request, *, org_id, workspace_id):
        assert request == operation.request
        assert org_id == operation.grant.lease.org_id
        assert workspace_id == operation.grant.lease.workspace_id
        return {"namespace_uid": "original-namespace-uid"}

    monkeypatch.setattr(registered_target, "require_current", current_binding)
    task = TaskRegistry(
        original=operation,
        write_private=write_private,
        assignment_file=tmp_path / "assignment.json",
        domain_pool=pool,
        execution_pool=pool,
        authority=registry.authority,
        instance_file=tmp_path / "unused-instance",
        token_dir=tmp_path / "tokens",
        submitter_id="paid-task",
        validate_plan=registry.validate_plan,
        handoffs=registry.handoffs,
    )
    async with pool.acquire() as connection:
        await connection.execute("UPDATE workspaces SET status='registered'")
        await connection.execute("UPDATE clusters SET status='registered'")
        if shared:
            await connection.execute(
                "UPDATE workspaces SET shared_cluster_id=cluster_id"
            )
        assert (
            await connection.fetchval(
                "SELECT count(*) FROM workspaces w JOIN clusters c ON c.id=w.cluster_id "
                "AND c.org_id=w.org_id JOIN observation_leases l "
                "ON l.scope='controller_management/' || w.org_id::text "
                "WHERE w.id::text=$1 AND w.org_id::text=$2 AND l.expires_at>clock_timestamp() "
                "AND w.status='registered' AND c.status='registered'",
                operation.grant.lease.workspace_id,
                operation.grant.lease.org_id,
            )
            == 1
        )
    assert operation.request.parameters.get("registered_spot") == (
        "false" if registered_spot == "on-demand" else registered_spot
    )
    if registered_spot in {"true", "on-demand"}:
        if shared:
            with pytest.raises(OperationRefused, match="shared placement"):
                await task.target(operation, operation.grant.lease.holder)
        else:
            target = await task.target(operation, operation.grant.lease.holder)
            assert target["workspace_id"] == operation.grant.lease.workspace_id
            assert target["cluster_arn"]
            assert target["namespace_uid"] == "original-namespace-uid"
    else:
        with pytest.raises(
            OperationRefused, match="canonical workspace registration unavailable"
        ):
            await task.target(operation, operation.grant.lease.holder)
    assert not task.tokens
    assert not (tmp_path / "assignment.json").exists()
    assert cloud.launches == 0


@pytest.mark.parametrize("shared", [False, True])
async def test_task_assignment_preserves_actual_run_and_registration_owner(
    system,
    tmp_path,
    shared,
):
    pool, admit, server, cloud, _, registry, _ = system
    operation, _ = await admit("provision")
    async with pool.acquire() as c:
        original_owner = await c.fetchrow(
            "SELECT holder,expires_at FROM observation_leases"
        )
        original_assignments = await c.fetchval(
            "SELECT count(*) FROM controller_executions"
        )
    directory = tmp_path / "paid"
    directory.mkdir()
    task = TaskRegistry(
        original=operation,
        write_private=write_private,
        assignment_file=directory / "assignment.json",
        domain_pool=pool,
        execution_pool=pool,
        authority=registry.authority,
        instance_file=directory / "unused-instance",
        token_dir=directory / "tokens",
        submitter_id="paid-task",
        validate_plan=registry.validate_plan,
        handoffs=registry.handoffs,
    )
    if shared:
        # Change canonical placement after original admission: the paid task
        # override must read it itself instead of relying on manager projection.
        async with pool.acquire() as c:
            await c.execute("UPDATE workspaces SET shared_cluster_id=cluster_id")
        with pytest.raises(
            OperationRefused,
            match="^shared placement requires separate trusted Node observation authority$",
        ):
            await task.publish(operation.grant.lease.operation_id)
        assert not task.tokens
        assert not (directory / "assignment.json").exists()
        assert not (directory / "tokens").exists()
        assert cloud.launches == 0 and not cloud.exists
        async with pool.acquire() as c:
            assert (
                await c.fetchrow("SELECT holder,expires_at FROM observation_leases")
                == original_owner
            )
            assert (
                await c.fetchval("SELECT count(*) FROM controller_executions")
                == original_assignments
            )
        return
    name = await task.publish(operation.grant.lease.operation_id)
    data = json.loads((directory / "assignment.json").read_text())
    assert data["holder"] == operation.grant.lease.holder
    assert data["attempt_id"] == operation.grant.lease.attempt_id
    assert data["job_id"] == operation.job_id
    assert data["credential_name"] == name and data["step_ids"]
    token = (directory / "tokens" / name).read_text()
    grant = await task.authenticate(token)
    assert grant.lease.operation_id == operation.grant.lease.operation_id
    async with pool.acquire() as c:
        assert (
            await c.fetchrow("SELECT holder,expires_at FROM observation_leases")
            == original_owner
        )
        assert (
            await c.fetchval("SELECT count(*) FROM controller_executions")
            == original_assignments
        )
        await c.execute(
            "UPDATE observation_leases SET expires_at=clock_timestamp()-interval '1 second'"
        )
    with pytest.raises(OperationRefused, match="registration"):
        await task.authenticate(token)
    assert cloud.launches == 0
