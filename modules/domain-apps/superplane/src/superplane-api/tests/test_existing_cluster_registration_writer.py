"""Offline SQL assertions for atomic external-target publication."""

import uuid
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from app.models.cloud_account import CloudAccount
from app.models.cluster import Cluster
from app.models.cluster_registration_request import ClusterRegistrationRequest
from app.models.event import Event
from app.models.organization import Organization
from app.models.organization_grant import OrganizationGrantRecord
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from app.models.workspace_grant_change import WorkspaceGrantChange
from app.config import settings
from app.main import app
from app.schemas.existing_cluster_registration import ExistingClusterRegistrationRequest
from app.services import controller_deployments
from app.services.existing_cluster_registration import (
    commit_existing_cluster,
    pinned_registration_request,
)
from app.services.provisioning import ProvisioningRefused, ProvisioningUnavailable
from app.services.proxy import ProxyError, get_workspace_cluster
from fastapi import HTTPException
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError, SQLAlchemyError

from tests.conftest import async_session_test
from tests.test_auth import _mint
from tests.test_workspace_access import Memberships

from tests.test_auth import enforcing as enforcing, rsa_keys as rsa_keys


def request(**changes):
    values = {
        "operation_id": uuid.uuid4(),
        "name": "fictional-inference",
        "product_id": "fictional-product",
        "credential_reference_id": uuid.uuid4(),
        "aws_account_id": "123456789012",
        "region": "us-east-1",
        "cluster_name": "fictional-cluster",
        "namespace": "inference",
    }
    values.update(changes)
    return ExistingClusterRegistrationRequest.model_validate(values)


TARGET = {
    "cluster_arn": "arn:aws:eks:us-east-1:123456789012:cluster/fictional-cluster",
    "endpoint": "https://fictional.example.invalid",
    "namespace_uid": "fictional-namespace-uid",
    "cluster_created_at": "2026-01-01T00:00:00+00:00",
}
CONNECTION = {"scopes": {"role_arn": "arn:aws:iam::123456789012:role/fictional"}}


async def authority(name="fictional-org", principal="fictional-admin"):
    org_id = uuid.uuid4()
    caller = SimpleNamespace(
        source_org_id=name,
        principal=SimpleNamespace(subject=principal, account_type="human"),
    )
    async with async_session_test() as db:
        db.add(Organization(id=org_id, name=name, adp_org_id=name))
        db.add(
            OrganizationGrantRecord(
                org_id=org_id,
                principal=principal,
                principal_type="human",
                permissions="organization:administer",
                granted_by=principal,
            )
        )
        await db.commit()
    return org_id, caller


@pytest.mark.asyncio
async def test_writer_publishes_account_uuid_and_creator_grant_with_audit_and_receipt():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        result = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        assert result["created"] is True
        account = await db.get(CloudAccount, result["aws_account_id"])
        cluster = await db.get(Cluster, result["cluster_id"])
        workspace = await db.get(Workspace, result["workspace_id"])
        grant = (await db.scalars(select(WorkspaceGrantRecord))).one()
        change = (await db.scalars(select(WorkspaceGrantChange))).one()
        receipt = (await db.scalars(select(ClusterRegistrationRequest))).one()
        event = await db.get(Event, change.event_id)
        registration_event = (
            await db.scalars(
                select(Event).where(Event.event_type == "existing_cluster_registration")
            )
        ).one()
        assert account.account_identifier == body.aws_account_id
        assert workspace.aws_account_id == account.id
        assert workspace.cluster_id == cluster.id
        assert cluster.workspace_id == workspace.id
        assert cluster.status == workspace.status == "registered"
        assert cluster.last_heartbeat is None
        assert (
            cluster.actual_state_json["external_registration"]["namespace_uid"]
            == TARGET["namespace_uid"]
        )
        assert (
            grant.principal
            == receipt.actor
            == event.principal
            == caller.principal.subject
        )
        assert grant.permissions == "workspace:administer"
        assert receipt.workspace_id == workspace.id
        assert change.grant_id == grant.id
        assert event.event_type == "workspace_access"
        assert event.resource_type == "workspace_grant"
        assert event.resource_id == grant.id
        assert registration_event.resource_id == workspace.id
        assert registration_event.id != event.id


