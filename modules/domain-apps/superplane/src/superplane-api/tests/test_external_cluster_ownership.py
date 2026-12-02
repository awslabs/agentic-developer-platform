"""Offline lifecycle fences for registered, externally owned EKS targets."""

import uuid
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest
from app.config import settings
from app.routers import accounts, heartbeat, internal, workspaces
from app.schemas.proxy import HeartbeatRequest
from app.schemas.workspace import CreateWorkspaceRequest
from app.services import external_ownership, lifecycle_proposals, retirement
from app.services.provisioning import ProvisioningRefused
from fastapi import HTTPException


def target(external=True):
    return SimpleNamespace(
        id=uuid.uuid4(),
        org_id=uuid.uuid4(),
        status="Active",
        actual_state_json={"external_registration": {}}
        if external
        else {"workspace_bootstrap": {}},
    )


def workspace(cluster):
    return SimpleNamespace(
        id=uuid.uuid4(),
        org_id=cluster.org_id,
        cluster_id=cluster.id,
        shared_cluster_id=None,
        provisioning_operation_id=None,
        status="Active",
        is_default=False,
    )


@pytest.mark.asyncio
@pytest.mark.parametrize("external", [True, False])
async def test_external_marker_outweighs_corrupt_status(external):
    cluster = target(external)
    cluster.status = "Ready"
    owner = workspace(cluster)
    owner.status = "Teardown"
    db = SimpleNamespace(scalar=AsyncMock(return_value=cluster))

    assert (
        await external_ownership.workspace_has_external_cluster(db, owner, lock=True)
        is external
    )
    assert external_ownership.is_external_cluster(cluster) is external
    assert "FOR UPDATE" in str(db.scalar.call_args.args[0])


@pytest.mark.asyncio
async def test_workspace_delete_refuses_external_before_teardown(monkeypatch):
    cluster = target()
    owner = workspace(cluster)
    owner.status = "Teardown"
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = owner
    db.execute.return_value = result
    db.scalar.return_value = cluster
    monkeypatch.setattr(settings, "superplane_paid_worker_mode", "legacy")
    monkeypatch.setattr(
        "app.operation_activation.require_admission_enabled", lambda **options: None
    )

    with pytest.raises(HTTPException, match="Externally managed") as refusal:
        await workspaces.delete_workspace(owner.id, owner.org_id, db, None)
    assert refusal.value.status_code == 409
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("service", [retirement, lifecycle_proposals])
async def test_lifecycle_admission_refuses_external_with_active_status(
    monkeypatch, service
):
    cluster = target()
    owner = workspace(cluster)
    db = SimpleNamespace(scalar=AsyncMock(side_effect=[owner, cluster]))
    monkeypatch.setattr(
        service,
        "GrantBackedAuthority",
        lambda factory: SimpleNamespace(resolve=AsyncMock(return_value=object())),
    )

    with pytest.raises(ProvisioningRefused, match="externally managed"):
        await (
            service._workspace(db, owner.org_id, owner.id)
            if service is retirement
            else service.workspace_scope(db, owner.org_id, owner.id)
        )


@pytest.mark.asyncio
async def test_controller_metadata_writers_cannot_erase_external_marker(monkeypatch):
    cluster = target()
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = cluster
    db.execute.return_value = result
    monkeypatch.setattr(heartbeat.settings, "legacy_heartbeat_enabled", True)
    with pytest.raises(HTTPException) as refused:
        await heartbeat.ingest_heartbeat(
            HeartbeatRequest(cluster_id=cluster.id, health_status="Healthy"), db
        )
    assert refused.value.status_code == 409
    with pytest.raises(HTTPException) as refused:
        await internal.update_cluster_resources(
            cluster.id, internal.ClusterResourceUpdate(), db
        )
    assert refused.value.status_code == 409
    assert cluster.actual_state_json == {"external_registration": {}}
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_account_deregistration_preserves_referenced_workspace():
    account_id = uuid.uuid4()
    org_id = uuid.uuid4()
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = object()
    db.execute.return_value = result
    db.scalar.return_value = uuid.uuid4()
    with pytest.raises(HTTPException) as refused:
        await accounts.delete_account(account_id, org_id, db)
    assert refused.value.status_code == 409
    db.delete.assert_not_awaited()


@pytest.mark.asyncio
async def test_adoption_refuses_external_cluster_before_work_and_keeps_managed_target():
    cluster = target()
    cluster.name = "fixture-eks"
    db = AsyncMock()
    result = MagicMock()
    result.all.return_value = [cluster]
    db.scalars.return_value = result
    body = CreateWorkspaceRequest(
        name="fixture-workspace", mode="adopt", cluster_reference="fixture-eks"
    )
    with pytest.raises(ProvisioningRefused, match="externally managed"):
        await external_ownership.reject_external_adoption(db, cluster.org_id, body)
    cluster.actual_state_json = {"workspace_bootstrap": {}}
    await external_ownership.reject_external_adoption(db, cluster.org_id, body)
    db.execute.assert_not_awaited()


@pytest.mark.asyncio
async def test_reconciler_skips_external_drift_and_failed_retry():
    from app.services.workspace_reconciler import WorkspaceReconciler

    cluster = target()
    owner = workspace(cluster)
    owner.status = "Failed"
    owner.bootstrap_retry_count = 9
    db = AsyncMock()
    db.scalar.return_value = cluster
    reconciler = WorkspaceReconciler(MagicMock())
    assert await reconciler._retry_bootstrap(db, owner) == "skipped"
    assert not await reconciler._check_drift(db, owner, cluster)
    db.execute.assert_not_awaited()
    db.commit.assert_not_awaited()


@pytest.mark.asyncio
async def test_manual_reconcile_refuses_external_even_with_failed_status():
    from app.services.workspace_reconciler import WorkspaceReconciler

    cluster = target()
    owner = workspace(cluster)
    owner.status = "Failed"
    db = AsyncMock()
    result = MagicMock()
    result.scalar_one_or_none.return_value = owner
    db.execute.return_value = result
    db.scalar.return_value = cluster
    factory = MagicMock()
    factory.return_value.__aenter__ = AsyncMock(return_value=db)
    factory.return_value.__aexit__ = AsyncMock(return_value=None)

    observed = await WorkspaceReconciler(factory).reconcile_workspace(owner.id)
    assert observed["action"] == "no_action"
    assert observed["message"] == "Externally managed cluster is not reconciled"
    db.commit.assert_not_awaited()
