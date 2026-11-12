# ruff: noqa: F811 -- imported pytest fixtures are injected by name.
"""Real original authority and registrations select one stale paid admission.

Only Gateway publication is doubled. The normal API authority, admissions,
partial-preparation registry, version/fence reads and budget checks use isolated
PostgreSQL. No native recovery engine or provider operation runs in this suite.
"""

import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_jobs.leases import acquire
from workspace_provisioning.runtime_config import LifecycleRefused

from app.adapters.operation_dispatch import OperationDispatcher
from app.config import settings
from app.models.controller_deployment import ControllerDeploymentOperation
from app.models.deployment import Deployment
from app.services.lifecycle_observation import LifecycleObservationService
from app.services.operation_approvals import ApprovalDenied
from app.services.provider_recovery import UnstartedBootstrapRecoveryService
from tests.test_lifecycle_api_postgres import (
    installation_postgres_url as installation_postgres_url,
    ledger as ledger,
    lifecycle as lifecycle,
    pytestmark as pytestmark,
)
from tests.test_partial_apply_preparation_postgres import (
    partial as partial,
    admit,
    review_and_approve,
)
from tests.test_lifecycle_observer import CONTINUATION, continuation_receipt


async def snapshot(context):
    async with context.connections.connect() as db:
        return {
            table: [
                dict(row)
                for row in await db.fetch("SELECT * FROM " + table + " ORDER BY 1")
            ]
            for table in (
                "workspaces",
                "harness_operations",
                "harness_operation_leases",
                "harness_approval_consumption",
                "operation_approvals",
                "operation_budget_reservations",
                "workspace_partial_apply_preparations",
                "harness_dispatch_outbox",
            )
        }


@pytest.fixture
async def observation(partial, monkeypatch):
    context, workspace, source, *_ = partial
    review, approval = await review_and_approve(partial)
    admitted = await admit(partial, review, approval)
    preparation_id = admitted["preparation_operation_id"]
    async with context.sessions.kw["bind"].begin() as db:
        for table in (Deployment.__table__, ControllerDeploymentOperation.__table__):
            await db.run_sync(table.create)
    async with context.connections.connect() as db:
        for operation_id in (source.operation_id, preparation_id):
            await db.execute(
                "UPDATE harness_operations SET state='running' WHERE operation_id=$1",
                operation_id,
            )
            await acquire(
                db,
                operation_id=operation_id,
                holder="old-worker",
                attempt_id="old-attempt",
            )
            await db.execute(
                "UPDATE harness_operation_leases SET expires_at=clock_timestamp()-interval '1 hour', "
                "runtime_deadline=clock_timestamp()-interval '1 hour' WHERE operation_id=$1",
                operation_id,
            )

    async def post(route, body):
        assert route == "/dispatch"
        not_after = (datetime.now(UTC) + timedelta(minutes=5)).isoformat()
        return {
            **body,
            "version": 1,
            "domain_org_id": body["org_id"],
            "adp_org_id": "adp-test",
            "status": "pending",
            "invocation_id": "observer",
            "principal": "observer#1",
            "not_after": not_after,
            **(
                {"continuation": continuation_receipt(not_after)}
                if "observation_continuation" in body
                else {}
            ),
        }

    transport = SimpleNamespace(post=AsyncMock(side_effect=post))
    context.composition.dispatcher = OperationDispatcher(
        context.connections.connect,
        transport,
        domain_connect=context.connections.connect,
        enabled=False,
    )
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    service = LifecycleObservationService(context.sessions, context.composition)
    return (
        context,
        str(workspace.id),
        source.operation_id,
        preparation_id,
        service,
        transport,
    )


async def observe_current(
    observation,
    operation_id=None,
    *,
    actor="requester",
    workspace_id=None,
    version_offset=0,
    fence_offset=0,
    observation_continuation=None,
):
    context, workspace, _, preparation_id, service, _ = observation
    operation_id = operation_id or preparation_id
    async with context.connections.connect() as db:
        row = await db.fetchrow(
            "SELECT version,fence_token FROM harness_operations JOIN harness_operation_leases USING(operation_id) WHERE operation_id=$1",
            operation_id,
        )
    with context.actor(actor, workspace):
        return await service.observe(
            workspace_id or workspace,
            operation_id,
            expected_version=row["version"] + version_offset,
            expected_fence=row["fence_token"] + fence_offset,
            observation_continuation=observation_continuation,
        )