@pytest.mark.asyncio
async def test_registered_creator_shares_and_revokes_without_regrant_on_replay(
    client, enforcing, monkeypatch
):
    monkeypatch.setattr(settings, "current_identity_enforced", True)
    monkeypatch.setattr(
        app.state,
        "current_identity_reader",
        Memberships({"owner", "teammate", "stranger"}),
        raising=False,
    )
    org_id, caller = await authority("adp-fixture", "owner")
    body = request()
    async with async_session_test() as db:
        result = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    workspace_id = result["workspace_id"]
    access_url = f"/workspaces/{workspace_id}/access/v1"

    def token(subject):
        return {
            "Authorization": f"Bearer {_mint(enforcing, sub=subject, **{'custom:org_id': 'adp-fixture'})}"
        }

    creator = await client.get(f"{access_url}/me", headers=token("owner"))
    assert creator.status_code == 200, creator.text
    assert "workspace:administer" in creator.json()["effective_permissions"]
    assignments = await client.get(f"{access_url}/grants", headers=token("owner"))
    assert assignments.status_code == 200, assignments.text
    assert assignments.json()["assignments"][0]["source"] == "explicit_assignment"
    assert assignments.json()["assignments"][0]["changed_by"] == "owner"
    for subject in ("teammate", "stranger"):
        assert (
            await client.get(f"{access_url}/me", headers=token(subject))
        ).status_code == 403
        assert (
            await client.get(f"/workspaces/{workspace_id}", headers=token(subject))
        ).status_code == 403

    granted = await client.post(
        f"{access_url}/grants",
        json={
            "target_subject": "teammate",
            "principal_type": "human",
            "permissions": ["workspace:read"],
            "reason": "approver_setup",
            "expected_revision": 0,
            "request_id": str(uuid.uuid4()),
        },
        headers=token("owner"),
    )
    assert granted.status_code == 200, granted.text
    assert (
        await client.get(f"{access_url}/me", headers=token("teammate"))
    ).status_code == 200
    visible = await client.get(f"/workspaces/{workspace_id}", headers=token("teammate"))
    assert visible.status_code == 200, visible.text
    assert visible.json()["id"] == str(workspace_id)
    assert (
        await client.get(f"{access_url}/me", headers=token("stranger"))
    ).status_code == 403

    revoked = await client.post(
        f"{access_url}/grants/{granted.json()['grant_id']}/revoke",
        json={
            "target_subject": "teammate",
            "principal_type": "human",
            "reason": "access_revocation",
            "expected_revision": 1,
            "request_id": str(uuid.uuid4()),
        },
        headers=token("owner"),
    )
    assert revoked.status_code == 200, revoked.text
    async with async_session_test() as db:
        replay = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        assert replay["workspace_id"] == workspace_id
        assert replay["created"] is False
        assert len((await db.scalars(select(WorkspaceGrantRecord))).all()) == 2
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1
    assert (
        await client.get(f"{access_url}/me", headers=token("teammate"))
    ).status_code == 403
    assert (
        await client.get(f"/workspaces/{workspace_id}", headers=token("teammate"))
    ).status_code == 403
    assert (
        await client.get(f"{access_url}/me", headers=token("owner"))
    ).status_code == 200


@pytest.mark.asyncio
async def test_registered_reads_do_not_pretend_managed_health_or_admit_managed_work(
    client, enforcing, monkeypatch
):
    monkeypatch.setattr(settings, "current_identity_enforced", True)
    monkeypatch.setattr(
        app.state, "current_identity_reader", Memberships({"owner"}), raising=False
    )
    org_id, caller = await authority("adp-fixture", "owner")
    body = request()
    async with async_session_test() as db:
        result = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    workspace_id = result["workspace_id"]
    headers = {
        "Authorization": f"Bearer {_mint(enforcing, sub='owner', **{'custom:org_id': 'adp-fixture'})}"
    }
    registered = await client.get(f"/workspaces/{workspace_id}", headers=headers)
    assert registered.status_code == 200, registered.text
    assert registered.json()["status"] == "registered"
    assert registered.json()["cluster_health"] == "Unknown"
    assert registered.json()["last_heartbeat"] is None

    async with async_session_test() as db:
        workspace = await db.get(Workspace, workspace_id)
        cluster = await db.get(Cluster, result["cluster_id"])
        workspace.status = "active"
        cluster.status = "Ready"
        cluster.health_status = "Healthy"
        cluster.last_heartbeat = datetime.now(UTC)
        await db.commit()
    corrupted = await client.get(f"/workspaces/{workspace_id}", headers=headers)
    assert corrupted.status_code == 200, corrupted.text
    assert corrupted.json()["status"] == "registered"
    assert corrupted.json()["cluster_health"] == "Unknown"
    assert corrupted.json()["last_heartbeat"] is None

    class Authorized:
        def __init__(self, *_args):
            pass

        async def resolve(self, **_kwargs):
            return object()

    monkeypatch.setattr(controller_deployments, "GrantBackedAuthority", Authorized)
    from app import operation_activation

    admission_modes = []
    monkeypatch.setattr(
        operation_activation,
        "require_admission_enabled",
        lambda *, execution_mode=None: admission_modes.append(execution_mode),
    )
    async with async_session_test() as db:
        with pytest.raises(
            ProxyError, match="execution consumer is not installed"
        ) as error:
            await get_workspace_cluster(workspace_id, org_id, db)
        assert error.value.status_code == 503
        with pytest.raises(
            ProvisioningUnavailable, match="execution consumer is not installed"
        ):
            await controller_deployments.preview_controller_deployment(
                db,
                policy_path=None,
                org_id=org_id,
                workspace_id=workspace_id,
                request_id=uuid.uuid4(),
                profile_id="fictional-managed-profile",
                name="fictional-workload",
                model_options={},
            )
        with pytest.raises(
            ProvisioningRefused, match="requires a reviewed registered Spot request"
        ):
            await controller_deployments.admit_controller_deployment(
                None,
                db,
                org_id=org_id,
                workspace_id=workspace_id,
                preview=None,
                approval_id=None,
                revision="unused",
            )
        assert (await db.get(Workspace, workspace_id)).status == "active"
        assert admission_modes == [None]


