from copy import deepcopy
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src.l5_setup_incident_evidence import candidates, incident_evidence


def test_candidate_pairing_uses_workload_tags_and_preserves_existing_reader():
    saved = {"workload_kind": "lambda", "resource_arn": "lambda-one", "telemetry_arn": "log-one:*", "reader_mode": "existing", "role_arn": "role-one"}
    items = [
        {"kind": "lambda", "arn": "lambda-one", "workload": "one"},
        {"kind": "logs", "arn": "log-one", "workload": "one"},
        {"kind": "ecs", "arn": "ecs-two", "workload": "two"},
        {"kind": "logs", "arn": "log-two", "workload": "two"},
        {"kind": "logs", "arn": "foreign", "workload": "other"},
    ]
    result = candidates("binding", items, saved)
    assert len(result) == 2
    assert result[0]["value"] == {"binding_id": "binding", **saved}
    assert result[1]["value"]["resource_arn"] == "ecs-two"
    assert result[1]["value"]["telemetry_arn"] == "log-two:*"
    assert candidates("binding", items[2:] + [{"kind": "logs", "arn": "ambiguous", "workload": "two"}], None) == []


@pytest.mark.parametrize("fault", [None, "account", "connection", "region", "generation"])
async def test_incident_evidence_keeps_selected_product_environment_and_configuration(monkeypatch, fault):
    from src.l5_backend_devops import DevopsService

    backend = SimpleNamespace(db=Mock(), devops_workload_options=AsyncMock(return_value={"items": []}))
    config = SimpleNamespace()
    version = SimpleNamespace(hash="config", settings={"enabled": True, "devops": {}})
    binding = SimpleNamespace(
        binding_id="binding",
        generation=1,
        connection_ref={"record_id": "credential"},
        provider_identity={"account_id": "123456789012", "region": "us-east-1"},
        native_resource_ref={"record_id": "native-space"},
        readiness=[],
    )
    latest = deepcopy(binding)
    if fault == "generation":
        latest.generation += 1
    monkeypatch.setattr(DevopsService, "current", AsyncMock(return_value=(config, version)))
    monkeypatch.setattr(DevopsService, "binding", AsyncMock(side_effect=[binding, latest]))
    env = SimpleNamespace(credential_id="credential", namespace="123456789012", native_id="us-east-1")
    if fault in {"account", "connection", "region"}:
        setattr(env, {"account": "namespace", "connection": "credential_id", "region": "native_id"}[fault], "foreign")
    if fault:
        with pytest.raises(HTTPException) as error:
            await incident_evidence(backend, "product", "project", env)
        assert error.value.status_code == (412 if fault == "generation" else 409)
        if fault != "generation":
            backend.devops_workload_options.assert_not_awaited()
    else:
        result = await incident_evidence(backend, "product", "project", env)
        assert result[0]["value"]["enabled"] is True
        assert result[0]["value"]["binding_generation"] == 1
        assert result[0]["value"]["native_space_id"] == "native-space"
        assert result[0]["value"]["supported_entry"] == "manual_investigation"
    backend.db.commit.assert_not_called()


async def test_enabled_setup_allows_discovery_but_still_rejects_selection_writes(monkeypatch):
    from src import l5_devops_workloads as workloads

    config = SimpleNamespace(tenant_id="tenant")
    version = SimpleNamespace(settings={"enabled": True, "capabilities": ["investigation"]})
    monkeypatch.setattr(workloads.DevopsService, "current", AsyncMock(return_value=(config, version)))
    monkeypatch.setattr(workloads.DevopsService, "binding", AsyncMock(return_value="binding"))
    monkeypatch.setattr(workloads, "current_resource_environment", AsyncMock(return_value=True))
    backend = SimpleNamespace(db=Mock())
    assert (await workloads.target(backend, "product", "project", "binding", require_disabled=False))[-1] == "binding"
    with pytest.raises(HTTPException) as error:
        await workloads.target(backend, "product", "project", "binding")
    assert error.value.status_code == 409
