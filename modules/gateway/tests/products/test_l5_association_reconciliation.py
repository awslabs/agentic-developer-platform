"""Real owner API preserves closed consent and the original failed operation."""

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from sqlalchemy import select

from src.shared.models.vault import CredentialServiceDelegation


async def assert_reconciliation(client, db, setup, journal, selection, clients, monkeypatch):
    from src import l5_devops_association_recovery as recovery
    from src.l5_backend_devops import DevopsService

    operation_id = journal["effects"]["resource_verification"]["operation_id"]
    operation = await db.get(BindingOperation, (setup.tenant, operation_id), populate_existing=True)
    intent = await db.get(SetupIntent, (setup.tenant, operation_id))
    consent = await db.get(CredentialServiceDelegation, intent.authorization["delegation_id"], populate_existing=True)
    original = deepcopy(operation.readback_ref)
    work = await db.scalar(select(SetupWork).where(SetupWork.operation_id == operation_id))
    start = work.due_at.replace(tzinfo=UTC)
    event = {
        "eventID": "event-one",
        "requestID": "request-one",
        "eventTime": start.isoformat(),
        "eventName": "UpdateAssociation",
        "eventSource": "aidevops.amazonaws.com",
        "awsRegion": selection.region,
        "recipientAccountId": selection.account_id,
        "errorCode": "AccessDenied",
        "responseElements": {"message": "Denied", "Access-Control-Expose-Headers": "*"},
        "userIdentity": {
            "arn": (
                f"arn:aws:sts::{selection.account_id}:assumed-role/{selection.setup_role_arn.rsplit('/', 1)[1]}/"
                f"adp-l5-devops-worker-{operation_id[:8]}"
            ),
            "sessionContext": {"sessionIssuer": {"arn": selection.setup_role_arn}},
        },
        "requestParameters": {
            "agentSpaceId": "new-space",
            "associationId": "association-one",
            "configuration": {"aws": {"accountId": selection.account_id, "accountType": "monitor", "assumableRoleArn": selection.role_arn}},
        },
    }
    trail = clients["cloudtrail"]
    trail.lookup_events.return_value = {"Events": [{"CloudTrailEvent": json.dumps(event)}]}
    provider = AsyncMock(return_value=SimpleNamespace(client=lambda name, **_: clients[name]))
    monkeypatch.setattr(DevopsService, "selected_provider", provider)
    path = setup.path + f"/binding-operations/{operation_id}/reconcile"
    headers, body = {"Idempotency-Key": "association_reconcile_read_only"}, {"reason": "Prove original update was rejected"}
    # Actual unfinished lease and fresh audit window must not contact AWS.
    blocked = await client.post(path, headers=headers, json=body)
    assert blocked.status_code == 409, blocked.text
    provider.assert_not_awaited()
    future = datetime.now(UTC) + timedelta(minutes=10)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr(recovery, "datetime", Clock)
    from l5_services.models.binding import Binding

    binding = await db.get(Binding, (setup.tenant, operation.binding_id), populate_existing=True)
    for row, field, changed in [
        (consent, "revoked_at", None),
        (work, "completed_at", None),
        (operation, "attempts", 2),
        (binding, "generation", binding.generation + 1),
    ]:
        before = getattr(row, field)
        setattr(row, field, changed)
        await db.commit()
        denied = await client.post(path, headers=headers, json=body)
        assert denied.status_code == 409, denied.text
        provider.assert_not_awaited()
        setattr(row, field, before)
        await db.commit()
    # Missing audit is not permission to retry or clear the journal.
    trail.lookup_events.return_value = {"Events": []}
    rejected = await client.post(path, headers=headers, json=body)
    assert rejected.status_code == 409, rejected.text
    await db.refresh(operation)
    assert operation.readback_ref == original
    trail.lookup_events.return_value = {"Events": [{"CloudTrailEvent": json.dumps(event)}]}
    result = await client.post(path, headers=headers, json=body)
    assert result.status_code == 202, result.text
    replay = await client.post(path, headers=headers, json=body)
    assert replay.status_code == 202 and replay.json() == result.json()
    conflict = await client.post(path, headers=headers, json={"reason": "Changed reason"})
    assert conflict.status_code == 409, conflict.text
    await db.refresh(operation)
    await db.refresh(consent)
    assert operation.readback_ref["association_journal"] == original["association_journal"]
    proof = operation.readback_ref["association_rejection"]
    assert proof["audit"]["request_id"] == "request-one" and proof["retry_authorized"] is False
    assert operation.state == "blocked" and operation.gaps == ["association_outcome_unknown"]
    assert consent.revoked_at is not None and consent.revision == intent.authorization["delegation_revision"] + 1
    assert setup.messages == []
    setup.native.update_association.assert_called_once()  # Only the original denial.
    setup.native.create_backlog_task.assert_not_called()
    for call in provider.call_args_list:
        policy = json.loads(call.kwargs["session_policy"])
        assert {s["Action"] for s in policy["Statement"]} == {"cloudtrail:LookupEvents", "aidevops:GetAssociation"}
