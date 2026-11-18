"""An owned empty workspace registers exact installed resources via ADP setup."""

from copy import deepcopy
from datetime import UTC, datetime
from types import SimpleNamespace

import pytest
from botocore.exceptions import EndpointConnectionError

from l5_services.adapters.security.binding import SecurityBindingAdapter
from l5_services.security_source_resources import source_resources


@pytest.mark.asyncio
@pytest.mark.parametrize("lost_response", [False, True])
@pytest.mark.parametrize("empty_resources", [{}, {"iamRoles": [], "s3Buckets": []}])
async def test_registration_reconciles_the_same_space_without_repeating_update(lost_response, empty_resources):
    identity = {"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/Connection",
                "region": "us-east-1", "verified_at": datetime.now(UTC).isoformat()}
    created = datetime(2026, 10, 26, tzinfo=UTC)
    reference = {"record_id": "space-one", "record_revision": created.isoformat()}
    resources = source_resources("tenant-one", "product-one", "project-one", "config-one", "123456789012", "us-east-1")
    binding = SimpleNamespace(ownership="adp_created", provider_identity=identity, readiness=[], creation_receipt={
        "native_resource_ref": reference, "provider_identity": identity, "operation_id": "original-operation", "intent_hash": "a" * 64})
    space = {"agentSpaceId": "space-one", "createdAt": created, "name": "adp-original-operation", "description": "ADP setup " + "a" * 64,
             "awsResources": deepcopy(empty_resources)}

    class Native:
        updates = 0

        def batch_get_agent_spaces(self, *, agentSpaceIds):
            assert agentSpaceIds == ["space-one"]
            return {"agentSpaces": [deepcopy(space)]}

        def update_agent_space(self, **request):
            self.updates += 1
            assert request["awsResources"] == resources
            assert request["agentSpaceId"] == "space-one"
            space.update(request)
            if lost_response:
                raise EndpointConnectionError(endpoint_url="https://securityagent.invalid")
            return {"agentSpaceId": "space-one"}

        def list_threat_models(self, **request):
            return {"threatModelSummaries": []}

    native = Native()
    async def no_threat_document():
        return None

    adapter = SecurityBindingAdapter(native, identity, source_resources=resources, scope_document=no_threat_document)
    if lost_response:
        with pytest.raises(ConnectionError, match="registration_unconfirmed"):
            await adapter.read(reference, identity, binding=binding)
    result = await adapter.read(reference, identity, binding=binding)
    assert result["state"] == "ready" and result["gaps"] == []
    assert result["readiness"][0]["registration"]["service_role"] == resources["iamRoles"][0]
    assert native.updates == 1


@pytest.mark.asyncio
@pytest.mark.parametrize("case", ["linked", "different_owner", "partial_selection", "foreign_selection"])
async def test_registration_preserves_linked_tampered_and_nonempty_workspaces(case):
    identity = {"account_id": "123456789012", "role_arn": "arn:aws:iam::123456789012:role/Connection",
                "region": "us-east-1", "verified_at": datetime.now(UTC).isoformat()}
    created = datetime(2026, 10, 26, tzinfo=UTC)
    reference = {"record_id": "space-one", "record_revision": created.isoformat()}
    binding = SimpleNamespace(ownership="adp_created", provider_identity=identity, readiness=[], creation_receipt={
        "native_resource_ref": reference, "provider_identity": identity, "operation_id": "original-operation", "intent_hash": "a" * 64})
    space = {"agentSpaceId": "space-one", "createdAt": created, "name": "adp-original-operation", "description": "ADP setup " + "a" * 64}
    if case == "linked":
        binding.ownership = "customer_linked"
    elif case == "different_owner":
        space["description"] = "another setup"
    else:
        space["awsResources"] = {"s3Buckets": ["arn:aws:s3:::existing-source"]}
        if case == "foreign_selection":
            space["awsResources"]["iamRoles"] = ["arn:aws:iam::210987654321:role/Foreign"]

    class Native:
        def batch_get_agent_spaces(self, **request):
            return {"agentSpaces": [deepcopy(space)]}

        def update_agent_space(self, **request):
            raise AssertionError("Existing or unowned selections must never be changed")

    resources = source_resources("tenant-one", "product-one", "project-one", "config-one", "123456789012", "us-east-1")
    result = await SecurityBindingAdapter(Native(), identity, source_resources=resources).read(reference, identity, binding=binding)
    assert result["state"] == "blocked"


def test_resources_separate_product_and_configuration_identity():
    first = source_resources("tenant-one", "product-one", "project-one", "config-one", "123456789012", "us-east-1")
    assert first != source_resources("tenant-one", "product-two", "project-one", "config-one", "123456789012", "us-east-1")
    assert first != source_resources("tenant-one", "product-one", "project-one", "config-two", "123456789012", "us-east-1")
    with pytest.raises(ValueError):
        source_resources("tenant-one", "product-one", "project-one", "config-one", "other-account", "us-east-1")
