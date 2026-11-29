"""Review action selection must be supported by the verified diagnostic reader."""

from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from fastapi import HTTPException

from src import l5_devops_resources as resources


@pytest.mark.parametrize("actions", [None, ["ecs:DescribeServices"], ["ecs:DescribeTaskDefinition"]])
async def test_review_actions_require_nonempty_permissions_in_the_selected_binding(monkeypatch, actions):
    connection = {
        "tenant_id": "tenant",
        "project_id": "project",
        "source_connection_id": "aws",
        "record_type": "connection",
        "record_id": "aws",
        "record_revision": "v1",
    }
    settings = {"devops": {"hosting_connection_ref": connection, "region": "us-east-1", "accounts": []}}
    binding = SimpleNamespace(
        binding_id="binding",
        connection_ref=connection,
        provider_identity={"region": "us-east-1", "account_id": "123456789012", "role_arn": "setup"},
        ownership="customer_linked",
    )
    config = SimpleNamespace(handoff_state="linked", configuration_id="configuration")
    resource_arn = "arn:aws:ecs:us-east-1:123456789012:service/demo/demo"
    observation = {
        "resource_selection": {
            "connection_ref": {**connection, "record_type": "credential"},
            "setup_role_arn": "setup",
            "account_id": "123456789012",
            "role_arn": "reader",
            "workload_kind": "ecs",
            "resource_arn": resource_arn,
            "telemetry_arn": "log-group",
        },
        "observations": {"services": 1, "clusters": 1},
        "association_id": "association",
        "association_readback": {
            "associationId": "association",
            "agentSpaceId": "space",
            "serviceId": "aws",
            "status": "valid",
            "configuration": {"aws": {"accountId": "123456789012", "accountType": "monitor", "assumableRoleArn": "reader"}},
        },
        "effective_scope": {"policy_snapshot": {"selected_resources": {"ecs:DescribeServices": [resource_arn]}}},
    }
    receipt = SimpleNamespace(configuration_revision=1, resource_observation=observation)
    db = SimpleNamespace(
        execute=AsyncMock(return_value=Mock(all=Mock(return_value=[(binding, config)]))),
        get=AsyncMock(return_value=SimpleNamespace(settings=settings)),
    )
    monkeypatch.setattr("src.auth.l5_devops_resource_scope.current_resource_environment", AsyncMock(return_value=True))
    monkeypatch.setattr(resources, "original_setup", AsyncMock(return_value=receipt))
    monkeypatch.setattr(
        resources,
        "access_policy_document",
        Mock(
            return_value={
                "document": {"native_space_id": "space", "resource_observation": observation},
                "native_readiness": "ready",
            }
        ),
    )
    kwargs = dict(tenant_id="tenant", project_id="project", owner_id="owner", settings=settings, binding_id="binding", diagnostic_actions=actions)
    if actions == ["ecs:DescribeTaskDefinition"]:
        with pytest.raises(HTTPException) as error:
            await resources.resource_options(db, **kwargs)
        assert error.value.status_code == 409 and error.value.detail["code"] == "diagnostic_read_scope_missing"
    else:
        options = await resources.resource_options(db, **kwargs)
        assert len(options) == 1 and options[0]["resource_refs"][0]["record_id"] == resource_arn
