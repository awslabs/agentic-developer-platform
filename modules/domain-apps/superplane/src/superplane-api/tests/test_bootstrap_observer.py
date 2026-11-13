from contextlib import asynccontextmanager
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from harness_jobs.identity import OperationRequest, encode_payload, payload_digest

from app.adapters import bootstrap_observer as observer
from app.config import settings
from app.services.operation_approvals import ApprovalDenied


def setup(monkeypatch):
    monkeypatch.setattr(settings, "superplane_operation_dispatch_enabled", False)
    request = OperationRequest(
        action="provision",
        idempotency_key="original",
        parameters={"lifecycle_phase": "bootstrap-workspace"},
    )
    row = {k: k for k in observer.FIELDS}
    row.update(
        mode="recovery",
        state="running",
        version=6,
        cleanup_required=False,
        cancel_requested_at=None,
        request_payload=encode_payload(request),
        plan_digest=payload_digest(request),
    )
    lease = {
        "fence_token": 11,
        "closed_at": None,
        "holder": "original-holder",
        "expires_at": datetime.now(UTC) - timedelta(seconds=30),
        "runtime_deadline": datetime.now(UTC) - timedelta(seconds=1),
    }
    connection = SimpleNamespace(
        fetchrow=AsyncMock(
            side_effect=lambda query, *args: (
                lease
                if query.startswith("SELECT * FROM harness_operation_leases")
                else row
            )
        )
    )

    @asynccontextmanager
    async def connect():
        yield connection

    async def post(route, body):
        return {
            **body,
            "version": 1,
            "domain_org_id": row["org_id"],
            "adp_org_id": "adp",
            "status": "pending",
            "invocation_id": "native-run",
            "principal": "native-run#1",
            "not_after": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
        }

    dispatcher = SimpleNamespace(
        enabled=False,
        connect=connect,
        _domain_registration=AsyncMock(return_value={"adp_org_id": "adp"}),
        _policy=AsyncMock(return_value=SimpleNamespace(adp_org_id="adp")),
        _budget_current=AsyncMock(return_value=True),
        _registration=AsyncMock(return_value=True),
        transport=SimpleNamespace(post=AsyncMock(side_effect=post)),
    )
    return dispatcher, row, lease


async def test_paused_original_bootstrap_publishes_only_bounded_recovery(monkeypatch):
    dispatcher, row, _ = setup(monkeypatch)
    result = await observer.publish(
        dispatcher, row, expected_version=6, expected_fence=11
    )
    route, body = dispatcher.transport.post.await_args.args
    assert route == "/dispatch" and body["mode"] == "recovery"
    assert body["expected_version"] == 6 and body["expected_fence"] == 11
    assert result["observation_only"] is True and result["selector"] == {
        k: row[k] for k in observer.FIELDS
    }
    assert (
        dispatcher.enabled is False
        and settings.superplane_operation_dispatch_enabled is False
    )


@pytest.mark.parametrize(
    "change",
    [
        "live",
        "closed",
        "fence",
        "version",
        "foreign",
        "cancel",
        "execute",
        "enabled",
        "budget",
    ],
)
async def test_invalid_source_cannot_publish_or_change_budget(monkeypatch, change):
    dispatcher, row, lease = setup(monkeypatch)
    original = deepcopy(row)
    if change == "live":
        lease.update(
            expires_at=datetime.now(UTC) + timedelta(minutes=1),
            runtime_deadline=datetime.now(UTC) + timedelta(minutes=1),
        )
    if change == "closed":
        lease["closed_at"] = datetime.now(UTC)
    if change == "fence":
        lease["fence_token"] = 12
    if change == "version":
        row["version"] = 7
    if change == "foreign":
        row["workspace_id"] = "another-workspace"
    if change == "cancel":
        row["cancel_requested_at"] = datetime.now(UTC)
    if change == "execute":
        row["mode"] = "execution"
    if change == "enabled":
        dispatcher.enabled = True
    if change == "budget":
        dispatcher._budget_current.return_value = False
    with pytest.raises(ApprovalDenied):
        await observer.publish(
            dispatcher, original, expected_version=6, expected_fence=11
        )
    dispatcher.transport.post.assert_not_awaited()


