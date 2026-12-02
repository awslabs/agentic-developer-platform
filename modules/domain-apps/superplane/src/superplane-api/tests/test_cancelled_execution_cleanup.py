"""Current owner metadata cannot grant cleanup after consent loss or deletion."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest
from harness_jobs.effects import CallEffect, call_effect
from harness_jobs.identity import OperationRefused
from superplane_auth.policy import Permission, expand_permissions

from app.services.cancelled_execution_cleanup import consent_metadata

DESCRIPTOR = {"credential_id": "connection", "tenant_id": "tenant-example"}
METADATA = {
    "id": "connection",
    "scope": "user",
    "service": "nebius",
    "credential_type": "config_file",
    "agent_consent": True,
    "scopes": {"nebius_tenant_id": "tenant-example"},
    "expires_at": None,
}


@pytest.mark.parametrize(
    "change",
    [None, "revoked", "deleted", "foreign", "team", "provider", "duplicate", "missing"],
)
def test_owner_consent(change):
    value = deepcopy(METADATA)
    if change == "revoked":
        value["agent_consent"] = False
    if change == "deleted":
        value["expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    if change == "foreign":
        value["scopes"]["nebius_tenant_id"] = "different"
    if change == "team":
        value["scope"] = "team"
    if change == "provider":
        value["service"] = "aws"
    values = (
        []
        if change == "missing"
        else [value, value]
        if change == "duplicate"
        else [value]
    )
    if change:
        with pytest.raises(OperationRefused):
            consent_metadata(values, DESCRIPTOR)
    else:
        consent_metadata(values, DESCRIPTOR)


def test_recovery_grant_is_explicit_and_cannot_provision():
    assert Permission.RECOVER in expand_permissions({Permission.ADMINISTER})
    assert Permission.RECOVER not in expand_permissions({Permission.PROVISION})
    assert expand_permissions({Permission.RECOVER}) == {
        Permission.RECOVER,
        Permission.READ,
    }


def test_nebius_removal_is_exact():
    assert call_effect("delete_cluster", provider="nebius") is CallEffect.REMOVES
    assert call_effect("delete_unknown", provider="nebius") is CallEffect.UNRECOGNIZED
    assert call_effect("delete_cluster", provider="unknown") is CallEffect.UNRECOGNIZED
    assert call_effect("launch", provider="nebius") is CallEffect.CREATES
