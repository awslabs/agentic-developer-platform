"""Binding adoption consumes scoped, current evidence and cannot mint it."""

from copy import deepcopy
from datetime import UTC, datetime, timedelta

import pytest

from l5_services.adapters.transform.bindings import QualifiedTransformBinding
from l5_services.workers.execution import AuthorityRevoked


def selected():
    identity = {"account_id": "123456789012", "region": "us-east-1", "role_arn": "arn:aws:iam::123456789012:role/transform"}
    scope = {"tenant_id": "tenant-a", "product_id": "product-a", "project_id": "project-a"}
    reference = {"tenant_id": "tenant-a", "project_id": "project-a", "record_type": "transform_definition",
                 "record_id": "definition-a", "record_revision": "1", "source_connection_id": "connection-a"}
    evidence = {"scope": scope, "provider_identity": identity, "native_resource_ref": reference,
                "qualification_expires_at": (datetime.now(UTC) + timedelta(minutes=5)).isoformat(),
                "state": "ready", "gaps": [], "readiness": [{"kind": "retained_transform_qualification", "provider_contacted": False}]}
    return {"scope": scope, "transform_binding_readback": evidence}, identity, reference


async def test_qualified_definition_adoption_retains_provenance_without_provider_claim():
    verified, identity, reference = selected()
    native = await QualifiedTransformBinding(verified, identity).read(reference, verified)
    assert native == verified["transform_binding_readback"]
    assert native["readiness"][0]["provider_contacted"] is False
    native["state"] = "changed"
    assert verified["transform_binding_readback"]["state"] == "ready"


@pytest.mark.parametrize("change", ["scope", "identity", "reference", "expired", "missing", "gaps"])
async def test_unqualified_or_foreign_adoption_is_denied(change):
    verified, identity, reference = selected()
    if change == "scope":
        verified["transform_binding_readback"]["scope"] = {"tenant_id": "foreign"}
    elif change == "identity":
        identity = {**identity, "account_id": "999999999999"}
    elif change == "reference":
        reference = {**reference, "record_id": "foreign"}
    elif change == "expired":
        verified["transform_binding_readback"]["qualification_expires_at"] = (datetime.now(UTC) - timedelta(seconds=1)).isoformat()
    elif change == "missing":
        del verified["transform_binding_readback"]
    else:
        verified["transform_binding_readback"]["gaps"] = ["unqualified"]
    with pytest.raises(AuthorityRevoked):
        await QualifiedTransformBinding(deepcopy(verified), identity).read(reference, verified)


async def test_fresh_broker_observation_timestamp_does_not_change_provider_identity():
    verified, identity, reference = selected()
    provider = QualifiedTransformBinding(verified, {**identity, "verified_at": datetime.now(UTC).isoformat()})
    assert (await provider.read(reference, verified))["provider_identity"] == identity