async def test_management_http_observer_preserves_authorization_and_pause(
    client, monkeypatch
):
    import uuid

    from superplane_auth.policy import Permission

    from app.models.workspace import Workspace
    from app.models.workspace_grant import WorkspaceGrantRecord
    from app.routers import provider_recovery
    from tests.conftest import async_session_test
    from tests.test_organization_grants import seed

    org, _, headers = await seed(monkeypatch)
    workspace = uuid.uuid4()
    async with async_session_test() as db:
        db.add(
            Workspace(
                id=workspace,
                org_id=org,
                name="stopped-bootstrap",
                isolation_mode="dedicated",
                status="Provisioning",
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
    dispatcher, row, _ = setup(monkeypatch)
    row.update(org_id=str(org), workspace_id=str(workspace))
    original = AsyncMock(return_value=(None, row))
    monkeypatch.setattr(
        provider_recovery,
        "bootstrap_service",
        lambda request: SimpleNamespace(
            original=original, composition=SimpleNamespace(dispatcher=dispatcher)
        ),
    )
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    path = f"/workspaces/{workspace}/bootstrap-recovery/observe"
    body = {"expected_version": 6, "expected_fence": 11}
    assert (await client.post(path, json=body)).status_code == 401
    foreign = path.replace(str(workspace), str(uuid.uuid4()))
    assert (await client.post(foreign, headers=headers, json=body)).status_code == 403
    original.assert_not_awaited()
    response = await client.post(path, headers=headers, json=body)
    assert response.status_code == 200, response.text
    assert response.json()["observation_only"] is True
    assert dispatcher.transport.post.await_args.args[1]["mode"] == "recovery"
    assert dispatcher.enabled is False
    assert settings.superplane_operation_dispatch_enabled is False
    dispatcher.transport.post.reset_mock()
    stale = await client.post(
        path, headers=headers, json={**body, "expected_fence": 10}
    )
    assert stale.status_code == 403
    dispatcher.transport.post.assert_not_awaited()
    resume = path.removesuffix("observe") + "resume"
    assert (
        await client.post(
            resume, headers=headers, json={"reauthorization_id": str(uuid.uuid4())}
        )
    ).status_code == 503

    recovery = SimpleNamespace(
        request=AsyncMock(return_value={"review": "native-review"}),
        decide=AsyncMock(return_value={"decision": "native-decision"}),
        resume=AsyncMock(),
    )
    monkeypatch.setattr(
        provider_recovery, "settled_bootstrap_service", lambda _: recovery
    )
    base = f"/workspaces/{workspace}/settled-bootstrap-recovery/"
    for suffix, payload, method in [
        (
            "review",
            {
                "expected_version": 7,
                "idempotency_key": str(uuid.uuid4()),
                "max_runtime_seconds": 10800,
            },
            recovery.request,
        ),
        (
            "decision",
            {"reauthorization_id": str(uuid.uuid4()), "result": "allowed-once"},
            recovery.decide,
        ),
    ]:
        assert (await client.post(base + suffix, json=payload)).status_code == 401
        foreign = base.replace(str(workspace), str(uuid.uuid4())) + suffix
        assert (
            await client.post(foreign, headers=headers, json=payload)
        ).status_code == 403
        method.assert_not_awaited()
        accepted = await client.post(base + suffix, headers=headers, json=payload)
        assert accepted.status_code == 200, accepted.text
        assert method.await_count == 1
    blocked = await client.post(
        base + "resume",
        headers=headers,
        json={"reauthorization_id": str(uuid.uuid4())},
    )
    assert blocked.status_code == 503
    recovery.resume.assert_not_awaited()
    assert settings.superplane_operation_dispatch_enabled is False