@pytest.mark.asyncio
async def test_writer_reuses_alias_without_regranting_and_rejects_changed_request():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        initial = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    async with async_session_test() as db:
        retry = await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        alias = await commit_existing_cluster(
            db,
            org_id,
            caller,
            body.model_copy(update={"operation_id": uuid.uuid4()}),
            "base",
            CONNECTION,
            TARGET,
        )
        assert retry["created"] is False
        assert alias["created"] is False
        assert alias["workspace_id"] == retry["workspace_id"] == initial["workspace_id"]
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db,
                org_id,
                caller,
                body.model_copy(update={"name": "different"}),
                "base",
                CONNECTION,
                TARGET,
            )
        assert error.value.status_code == 409
        assert len((await db.scalars(select(WorkspaceGrantRecord))).all()) == 1
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 2


@pytest.mark.asyncio
async def test_receipt_pins_base_project_before_credential_session_and_rejects_payload_change():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, body, "base-first", CONNECTION, TARGET
        )
    async with async_session_test() as db:
        assert (
            await pinned_registration_request(db, org_id, body)
        ).project_id == "base-first"
        for changed in (
            body.model_copy(update={"project_id": "base-second"}),
            body.model_copy(update={"namespace": "new-namespace"}),
        ):
            with pytest.raises(HTTPException) as error:
                await pinned_registration_request(db, org_id, changed)
            assert error.value.status_code == 409
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1


@pytest.mark.asyncio
async def test_writer_replay_never_restores_revoked_access_or_recreated_namespace():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db,
                org_id,
                caller,
                body,
                "base",
                CONNECTION,
                {**TARGET, "namespace_uid": "recreated"},
            )
        assert error.value.status_code == 409
        grant = (await db.scalars(select(WorkspaceGrantRecord))).one()
        grant.revoked_at = datetime.now(UTC)
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, org_id, caller, body, "base", CONNECTION, TARGET
            )
        assert error.value.status_code == 403
        assert (
            await db.scalars(select(WorkspaceGrantRecord))
        ).one().revoked_at is not None


@pytest.mark.asyncio
async def test_writer_refuses_cross_tenant_takeover_and_ungranted_actor():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
    other_org, other_caller = await authority("fictional-other-org")
    async with async_session_test() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, other_org, other_caller, body, "base", CONNECTION, TARGET
            )
        assert error.value.status_code == 409
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db,
                org_id,
                SimpleNamespace(
                    source_org_id=caller.source_org_id,
                    principal=SimpleNamespace(subject="stranger", account_type="human"),
                ),
                body,
                "base",
                CONNECTION,
                TARGET,
            )
        assert error.value.status_code == 403
        assert len((await db.scalars(select(Workspace))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("model", "field", "value"),
    [
        (Workspace, "name", "swapped-workspace"),
        (Workspace, "namespace_name", "swapped-namespace"),
        (Workspace, "operation_request_json", "{}"),
        (Cluster, "endpoint", "https://swapped.example.invalid"),
        (Cluster, "status", "Ready"),
        (Cluster, "actual_state_json", {}),
        (CloudAccount, "account_identifier", "000000000000"),
        (CloudAccount, "status", "Suspended"),
        (CloudAccount, "adp_credential_ids_json", "[]"),
    ],
)
async def test_replay_rejects_corrupt_binding_without_creating_a_receipt(
    model, field, value
):
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        record = (await db.scalars(select(model))).one()
        setattr(record, field, value)
        await db.commit()
    async with async_session_test() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db,
                org_id,
                caller,
                body.model_copy(update={"operation_id": uuid.uuid4()}),
                "base",
                CONNECTION,
                TARGET,
            )
        assert error.value.status_code == 409
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("corrupt", ["{", "{}", "[false]"])
async def test_replay_refuses_malformed_account_reference_metadata(corrupt):
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        await commit_existing_cluster(
            db, org_id, caller, body, "base", CONNECTION, TARGET
        )
        await db.execute(
            text("UPDATE cloud_accounts SET adp_credential_ids_json=:corrupt"),
            {"corrupt": corrupt},
        )
        await db.commit()
    async with async_session_test() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, org_id, caller, body, "base", CONNECTION, TARGET
            )
        assert error.value.status_code == 409
        assert len((await db.scalars(select(ClusterRegistrationRequest))).all()) == 1


