"""Retirement carries live EKS versions and preserves positive cluster absence."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

from workspace_provisioning import retirement_target as module
from workspace_provisioning.runtime_config import LifecycleRefused


@pytest.fixture
def observed(monkeypatch):
    outputs = {
        "cluster_name": "workspace",
        "cluster_arn": "arn:aws:eks:us-east-2:123456789012:cluster/workspace",
        "cluster_endpoint": "https://workspace.eks.amazonaws.com",
        "cluster_certificate_authority_data": "original-ca",
        "cluster_version": "1.31",
    }
    cluster = {
        "name": outputs["cluster_name"],
        "arn": outputs["cluster_arn"],
        "endpoint": outputs["cluster_endpoint"],
        "certificateAuthority": {"data": outputs["cluster_certificate_authority_data"]},
        "status": "ACTIVE",
        "accessConfig": {"authenticationMode": "API"},
        "version": "1.35",
    }
    reads, fences = [], []

    def describe_cluster(**kwargs):
        reads.append(kwargs)
        return {"cluster": cluster}

    eks = SimpleNamespace(describe_cluster=describe_cluster)

    def client(service, *, region_name):
        assert service == "eks" and region_name == "us-east-2"
        return eks

    session = SimpleNamespace(client=client, _superplane_role_arn="original-role")
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(org_id="org", workspace_id="workspace")
        ),
        request=SimpleNamespace(parameters={"lifecycle_request": "{}"}),
    )
    monkeypatch.setattr(
        module, "read_artifact", AsyncMock(return_value={"id": "original-apply"})
    )
    monkeypatch.setattr(
        module,
        "from_mapping",
        lambda _: SimpleNamespace(target_account_id="123456789012", region="us-east-2"),
    )
    monkeypatch.setattr(module, "verify_managed_access_artifact", lambda *args: outputs)
    monkeypatch.setattr(
        module,
        "canonical_role_identity",
        lambda *args, **kwargs: SimpleNamespace(
            account_id="123456789012", principal_arn="original-role"
        ),
    )

    async def resolve():
        return await module.retirement_target(
            operation,
            SimpleNamespace(domain_connect=None),
            SimpleNamespace(bootstrap_artifact_id="original-apply"),
            session,
            lambda: fences.append("current"),
        )

    return SimpleNamespace(
        resolve=resolve,
        eks=eks,
        cluster=cluster,
        reads=reads,
        fences=fences,
        outputs=outputs,
    )


@pytest.mark.asyncio
async def test_retirement_uses_current_eks_version_not_old_apply_output(observed):
    target, outputs = await observed.resolve()
    assert target.version == "1.35"
    assert outputs["cluster_version"] == "1.31"
    assert observed.reads == [{"name": "workspace"}]
    assert observed.fences == ["current", "current"]


@pytest.mark.asyncio
async def test_cluster_already_absent_remains_observable_without_kubectl(observed):
    class Absent(Exception):
        response = {"Error": {"Code": "ResourceNotFoundException"}}

    def absent(**kwargs):
        observed.reads.append(kwargs)
        raise Absent()

    observed.eks.describe_cluster = absent
    target, outputs = await observed.resolve()
    assert target.cluster_arn == outputs["cluster_arn"]
    assert target.version == ""
    assert observed.reads == [{"name": "workspace"}]


@pytest.mark.asyncio
@pytest.mark.parametrize("code", ["AccessDeniedException", "ThrottlingException"])
async def test_unanswered_cluster_observation_is_never_treated_as_absence(
    observed, code
):
    class Unavailable(Exception):
        response = {"Error": {"Code": code}}

    def unavailable(**kwargs):
        raise Unavailable()

    observed.eks.describe_cluster = unavailable
    with pytest.raises(Unavailable):
        await observed.resolve()


@pytest.mark.asyncio
async def test_new_version_does_not_relax_original_cluster_identity(observed):
    observed.cluster["certificateAuthority"]["data"] = "replacement-ca"
    with pytest.raises(LifecycleRefused, match="recorded identity"):
        await observed.resolve()
