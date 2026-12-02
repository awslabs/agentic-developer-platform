"""Only an original cancelled registered operation can publish bounded recovery."""

from copy import deepcopy
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock
import uuid

import pytest
from harness_jobs.identity import decode_payload, encode_payload, payload_digest
from app.adapters import bootstrap_observer as observer
from app.services.operation_approvals import ApprovalDenied
from tests.test_bootstrap_observer import setup


async def cancelled_source(monkeypatch):
    dispatcher, row, lease = setup(monkeypatch)
    request = replace(
        decode_payload(row["request_payload"]),
        parameters={
            "controller_deployment_id": str(uuid.uuid4()),
            "registered_profile_id": "approved-model",
            "product_run_id": str(uuid.uuid4()),
            "registered_binding_sha256": "a" * 64,
            "allocation_id": str(uuid.uuid4()),
        },
    )
    row.update(
        action="provision",
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
        cancel_requested_at=datetime.now(UTC),
    )
    async with dispatcher.connect() as connection:
        connection.fetchval = AsyncMock(return_value=False)
    return dispatcher, row, lease


async def test_cancelled_controller_publishes_recovery_without_changing_source(
    monkeypatch,
):
    dispatcher, row, lease = await cancelled_source(monkeypatch)
    original = deepcopy((row, lease))
    result = await observer.publish_cancelled_controller(
        dispatcher, row, expected_version=6, expected_fence=11
    )
    route, body = dispatcher.transport.post.await_args.args
    assert route == "/dispatch" and body["mode"] == "recovery"
    assert body["expected_version"] == 6 and body["expected_fence"] == 11
    assert result["observation_only"] is True
    assert result["observer_kind"] == "cancelled-registered-controller"
    assert (row, lease) == original and dispatcher.enabled is False
    with pytest.raises(ApprovalDenied):
        await observer.publish_lifecycle(
            dispatcher, row, expected_version=6, expected_fence=11
        )


@pytest.mark.parametrize(
    "change",
    [
        "not-cancelled",
        "live",
        "fence",
        "version",
        "binding",
        "registration",
        "effects",
        "budget",
        "enabled",
        "execution",
        "unregistered",
    ],
)
async def test_controller_observer_refuses_ineligible_sources(monkeypatch, change):
    dispatcher, row, lease = await cancelled_source(monkeypatch)
    original = deepcopy(row)
    if change == "not-cancelled":
        row["cancel_requested_at"] = None
    elif change == "live":
        lease.update(
            expires_at=datetime.now(UTC) + timedelta(minutes=10),
            runtime_deadline=datetime.now(UTC) + timedelta(minutes=10),
        )
    elif change == "fence":
        lease["fence_token"] += 1
    elif change == "version":
        row["version"] += 1
    elif change == "binding":
        dispatcher._domain_registration.return_value = None
    elif change == "registration":
        dispatcher._registration.return_value = False
    elif change == "effects":
        async with dispatcher.connect() as connection:
            connection.fetchval.return_value = True
    elif change == "budget":
        dispatcher._budget_current.return_value = False
    elif change == "enabled":
        dispatcher.enabled = True
    elif change == "execution":
        row["mode"] = "execution"
    elif change == "unregistered":
        request = replace(decode_payload(row["request_payload"]), parameters={})
        row.update(
            request_payload=encode_payload(request), plan_digest=payload_digest(request)
        )
    with pytest.raises(ApprovalDenied):
        await observer.publish_cancelled_controller(
            dispatcher, original, expected_version=6, expected_fence=11
        )
    dispatcher.transport.post.assert_not_awaited()


async def test_management_http_controller_observer_keeps_human_authority(
    client, monkeypatch
):
    from superplane_auth.policy import Permission
    from app.models.workspace import Workspace
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.routers import lifecycle_observation as controller_observation
    from tests.conftest import async_session_test
    from tests.test_organization_grants import seed

    org, _, headers = await seed(monkeypatch)
    workspace, operation = uuid.uuid4(), uuid.uuid4()
    async with async_session_test() as db:
        db.add(
            Workspace(
                id=workspace,
                org_id=org,
                name="cancelled-gpu",
                isolation_mode="dedicated",
                status="registered",
            )
        )
        await db.flush()
        db.add(
            WorkspaceGrantRecord(
                workspace_id=workspace,
                org_id=org,
                principal="verified-human",
                principal_type="human",
                permissions=Permission.PROVISION.value,
            )
        )
        await db.commit()
    dispatcher, row, _ = await cancelled_source(monkeypatch)
    row.update(
        org_id=str(org),
        workspace_id=str(workspace),
        operation_id=str(operation),
        requester="verified-human",
    )
    composition = SimpleNamespace(
        operation_connect=dispatcher.connect, dispatcher=dispatcher
    )
    monkeypatch.setattr(controller_observation, "_composition", lambda _: composition)
    monkeypatch.setattr(
        controller_observation, "async_session_factory", async_session_test
    )
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    path = f"/workspaces/{workspace}/lifecycle-recovery/{operation}/observe"
    body = {"expected_version": 6, "expected_fence": 11}
    assert (await client.post(path, json=body)).status_code == 401
    assert (
        await client.post(
            path.replace(str(workspace), str(uuid.uuid4())), headers=headers, json=body
        )
    ).status_code == 403
    dispatcher.transport.post.assert_not_awaited()
    response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["observer_kind"] == "cancelled-registered-controller"
    assert dispatcher.transport.post.await_args.args[1]["mode"] == "recovery"
    dispatcher.transport.post.reset_mock()
    row["requester"] = "another-human"
    assert (await client.post(path, headers=headers, json=body)).status_code == 403
    dispatcher.transport.post.assert_not_awaited()