@pytest.mark.asyncio
async def test_writer_refuses_corrupt_reused_account_without_creating_a_workspace():
    org_id, caller = await authority()
    body = request()
    async with async_session_test() as db:
        db.add(
            CloudAccount(
                org_id=org_id,
                provider="aws",
                account_identifier=body.aws_account_id,
                friendly_name="fictional",
                provisioning_mode="customer_onboarded",
                status="Active",
            )
        )
        await db.commit()
        await db.execute(text("UPDATE cloud_accounts SET adp_credential_ids_json='{}'"))
        await db.commit()
    async with async_session_test() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, org_id, caller, body, "base", CONNECTION, TARGET
            )
        assert error.value.status_code == 409
        for model in (
            Cluster,
            Workspace,
            ClusterRegistrationRequest,
            WorkspaceGrantRecord,
        ):
            assert (await db.scalars(select(model))).all() == []


@pytest.mark.asyncio
async def test_writer_rejects_a_managed_cluster_name_without_creating_account():
    org_id, caller = await authority()
    async with async_session_test() as db:
        db.add(Cluster(org_id=org_id, name="fictional-cluster", status="Ready"))
        await db.commit()
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, org_id, caller, request(), "base", CONNECTION, TARGET
            )
        assert error.value.status_code == 409
        assert (await db.scalars(select(CloudAccount))).all() == []


@pytest.mark.asyncio
async def test_writer_rolls_back_every_canonical_row_when_audit_flush_fails(
    monkeypatch,
):
    org_id, caller = await authority()
    original_flush = async_session_test.class_.flush

    async def fail_audit(self, *args, **kwargs):
        if any(isinstance(record, WorkspaceGrantChange) for record in self.new):
            raise RuntimeError("offline audit failure")
        return await original_flush(self, *args, **kwargs)

    monkeypatch.setattr(async_session_test.class_, "flush", fail_audit)
    async with async_session_test() as db:
        with pytest.raises(RuntimeError, match="offline audit failure"):
            await commit_existing_cluster(
                db, org_id, caller, request(), "base", CONNECTION, TARGET
            )
    async with async_session_test() as db:
        for model in (
            CloudAccount,
            Cluster,
            Workspace,
            WorkspaceGrantRecord,
            WorkspaceGrantChange,
            ClusterRegistrationRequest,
            Event,
        ):
            assert (await db.scalars(select(model))).all() == []


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("failure", "status"),
    [
        (IntegrityError("INSERT", {}, ValueError("private provider detail")), 409),
        (SQLAlchemyError("private database detail"), 503),
    ],
)
async def test_writer_redacts_database_errors_and_rolls_back(
    failure, status, monkeypatch
):
    org_id, caller = await authority()
    original_flush = async_session_test.class_.flush

    async def fail_receipt(self, *args, **kwargs):
        if any(isinstance(record, ClusterRegistrationRequest) for record in self.new):
            raise failure
        return await original_flush(self, *args, **kwargs)

    monkeypatch.setattr(async_session_test.class_, "flush", fail_receipt)
    async with async_session_test() as db:
        with pytest.raises(HTTPException) as error:
            await commit_existing_cluster(
                db, org_id, caller, request(), "base", CONNECTION, TARGET
            )
        assert error.value.status_code == status
        assert "private" not in str(error.value.detail)
    async with async_session_test() as db:
        for model in (
            CloudAccount,
            Cluster,
            Workspace,
            WorkspaceGrantRecord,
            WorkspaceGrantChange,
            ClusterRegistrationRequest,
            Event,
        ):
            assert (await db.scalars(select(model))).all() == []
