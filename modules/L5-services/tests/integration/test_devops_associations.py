"""Offline native association recovery with scoped Product and provider fakes."""

from copy import deepcopy

import pytest
from botocore.session import Session

from l5_services.adapters.devops.integrations import (
    IntegrationAccessDenied, IntegrationAdapter, NativeIntegrationAssociation,
)
from test_devops_integrations import CloudWatch, GitHub, Product, fixture


class Native:
    def __init__(self, selection, *, registered=False):
        self.registrations = []
        self.associations = []
        self.association_creates = 0
        self.disassociations = 0
        self.lose_association_ack = False
        self.selection = selection
        if registered:
            self.registrations.append({"registrationId": "native-service-example",
                                       "kind": selection["kind"], "connectionId": selection["connection_ref"]["record_id"],
                                       "status": "valid"})

    def list_registrations(self, *, kind, connectionId, **kwargs):
        return {"registrations": deepcopy(self.registrations)}

    def get_registration(self, *, registrationId):
        return {"registration": deepcopy(next(item for item in self.registrations
                                               if item["registrationId"] == registrationId))}

    def list_associations(self, *, agentSpaceId, **kwargs):
        return {"associations": deepcopy([item for item in self.associations
                                          if item["agentSpaceId"] == agentSpaceId])}

    def associate_service(self, *, agentSpaceId, serviceId, configuration):
        self.association_creates += 1
        association = {"associationId": f"native-association-{self.association_creates}", "agentSpaceId": agentSpaceId,
                       "serviceId": serviceId, "configuration": deepcopy(configuration), "status": "valid"}
        self.associations.append(association)
        if self.lose_association_ack:
            self.lose_association_ack = False
            raise ConnectionError("response lost after native association")
        return {"association": deepcopy(association)}

    def get_association(self, *, agentSpaceId, associationId):
        return {"association": deepcopy(next(item for item in self.associations
                                               if item["associationId"] == associationId))}

    def disassociate_service(self, *, agentSpaceId, associationId):
        self.disassociations += 1
        self.associations = [item for item in self.associations if item["associationId"] != associationId]


def setup(kind="github", *, registered=False):
    fixtures = {"alpha": fixture("alpha", "901", "181", "feature-ref",
                                  "arn:aws:logs:region-a:111111111111:log-group:alpha")}
    integrations = fixtures["alpha"][0]
    selected = integrations[0 if kind == "github" else 1]
    native = Native(selected, registered=registered)
    adapter = IntegrationAdapter(Product(fixtures), GitHub(), CloudWatch())
    return fixtures, selected, native, adapter


@pytest.mark.asyncio
async def test_association_reconciles_after_lost_ack_without_duplicate():
    _, selected, native, adapter = setup(registered=True)
    native.lose_association_ack = True
    with pytest.raises(IntegrationAccessDenied, match="association_outcome_unknown"):
        await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                "space-example", "operation-example", native)
    receipts = await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                       "space-example", "operation-example", native, reconcile_only=True)
    assert receipts[0]["status"] == "ready"
    assert receipts[0]["registration_id"] == "native-service-example"
    assert receipts[0]["registration_id"] != selected["connection_ref"]["record_id"]
    assert len(native.registrations) == native.association_creates == 1
    assert NativeIntegrationAssociation(native).cleanup(receipts[0]) == "preserved"
    assert native.disassociations == 0


@pytest.mark.asyncio
async def test_association_denies_revoked_source_before_native_effect():
    fixtures, selected, native, adapter = setup(registered=True)
    await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                            "space-example", "operation-example", native)
    fixtures["alpha"][1]["items"][0]["resources"] = []
    with pytest.raises(IntegrationAccessDenied, match="repository_not_authorized"):
        await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                "space-example", "operation-example", native, reconcile_only=True)
    with pytest.raises(IntegrationAccessDenied):
        await adapter.read("tenant-example", "product", "alpha", [selected])
    assert native.association_creates == 1


@pytest.mark.asyncio
async def test_cleanup_preserves_shared_registration_and_adopted_association():
    _, selected, native, adapter = setup(registered=True)
    first = (await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                     "space-example", "operation-example", native))[0]
    assert first["registration_ownership"] == "shared"
    assert first["association_ownership"] == "adp_created"
    adopted = (await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                       "space-example", "operation-example", native))[0]
    assert adopted["association_ownership"] == "shared"
    assert NativeIntegrationAssociation(native).cleanup(adopted) == "preserved"
    assert len(native.associations) == 1 and len(native.registrations) == 1
    assert NativeIntegrationAssociation(native).cleanup(first) == "association_removed_registration_preserved"
    assert native.associations == [] and len(native.registrations) == 1


@pytest.mark.asyncio
async def test_native_registration_requires_consent_even_when_creation_requested():
    _, selected, native, adapter = setup()
    with pytest.raises(IntegrationAccessDenied, match="native_registration_requires_consent"):
        await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                "space-example", "operation-example", native, allow_registration_create=True)
    assert native.registrations == native.associations == []
    cloudwatch = setup("cloudwatch", registered=True)[1]
    with pytest.raises(IntegrationAccessDenied, match="unsupported_native_registration_kind"):
        NativeIntegrationAssociation(native).reconcile("space-example", cloudwatch, "operation-example")


@pytest.mark.asyncio
async def test_provider_revocation_denies_read_before_reassociation():
    _, selected, native, adapter = setup(registered=True)
    await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                            "space-example", "operation-example", native)

    async def revoked_repository(*args):
        return {"repository_id": "901", "revision": "commit-alpha", "content_readable": False}

    adapter.github.read_repository = revoked_repository
    with pytest.raises(IntegrationAccessDenied, match="repository_readback_mismatch"):
        await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                "space-example", "operation-example", native, reconcile_only=True)
    assert native.association_creates == 1


@pytest.mark.asyncio
async def test_shared_native_registration_is_reused_across_project_scopes():
    _, selected, native, adapter = setup(registered=True)
    first = (await adapter.reconcile("tenant-example", "product", "alpha", [selected],
                                     "space-alpha", "operation-alpha", native))[0]
    second_selection = deepcopy(selected)
    second_selection["connection_ref"]["project_id"] = "beta"
    for reference in [*second_selection["repository_refs"], *second_selection["workflow_refs"]]:
        reference["project_id"] = "beta"
    second = NativeIntegrationAssociation(native).reconcile("space-beta", second_selection, "operation-beta")
    assert first["registration_id"] == second["registration_id"] == "native-service-example"
    assert first["configuration"] != second["configuration"]
    assert len(native.registrations) == 1 and native.association_creates == 2
    NativeIntegrationAssociation(native).cleanup(second)
    assert len(native.registrations) == len(native.associations) == 1
    assert native.associations[0]["agentSpaceId"] == "space-alpha"


def test_native_sdk_requires_existing_github_service_and_aws_uses_a_different_association():
    model = Session().get_service_model("devops-agent")
    register = model.operation_model("RegisterService").input_shape.members["service"]
    assert "github" not in register.metadata["enum"]
    assert "cloudwatch" not in register.metadata["enum"]
    supported = model.operation_model("ListServices").input_shape.members["filterServiceType"].metadata["enum"]
    assert "github" in supported and "cloudwatch" not in supported
    configuration = model.operation_model("AssociateService").input_shape.members["configuration"]
    assert {"github", "aws"} <= set(configuration.members)
    assert "connection_ref" not in configuration.members
