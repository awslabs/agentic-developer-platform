"""Paused execution still permits authorized quota edits without losing inheritance."""

import json
import uuid
from datetime import UTC, datetime
from decimal import Decimal

import pytest
from app.config import settings
from app.models.organization import Organization
from app.models.workspace import Workspace
from app.models.workspace_grant import WorkspaceGrantRecord
from superplane_auth.policy import Permission

from tests.conftest import async_session_test
from tests.test_organization_grants import seed


async def quota_workspace(monkeypatch, *, overrides=None, permission=Permission.SPEND):
    org_id, claims, headers = await seed(monkeypatch)
    workspace_id = uuid.uuid4()
    async with async_session_test() as db:
        org = await db.get(Organization, org_id)
        org.quotas_json = json.dumps(
            {
                "max_gpus": 4,
                "max_nodes": 5,
                "max_workspaces": 20,
                "max_cost_per_day": 50,
                "allowed_clouds": ["aws", "nebius"],
            }
        )
        workspace = Workspace(
            id=workspace_id,
            org_id=org_id,
            name="registered-target",
            isolation_mode="dedicated",
            status="Ready",
            quotas_json=overrides,
            budget_max_gpus=None,
            budget_max_daily_usd=None,
        )
        db.add(workspace)
        await db.flush()
        grant = WorkspaceGrantRecord(
            workspace_id=workspace_id,
            org_id=org_id,
            principal="verified-human",
            principal_type="human",
            permissions=permission.value,
        )
        db.add(grant)
        await db.commit()
    monkeypatch.setenv("SUPERPLANE_MANAGEMENT_ONLY", "true")
    monkeypatch.setattr(settings, "superplane_direct_execution_enabled", False)
    return org_id, workspace_id, grant.id, claims, headers


@pytest.mark.parametrize(
    "overrides", [None, "{}", '{"max_nodes":9,"allowed_clouds":["nebius"]}']
)
async def test_partial_quota_patch_preserves_inherited_and_explicit_limits(
    client, monkeypatch, overrides
):
    org_id, workspace_id, _, _, headers = await quota_workspace(
        monkeypatch, overrides=overrides
    )
    path = f"/workspaces/{workspace_id}/quota"
    before = await client.get(path, headers=headers)
    assert before.status_code == 200, before.text
    updated = await client.patch(path, headers=headers, json={"max_gpus": 6})
    assert updated.status_code == 200, updated.text
    expected = {**before.json()["quotas"], "max_gpus": 6}
    assert updated.json()["quotas"] == expected
    assert (await client.get(path, headers=headers)).json()["quotas"] == expected
    async with async_session_test() as db:
        workspace = await db.get(Workspace, workspace_id)
        assert json.loads(workspace.quotas_json) == {
            **(json.loads(overrides) if overrides else {}),
            "max_gpus": 6,
        }
        assert workspace.budget_max_gpus == 6
        assert workspace.budget_max_daily_usd is None
        # Omitted limits remain inherited rather than snapshots of today's org.
        org = await db.get(Organization, org_id)
        inherited = json.loads(org.quotas_json)
        inherited.update(
            max_nodes=7, max_workspaces=22, max_cost_per_day=75, allowed_clouds=["aws"]
        )
        org.quotas_json = json.dumps(inherited)
        await db.commit()
    later = await client.get(path, headers=headers)
    assert later.status_code == 200
    limits = later.json()["quotas"]
    explicit = json.loads(overrides) if overrides else {}
    assert limits["max_gpus"] == 6
    assert limits["max_nodes"] == explicit.get("max_nodes", 7)
    assert limits["max_workspaces"] == 22
    assert Decimal(limits["max_cost_per_day"]) == Decimal(75)
    assert limits["allowed_clouds"] == explicit.get("allowed_clouds", ["aws"])


async def test_quota_routes_keep_current_workspace_authorization(client, monkeypatch):
    _, workspace_id, grant_id, claims, headers = await quota_workspace(
        monkeypatch, permission=Permission.READ
    )
    path = f"/workspaces/{workspace_id}/quota"
    assert (await client.get(path)).status_code == 401
    assert (await client.patch(path, json={"max_gpus": 6})).status_code == 401
    assert (await client.get(path, headers=headers)).status_code == 200
    assert (
        await client.patch(path, headers=headers, json={"max_gpus": 6})
    ).status_code == 403
    async with async_session_test() as db:
        grant = await db.get(WorkspaceGrantRecord, grant_id)
        grant.permissions = Permission.SPEND.value
        await db.commit()
    assert (
        await client.patch(path, headers=headers, json={"max_gpus": 6})
    ).status_code == 200
    claims["sub"] = "different-human"
    assert (await client.get(path, headers=headers)).status_code == 403
    assert (
        await client.patch(path, headers=headers, json={"max_gpus": 7})
    ).status_code == 403
    claims["sub"] = "verified-human"
    async with async_session_test() as db:
        grant = await db.get(WorkspaceGrantRecord, grant_id)
        grant.revoked_at = datetime.now(UTC)
        await db.commit()
    assert (await client.get(path, headers=headers)).status_code == 403
    assert (
        await client.patch(path, headers=headers, json={"max_gpus": 7})
    ).status_code == 403
    async with async_session_test() as db:
        workspace = await db.get(Workspace, workspace_id)
        assert workspace.budget_max_gpus == 6


async def test_quota_edit_does_not_activate_execution(client, monkeypatch):
    _, workspace_id, _, _, headers = await quota_workspace(
        monkeypatch, permission=Permission.ADMINISTER
    )
    assert (
        await client.patch(
            f"/workspaces/{workspace_id}/quota", headers=headers, json={"max_gpus": 6}
        )
    ).status_code == 200
    response = await client.post(
        f"/workspaces/{workspace_id}/deployments/{uuid.uuid4()}/execution",
        headers=headers,
        json={"action": "launch"},
    )
    assert response.status_code == 503
    assert response.json()["detail"] == "Workspace execution is not activated"
    assert settings.superplane_direct_execution_enabled is False
