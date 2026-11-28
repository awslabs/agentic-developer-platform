"""Legacy recovery needs committed broker evidence, never just an absent AWS result."""

import asyncio
from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from l5_services import runtime_support
from l5_services.models.binding import Binding
from l5_services.models.devops_space import DevopsSpaceIntent
from l5_services.models.setup import BindingOperation, SetupIntent, SetupWork
from l5_services.workers.execution import AuthorityRevoked
from sqlalchemy import select

from src.l5_devops_preflight_recovery import legacy_preflight_recovery
from src.shared.models.audit import AuditLog
from src.shared.models.vault import CredentialServiceDelegation
from tests.products.test_l5_devops_resource_verification import (
    begin_verification,
    resource_consent,
)
from tests.products.test_l5_devops_resource_verification import (
    resource_setup as resource_setup,
)
from tests.products.test_l5_devops_setup_activation import api_setup as api_setup
from tests.products.test_l5_devops_setup_activation import l5_owner as l5_owner

__all__ = ["resource_setup", "api_setup", "l5_owner"]


async def test_denied_last_broker_refresh_does_not_record_submission(test_client, db_session, resource_setup):
    item = resource_setup
    grant, accepted = await begin_verification(test_client, db_session, item)
    loop = asyncio.get_running_loop()

    async def revoke():
        async with item.setup.sessions() as db:
            current = await db.get(CredentialServiceDelegation, grant["delegation_id"])
            current.revoked_at = datetime.now(UTC)
            await db.commit()

    def list_then_revoke(**kwargs):
        asyncio.run_coroutine_threadsafe(revoke(), loop).result(timeout=5)
        return {"associations": []}

    item.setup.native.list_associations.side_effect = list_then_revoke
    assert await item.setup.worker.execute(item.setup.messages.pop())
    item.setup.native.associate_service.assert_not_called()
    receipt = await db_session.get(DevopsSpaceIntent, (item.setup.tenant, item.operation["operation_id"]), populate_existing=True)
    assert receipt.resource_observation["association_journal"]["state"] == "not_submitted"


async def managed_selection(client, item):
    current = await client.get(item.setup.path + "/configuration")
    response = await client.post(
        item.setup.path + "/bindings/" + item.operation["binding_id"] + "/resource-selection",
        json={
            "workload_kind": "lambda",
            "resource_arn": item.selection["resource_arn"],
            "telemetry_arn": item.selection["telemetry_arn"],
            "manage_role": True,
        },
        headers={"If-Match": current.headers["etag"]},
    )
    assert response.status_code == 200, response.text
    item.selection = response.json()["resource_selection"]
    spec = response.json()["managed_role"]
    item.iam.get_role.return_value = {
        "Role": {
            "Arn": spec["role_arn"],
            "AssumeRolePolicyDocument": spec["trust"],
            "Tags": spec["tags"],
            "PermissionsBoundary": {"PermissionsBoundaryType": "Policy", "PermissionsBoundaryArn": spec["permissions_boundary_arn"]},
        }
    }
    item.iam.list_role_policies.return_value = {"PolicyNames": []}
    item.iam.list_attached_role_policies.return_value = {"AttachedPolicies": [{"PolicyName": spec["policy_name"], "PolicyArn": spec["policy_arn"]}]}
    item.iam.get_policy.return_value = {"Policy": {"Arn": spec["policy_arn"], "DefaultVersionId": "v1"}}
    item.iam.get_policy_version.return_value = {"PolicyVersion": {"Document": spec["policy"]}}
    item.association["configuration"]["aws"]["assumableRoleArn"] = spec["role_arn"]


async def failed_legacy_check(client, db, item, monkeypatch):
    await managed_selection(client, item)
    original = runtime_support.setup_provider_session

    async def interrupted(*args, **kwargs):
        result = await original(*args, **kwargs)
        if kwargs.get("devops_resource_role_setup"):
            raise AuthorityRevoked("resource role setup selection changed")
        return result

    monkeypatch.setattr(runtime_support, "setup_provider_session", interrupted)
    grant, accepted = await begin_verification(client, db, item)
    assert await item.setup.worker.execute(item.setup.messages.pop())
    monkeypatch.setattr(runtime_support, "setup_provider_session", original)
    failed = await db.get(BindingOperation, (item.setup.tenant, accepted["operation_id"]), populate_existing=True)
    assert failed.state == "failed" and failed.gaps == ["native_scope_mismatch"]
    item.setup.native.associate_service.assert_not_called()
    item.iam.get_role.assert_not_called()
    item.iam.get_policy.assert_not_called()
    receipt = await db.get(DevopsSpaceIntent, (item.setup.tenant, item.operation["operation_id"]), populate_existing=True)
    assert receipt.resource_observation["association_journal"]["state"] == "not_submitted"
    # Reproduce the exact old persisted record; no production reset path exists.
    receipt.resource_observation = {
        "status": "verifying",
        "reason": "rechecking_current_access",
        "scope_fingerprint": receipt.resource_observation["scope_fingerprint"],
    }
    work = await db.scalar(select(SetupWork).where(SetupWork.operation_id == failed.operation_id))
    work.lease_until = datetime.now(UTC) - timedelta(seconds=1)
    await db.commit()
    revoked = await client.delete(item.setup.path + "/delegations/" + grant["delegation_id"], headers={"If-Match": '"1"'})
    assert revoked.status_code == 200
    await resource_consent(client, item.setup, item.operation, item.selection, key="resource_preflight_recovery_grant")
    binding = await db.get(Binding, (item.setup.tenant, item.operation["binding_id"]), populate_existing=True)
    retry = await client.post(
        item.setup.path + "/binding-operations",
        json={"action": "check", "configuration_revision": 1, "binding_id": binding.binding_id, "resource_selection": item.selection},
        headers={"If-Match": f'"{binding.revision}"', "Idempotency-Key": "resource_preflight_recovery_check"},
    )
    assert retry.status_code == 202, retry.text
    intent = await db.get(SetupIntent, (item.setup.tenant, retry.json()["operation_id"]), populate_existing=True)
    await db.refresh(binding)
    audits = (
        await db.scalars(
            select(AuditLog).where(
                AuditLog.details["l5_operation_id"].as_string() == failed.operation_id,
            )
        )
    ).all()
    assert len(audits) == 6
    return intent, binding, failed, work, audits


