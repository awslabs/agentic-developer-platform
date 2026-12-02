"""Partial capability edits retain verified workload scope and owner stop controls."""

import hashlib
import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from fastapi import HTTPException
from l5_services.models.configuration import ConfigurationReceipt
from sqlalchemy import select

from tests.products.test_l5_devops_resource_verification import (
    api_setup as api_setup,
)
from tests.products.test_l5_devops_resource_verification import (
    app as app,
)
from tests.products.test_l5_devops_resource_verification import (
    begin_verification,
)
from tests.products.test_l5_devops_resource_verification import (
    l5_owner as l5_owner,
)
from tests.products.test_l5_devops_resource_verification import (
    resource_setup as resource_setup,
)


@pytest.fixture
async def workload_configuration(test_client, db_session, resource_setup):  # noqa: F811
    item, setup = resource_setup, resource_setup.setup
    await begin_verification(test_client, db_session, item)
    assert await setup.worker.execute(setup.messages.pop())
    resources = await test_client.get(setup.path + "/bindings/" + item.operation["binding_id"] + "/resources")
    assert resources.status_code == 200, resources.text
    refs = resources.json()
    settings = deepcopy(setup.draft["settings"])
    settings["enabled"] = True
    settings["limits"] = {
        "max_cost": "1.00",
        "currency": "USD",
        "deadline_seconds": 300,
        "max_provider_attempts": 1,
        "max_polls": 10,
        "concurrency": 1,
        "policy_ref": {**setup.fixture.reference, "record_type": "policy", "record_id": "offline-policy"},
    }
    settings["devops"]["accounts"][0]["environments"][0]["resource_refs"] = refs["resource_refs"]
    settings["devops"]["trigger_policies"] = [
        {
            "trigger_id": "manual-investigation",
            "kind": "manual",
            "enabled": True,
            "capability": "investigation",
            "binding_id": item.operation["binding_id"],
            "environment_ref": setup.environment,
            "resource_refs": refs["resource_refs"],
            "telemetry_refs": refs["telemetry_refs"],
        }
    ]
    # A setup save does not admit work or create a budget row.
    saved = await test_client.put(
        setup.path + "/configuration",
        json=settings,
        headers={"If-Match": '"' + setup.draft["hash"] + '"', "Idempotency-Key": "partial_workload_initial_01"},
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["state"] == "ready"
    return {"path": setup.path + "/configuration", "saved": saved.json(), "etag": saved.headers["etag"], "setup": setup}


async def test_additive_partial_update_keeps_verified_inherited_sources_and_original_request(test_client, db_session, workload_configuration):
    fixture = workload_configuration
    previous = fixture["saved"]
    changes = {
        "capabilities": ["investigation", "prevention"],
        "devops": {**previous["settings"]["devops"], "operational_review": {"mode": "read_only", "schedule_mode": "bounded_once"}},
        "limits": {**previous["settings"]["limits"], "max_polls": 12},
    }
    key = "partial_workload_add_review_01"
    saved = await test_client.put(fixture["path"], json=changes, headers={"If-Match": fixture["etag"], "Idempotency-Key": key})
    assert saved.status_code == 200, saved.text
    result = saved.json()
    assert result["revision"] == previous["revision"] + 1
    assert result["settings"]["capabilities"] == changes["capabilities"]
    assert result["settings"]["devops"] == changes["devops"]
    assert result["settings"]["source_refs"] == previous["settings"]["source_refs"]
    assert "source_refs" in previous["inherited_fields"] and "source_refs" in result["inherited_fields"]
    receipt = await db_session.scalar(select(ConfigurationReceipt).where(ConfigurationReceipt.idempotency_key == key))
    assert (
        receipt.request_hash
        == hashlib.sha256(json.dumps({"settings": changes, "if_match": fixture["etag"]}, sort_keys=True, separators=(",", ":")).encode()).hexdigest()
    )
    invalid = {"devops": {**deepcopy(result["settings"]["devops"]), "paused": True}}
    invalid["devops"]["accounts"][0]["environments"][0]["resource_refs"][0]["record_id"] += "-other"
    rejected = await test_client.put(
        fixture["path"], json=invalid, headers={"If-Match": saved.headers["etag"], "Idempotency-Key": "partial_workload_foreign_01"}
    )
    assert rejected.status_code == 409 and rejected.json()["detail"]["code"] == "resource_readback_changed", rejected.text
    current = await test_client.get(fixture["path"])
    assert current.status_code == 200 and current.json()["revision"] == result["revision"], current.text
    fixture["setup"].native.create_backlog_task.assert_not_called()


@pytest.mark.parametrize("fault", ["none", "changed_resource", "changed_limit", "unpause"])
async def test_only_exact_closing_edit_can_retain_unavailable_workload_readback(test_client, workload_configuration, monkeypatch, fault):
    from src import l5_devops_resource_revalidation, l5_devops_resources

    fixture = workload_configuration
    previous = fixture["saved"]
    future = datetime.now(UTC) + timedelta(minutes=20)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr(l5_devops_resources, "datetime", Later)
    revalidate = AsyncMock(side_effect=HTTPException(409, detail={"code": "diagnostic_provider_unavailable"}))
    monkeypatch.setattr(l5_devops_resource_revalidation, "revalidate", revalidate)
    changes = {"devops": {**deepcopy(previous["settings"]["devops"]), "paused": fault != "unpause"}}
    if fault == "changed_resource":
        changes["devops"]["accounts"][0]["environments"][0]["resource_refs"][0]["record_id"] += "-other"
    elif fault == "changed_limit":
        changes["limits"] = {**previous["settings"]["limits"], "max_polls": 12}
    response = await test_client.put(
        fixture["path"], json=changes, headers={"If-Match": fixture["etag"], "Idempotency-Key": "partial_workload_pause_01"}
    )
    if fault == "none":
        assert response.status_code == 200, response.text
        assert response.json()["settings"]["devops"]["paused"] is True
        assert response.json()["settings"]["source_refs"] == previous["settings"]["source_refs"]
        revalidate.assert_not_awaited()
    else:
        assert response.status_code == 409, response.text
        assert response.json()["detail"]["code"] == "diagnostic_provider_unavailable"
        revalidate.assert_awaited_once()
        current = await test_client.get(fixture["path"])
        assert current.status_code == 200, current.text
        assert current.json()["revision"] == previous["revision"]
    fixture["setup"].native.create_backlog_task.assert_not_called()


async def test_exact_alarm_pause_preserves_existing_stop_authority(test_client, workload_configuration, monkeypatch):
    from src import l5_devops_alarms, l5_devops_resource_revalidation, l5_devops_resources
    from src.l5_backend_devops import DevopsService

    fixture = workload_configuration
    selected = deepcopy(fixture["saved"]["settings"]["devops"])
    manual = selected["trigger_policies"][0]
    environment = manual["environment_ref"]
    alarm = {"alarm_arn": "arn:aws:cloudwatch:us-east-1:123456789012:alarm:dedicated-errors", "alarm_revision": "a" * 64}
    selected["trigger_policies"].append(
        {**manual, "trigger_id": "alarm-investigation", "kind": "native_event", "environment_refs": [environment], "severities": ["high"]}
    )
    selected["incident_sources"] = [
        {
            **alarm,
            "source_id": "dedicated-errors",
            "trigger_id": "alarm-investigation",
            "kind": "cloudwatch_alarm",
            "source_ref": environment,
            "environment_ref": environment,
            "enabled_at": datetime.now(UTC).isoformat(),
        }
    ]
    # Simulate only the independent native alarm installation reads; retain
    # the real mounted save, source authority and activation checks.
    provider = AsyncMock(return_value=SimpleNamespace(client=lambda *args, **kwargs: fixture["setup"].native))
    monkeypatch.setattr(DevopsService, "selected_provider", provider)
    health, read = AsyncMock(return_value={"state": "ready"}), AsyncMock(return_value=[alarm])
    monkeypatch.setattr(l5_devops_alarms, "receiver_health", health)
    monkeypatch.setattr(l5_devops_alarms, "read_alarms", read)
    configured = await test_client.put(
        fixture["path"],
        json={"devops": selected},
        headers={"If-Match": fixture["etag"], "Idempotency-Key": "partial_workload_alarm_01"},
    )
    assert configured.status_code == 200, configured.text
    health.assert_awaited_once()
    read.assert_awaited_once()
    health.reset_mock()
    read.reset_mock()
    provider.reset_mock()
    provider.side_effect = AssertionError("Pausing cannot require a new native read")
    future = datetime.now(UTC) + timedelta(minutes=20)

    class Later(datetime):
        @classmethod
        def now(cls, tz=None):
            return future

    monkeypatch.setattr(l5_devops_resources, "datetime", Later)
    revalidate = AsyncMock(side_effect=HTTPException(409, detail={"code": "diagnostic_provider_unavailable"}))
    monkeypatch.setattr(l5_devops_resource_revalidation, "revalidate", revalidate)
    selected["trigger_policies"][1]["paused"] = True
    changes = {"devops": selected}
    stale = await test_client.put(
        fixture["path"], json=changes, headers={"If-Match": fixture["etag"], "Idempotency-Key": "partial_workload_alarm_pause_01"}
    )
    assert stale.status_code == 412, stale.text
    paused = await test_client.put(
        fixture["path"], json=changes, headers={"If-Match": configured.headers["etag"], "Idempotency-Key": "partial_workload_alarm_pause_01"}
    )
    assert paused.status_code == 200, paused.text
    assert paused.json()["settings"]["devops"] == selected
    assert paused.json()["settings"]["source_refs"] == configured.json()["settings"]["source_refs"]
    revalidate.assert_not_awaited()
    health.assert_not_awaited()
    read.assert_not_awaited()
    provider.assert_not_awaited()
    fixture["setup"].native.create_backlog_task.assert_not_called()