@pytest.mark.parametrize("actor", ["requester", "approver"])
async def test_continuation_preserves_original_requester_guard_and_sql(
    observation, actor
):
    *_, transport = observation
    before = await snapshot(observation[0])
    if actor == "approver":
        with pytest.raises(ApprovalDenied, match="original requester"):
            await observe_current(
                observation, actor=actor, observation_continuation=CONTINUATION
            )
        transport.post.assert_not_awaited()
    else:
        result = await observe_current(
            observation, observation_continuation=CONTINUATION
        )
        assert (
            result["continuation"]["predecessor_invocation_id"]
            == CONTINUATION["predecessor_invocation_id"]
        )
        assert (
            transport.post.await_args.args[1]["observation_continuation"]
            == CONTINUATION
        )
    assert await snapshot(observation[0]) == before


@pytest.mark.parametrize("phase", ["prepare-partial-apply", "apply-infrastructure"])
async def test_registered_original_observation_changes_no_native_projection(
    observation, phase
):
    context, workspace, source_id, preparation_id, _, transport = observation
    operation_id = preparation_id if phase == "prepare-partial-apply" else source_id
    before = await snapshot(context)
    result = await observe_current(observation, operation_id)
    assert result["selector"]["operation_id"] == operation_id
    assert result["selector"]["workspace_id"] == workspace
    assert result["observation_only"] is True
    transport.post.assert_awaited_once()
    assert await snapshot(context) == before
    assert (
        before["workspaces"][0]["provisioning_operation_id"]
        == source_id
        != preparation_id
    )


async def test_bootstrap_endpoint_still_selects_current_bootstrap_only(observation):
    context, workspace, *_ = observation
    old = UnstartedBootstrapRecoveryService(context.sessions, context.composition)
    with (
        context.actor(workspace_id=workspace),
        pytest.raises(ApprovalDenied, match="initial phase"),
    ):
        await old.original(workspace)


@pytest.mark.parametrize(
    "change",
    [
        "requester",
        "workspace",
        "version",
        "fence",
        "enabled",
        "registration",
        "source",
        "budget",
        "live",
        "cancel",
        "cleanup",
    ],
)
async def test_stale_or_foreign_selection_never_reaches_gateway(
    observation, change, monkeypatch
):
    context, _, _, preparation_id, _, transport = observation
    kwargs = {}
    if change == "requester":
        kwargs["actor"] = "approver"
    elif change == "workspace":
        kwargs["workspace_id"] = str(uuid.uuid4())
    elif change == "version":
        kwargs["version_offset"] = 1
    elif change == "fence":
        kwargs["fence_offset"] = 1
    elif change == "enabled":
        monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", True)
    else:
        async with context.connections.connect() as db:
            if change == "registration":
                await db.execute(
                    "DELETE FROM workspace_partial_apply_preparations WHERE operation_id=$1",
                    preparation_id,
                )
            elif change == "source":
                await db.execute(
                    "UPDATE workspace_partial_apply_preparations SET source_operation_id=$1",
                    str(uuid.uuid4()),
                )
            elif change == "budget":
                await db.execute(
                    "UPDATE operation_budget_reservations SET max_cost_micros=max_cost_micros+1"
                )
            elif change == "live":
                await db.execute(
                    "UPDATE harness_operation_leases SET expires_at=clock_timestamp()+interval '1 hour', runtime_deadline=clock_timestamp()+interval '1 hour'"
                )
            elif change == "cancel":
                await db.execute(
                    "UPDATE harness_operations SET cancel_requested_at=clock_timestamp() WHERE operation_id=$1",
                    preparation_id,
                )
            elif change == "cleanup":
                await db.execute(
                    "UPDATE harness_operations SET cleanup_required=true WHERE operation_id=$1",
                    preparation_id,
                )
    before = await snapshot(context)
    with pytest.raises((ApprovalDenied, LifecycleRefused)):
        await observe_current(observation, **kwargs)
    transport.post.assert_not_awaited()
    assert await snapshot(context) == before


async def test_noncurrent_full_apply_cannot_use_partial_preparation_exception(
    observation,
):
    context, _, source_id, preparation_id, _, transport = observation
    # Only the isolated fixture is changed; production observation has no setter.
    async with context.connections.connect() as db:
        await db.execute(
            "UPDATE workspaces SET provisioning_operation_id=$1", preparation_id
        )
    before = await snapshot(context)
    with pytest.raises(ApprovalDenied, match="registration"):
        await observe_current(observation, source_id)
    transport.post.assert_not_awaited()
    assert await snapshot(context) == before