async def test_real_broker_preflight_evidence_recovers_same_workspace(test_client, db_session, resource_setup, monkeypatch):
    item = resource_setup
    intent, binding, failed, work, audits = await failed_legacy_check(test_client, db_session, item, monkeypatch)
    proof = await legacy_preflight_recovery(db_session, intent, binding)
    assert proof is not None and set(proof["audit_ids"]) == {audit.id for audit in audits}
    assert proof["history"][0]["operation_id"] == failed.operation_id
    loop = asyncio.get_running_loop()
    associate = item.setup.native.associate_service.side_effect

    async def issued_sessions():
        async with item.setup.sessions() as db:
            return (
                await db.scalars(
                    select(AuditLog).where(
                        AuditLog.details["l5_operation_id"].as_string() == intent.operation_id,
                    )
                )
            ).all()

    def submit(**kwargs):
        # Assert the recovery cutoff against the real broker BEFORE the write.
        issued = asyncio.run_coroutine_threadsafe(issued_sessions(), loop).result(timeout=5)
        assert len(issued) > 6
        return associate(**kwargs)

    item.setup.native.associate_service.side_effect = submit
    assert await item.setup.worker.execute(item.setup.messages.pop())
    response = await test_client.get(item.setup.path + "/binding-operations/" + intent.operation_id)
    assert response.json()["state"] == "succeeded", response.text
    item.setup.native.associate_service.assert_called_once()
    item.iam.create_role.assert_not_called()
    item.iam.attach_role_policy.assert_not_called()
    item.iam.put_role_policy.assert_not_called()
    item.setup.native.create_agent_space.assert_called_once()
    item.setup.native.create_backlog_task.assert_not_called()
    operation = await db_session.get(BindingOperation, (item.setup.tenant, intent.operation_id), populate_existing=True)
    journal = operation.readback_ref["association_journal"]
    assert journal["state"] == "observed" and journal["recovery"] == proof
    assert journal["previous"]["state"] == "legacy_unknown"
    # The lower bound used by legacy recovery stays below the real submitted path.
    actual = (
        await db_session.scalars(
            select(AuditLog).where(
                AuditLog.details["l5_operation_id"].as_string() == intent.operation_id,
            )
        )
    ).all()
    assert len(actual) > 6


@pytest.mark.parametrize(
    "fault",
    [
        "missing_audit",
        "extra_audit",
        "foreign_audit",
        "unsuccessful_audit",
        "changed_scope",
        "active_lease",
        "repeated_attempt",
        "write_journal",
        "different_failure",
    ],
)
async def test_incomplete_or_ambiguous_history_cannot_authorize_legacy_replay(
    test_client,
    db_session,
    resource_setup,
    monkeypatch,
    fault,
):
    item = resource_setup
    intent, binding, failed, work, audits = await failed_legacy_check(test_client, db_session, item, monkeypatch)
    if fault == "missing_audit":
        await db_session.delete(audits[0])
    elif fault == "extra_audit":
        db_session.add(
            AuditLog(
                org_id=audits[0].org_id,
                event_type=audits[0].event_type,
                actor_id=audits[0].actor_id,
                created_at=audits[0].created_at,
                details=deepcopy(audits[0].details),
            )
        )
    elif fault in {"foreign_audit", "unsuccessful_audit"}:
        audits[0].details = {**audits[0].details, **({"l5_attempt_id": "foreign"} if fault == "foreign_audit" else {"success": False})}
    elif fault == "changed_scope":
        intent.request = {**intent.request, "resource_selection": {**item.selection, "telemetry_arn": "other"}}
    elif fault == "active_lease":
        work.lease_until = datetime.now(UTC) + timedelta(minutes=1)
    elif fault == "repeated_attempt":
        work.fence = 2
    elif fault == "write_journal":
        failed.readback_ref = {"kind": "devops_resource_verification", "association_journal": {"state": "submission_started"}}
    else:
        failed.gaps = ["association_outcome_unknown"]
    await db_session.commit()
    assert await legacy_preflight_recovery(db_session, intent, binding) is None
    item.setup.native.associate_service.assert_not_called()
