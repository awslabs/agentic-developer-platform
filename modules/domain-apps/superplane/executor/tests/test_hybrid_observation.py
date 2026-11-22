"""External AWS and Kubernetes fixtures for exact read-only hybrid joining."""

from copy import deepcopy
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import httpx
import pytest
from botocore.session import get_session
from harness_jobs.identity import OperationRefused
from superplane_executor import hybrid_observation
from superplane_executor.hybrid_observation import observe, wait_for_join
from superplane_executor.plan import Plan


ACTIVATION = "12345678-1234-1234-1234-123456789abc"
MANAGED = "mi-0123456789abcdef0"
INSTANCE = "i-0123456789abcdef0"
REGION = "us-east-1"
ACCOUNT = "000000000002"


@pytest.fixture
def fixture():
    plan = Plan(
        {
            "version": 4,
            "cluster_arn": f"arn:aws:eks:us-west-2:{ACCOUNT}:cluster/original",
            "provider_account_id": ACCOUNT,
            "regions": [
                {
                    "region": REGION,
                    "image_id": "ami-12345678",
                    "instance_profile": "worker",
                }
            ],
            "node_count": 1,
            "workload": {"gpu_count": 2},
        },
        "sp-original",
        (),
        node_bootstrap={
            "hybrid": {"role_arn": f"arn:aws:iam::{ACCOUNT}:role/hybrid"},
            "runtime_manifest": {"ssm_agent_version": "3.3.3050.0"},
        },
    )
    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id="org",
                workspace_id="workspace",
                operation_id="operation",
                runtime_deadline=datetime.now(UTC) + timedelta(minutes=10),
            )
        ),
        request=SimpleNamespace(
            action="provision", parameters={"allocation_id": "allocation"}
        ),
    )
    instance = {
        "InstanceId": INSTANCE,
        "SuperplaneRegion": REGION,
        "State": {"Name": "running"},
        "ImageId": "ami-12345678",
        "Placement": {"AvailabilityZone": "us-east-1a"},
        "PrivateIpAddress": "10.0.0.10",
        "IamInstanceProfile": {
            "Arn": f"arn:aws:iam::{ACCOUNT}:instance-profile/worker"
        },
        "Tags": [
            {"Key": "ray-cluster-name", "Value": plan.cloud_cluster_name},
            {"Key": "superplane-org", "Value": "org"},
            {"Key": "superplane-workspace", "Value": "workspace"},
        ],
    }
    tags = [
        {"Key": name, "Value": value}
        for name, value in {
            "superplane-org": "org",
            "superplane-workspace": "workspace",
            "superplane-operation": "operation",
            "superplane-allocation": "allocation",
            "superplane-instance": INSTANCE,
        }.items()
    ]
    ssm = SimpleNamespace(
        describe_activations=Mock(
            return_value={
                "ActivationList": [
                    {
                        "ActivationId": ACTIVATION,
                        "IamRole": "hybrid",
                        "RegistrationLimit": 1,
                        "RegistrationsCount": 1,
                        "ExpirationDate": operation.grant.lease.runtime_deadline,
                        "Expired": True,
                        "Tags": tags,
                    }
                ]
            }
        ),
        describe_instance_information=Mock(
            return_value={
                "InstanceInformationList": [
                    {
                        "InstanceId": MANAGED,
                        "ActivationId": ACTIVATION,
                        "ResourceType": "ManagedInstance",
                        "AgentVersion": "3.3.3050.0",
                        "PingStatus": "Online",
                        "PlatformType": "Linux",
                    }
                ]
            }
        ),
    )
    node = {
        "metadata": {
            "name": MANAGED,
            "uid": "node-uid",
            "labels": {
                "eks.amazonaws.com/compute-type": "hybrid",
                "superplane.ai/capacity": "sp-original",
                "superplane.ai/workspace": "workspace",
                "topology.kubernetes.io/region": REGION,
                "topology.kubernetes.io/zone": "us-east-1a",
            },
        },
        "spec": {"providerID": "eks-hybrid:///us-west-2/original/" + MANAGED},
        "status": {
            "conditions": [{"type": "Ready", "status": "True"}],
            "allocatable": {"nvidia.com/gpu": "2"},
            "addresses": [{"type": "InternalIP", "address": "10.0.0.10"}],
        },
    }
    session = SimpleNamespace(client=Mock(return_value=ssm))
    connection = SimpleNamespace(
        fetch=AsyncMock(
            return_value=[
                {
                    "provider_reference": plan.resource_reference(
                        "instance", INSTANCE, REGION
                    )
                }
            ]
        )
    )

    @asynccontextmanager
    async def acquire():
        yield connection

    provider = SimpleNamespace(
        session_for=AsyncMock(return_value=(session, "original-role")),
        execution_pool=SimpleNamespace(acquire=acquire),
        workspace=SimpleNamespace(
            request=AsyncMock(return_value=httpx.Response(200, json=node))
        ),
    )
    return SimpleNamespace(
        provider=provider,
        connection=connection,
        ssm=ssm,
        node=node,
        instance=instance,
        plan=plan,
        operation=operation,
        target={"cluster_arn": plan.data["cluster_arn"]},
        authorize=AsyncMock(),
    )


async def check(fixture):
    if fixture.provider.workspace.request.return_value.status_code == 200:
        fixture.provider.workspace.request.return_value = httpx.Response(
            200, json=fixture.node
        )
    return await observe(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        fixture.instance,
        ACTIVATION,
        fixture.authorize,
    )


@pytest.mark.parametrize("target", ["us-east-1/original", "us-west-2/other", ""])
async def test_hybrid_provider_id_requires_original_eks_target(fixture, target):
    fixture.node["spec"]["providerID"] = (
        "eks-hybrid:///" + (target + "/" if target else "") + MANAGED
    )
    with pytest.raises(OperationRefused, match="identity or routable address differs"):
        await check(fixture)


async def test_exact_hybrid_activation_ssm_node_and_gpu(fixture):
    assert await check(fixture) == (MANAGED, "node-uid", "10.0.0.10")
    fixture.provider.session_for.assert_awaited_once_with(
        fixture.operation, fixture.plan
    )
    assert fixture.connection.fetch.await_args.args[1:] == (
        "org",
        "workspace",
        "allocation",
        "operation",
    )
    client_call = fixture.provider.session_for.return_value[0].client.call_args
    assert client_call.args == ("ssm",)
    assert client_call.kwargs["region_name"] == "us-west-2"
    assert client_call.kwargs["config"].retries == {"total_max_attempts": 1}
    fixture.ssm.describe_activations.assert_called_once_with(
        Filters=[{"FilterKey": "ActivationIds", "FilterValues": [ACTIVATION]}],
        MaxResults=5,
    )
    fixture.ssm.describe_instance_information.assert_called_once_with(
        Filters=[{"Key": "ActivationIds", "Values": [ACTIVATION]}], MaxResults=5
    )
    fixture.provider.workspace.request.assert_awaited_once_with(
        fixture.operation, fixture.target, "GET", "/api/v1/nodes/" + MANAGED
    )
    assert fixture.authorize.await_count >= 6


@pytest.mark.parametrize(
    "change",
    [
        "wrong-region",
        "unapproved-region",
        "wrong-target",
        "missing-hybrid",
        "wrong-image",
        "wrong-profile",
        "wrong-instance-tags",
        "missing-launch-receipt",
        "other-launch-receipt",
        "duplicate-launch-receipt",
        "expired",
        "wrong-activation-tag",
        "wrong-activation-role",
        "unbounded-activation",
        "activation-overspend",
        "activation-expiry",
        "multiple-activations",
        "wrong-ssm-activation",
        "wrong-agent-version",
        "duplicate-managed",
        "paged-managed",
        "wrong-node-name",
        "wrong-node-provider",
        "missing-node-provider",
        "wrong-node-address",
        "deleted-node",
    ],
)
async def test_hybrid_identity_change_refuses_without_guessing(fixture, change):
    selected = fixture
    activation = selected.ssm.describe_activations.return_value["ActivationList"][0]
    if change == "wrong-region":
        selected.instance["SuperplaneRegion"] = "eu-west-1"
    elif change == "unapproved-region":
        selected.instance["SuperplaneRegion"] = "us-west-1"
    elif change == "wrong-target":
        selected.target["cluster_arn"] = (
            "arn:aws:eks:us-west-2:000000000003:cluster/other"
        )
    elif change == "missing-hybrid":
        selected.plan = Plan(selected.plan.data, selected.plan.cluster_name, ())
    elif change == "wrong-image":
        selected.instance["ImageId"] = "ami-87654321"
    elif change == "wrong-profile":
        selected.instance["IamInstanceProfile"]["Arn"] = (
            f"arn:aws:iam::{ACCOUNT}:instance-profile/other"
        )
    elif change == "wrong-instance-tags":
        selected.instance["Tags"][1]["Value"] = "another-org"
    elif change == "missing-launch-receipt":
        selected.connection.fetch.return_value = []
    elif change == "other-launch-receipt":
        selected.connection.fetch.return_value = [
            {
                "provider_reference": selected.plan.resource_reference(
                    "instance", "i-aaaaaaaaaaaaaaaaa", REGION
                )
            }
        ]
    elif change == "duplicate-launch-receipt":
        selected.connection.fetch.return_value *= 2
    elif change == "expired":
        selected.operation.grant.lease.runtime_deadline = datetime.now(UTC) - timedelta(
            seconds=1
        )
    elif change == "wrong-activation-tag":
        activation["Tags"][0]["Value"] = "another-org"
    elif change == "wrong-activation-role":
        activation["IamRole"] = "wrong-role"
    elif change == "unbounded-activation":
        activation["RegistrationLimit"] = 2
    elif change == "activation-overspend":
        activation["RegistrationsCount"] = 2
    elif change == "activation-expiry":
        activation["ExpirationDate"] += timedelta(seconds=1)
    elif change == "multiple-activations":
        entries = selected.ssm.describe_activations.return_value["ActivationList"]
        entries.append(deepcopy(entries[0]))
    elif change == "wrong-ssm-activation":
        selected.ssm.describe_instance_information.return_value[
            "InstanceInformationList"
        ][0]["ActivationId"] = "another-activation"
    elif change == "wrong-agent-version":
        selected.ssm.describe_instance_information.return_value[
            "InstanceInformationList"
        ][0]["AgentVersion"] = "3.3.3050.1"
    elif change == "duplicate-managed":
        info = selected.ssm.describe_instance_information.return_value
        info["InstanceInformationList"].append(
            deepcopy(info["InstanceInformationList"][0])
        )
    elif change == "paged-managed":
        selected.ssm.describe_instance_information.return_value["NextToken"] = "more"
    elif change == "wrong-node-name":
        selected.node["metadata"]["name"] = "mi-aaaaaaaaaaaaaaaaa"
    elif change == "wrong-node-provider":
        selected.node["spec"]["providerID"] = "aws:///us-east-1a/" + INSTANCE
    elif change == "missing-node-provider":
        selected.node["spec"].pop("providerID")
    elif change == "wrong-node-address":
        selected.node["status"]["addresses"][0]["address"] = "10.0.0.11"
    elif change == "deleted-node":
        selected.node["metadata"]["deletionTimestamp"] = "2026-01-01T00:00:00Z"
    with pytest.raises(OperationRefused):
        await check(selected)


@pytest.mark.parametrize(
    "change", ["no-ssm", "offline", "no-node", "not-ready", "insufficient-gpu"]
)
async def test_hybrid_not_joined_does_not_claim_ready(fixture, change):
    selected = fixture
    if change == "no-ssm":
        selected.ssm.describe_instance_information.return_value[
            "InstanceInformationList"
        ] = []
    elif change == "offline":
        selected.ssm.describe_instance_information.return_value[
            "InstanceInformationList"
        ][0]["PingStatus"] = "Offline"
    elif change == "no-node":
        selected.provider.workspace.request.return_value = httpx.Response(404)
    elif change == "not-ready":
        selected.node["status"]["conditions"][0]["status"] = "False"
    elif change == "insufficient-gpu":
        selected.node["status"]["allocatable"]["nvidia.com/gpu"] = "1"
    assert await check(selected) is None


def test_ssm_fixture_uses_supported_activation_read_not_resource_tag_api():
    service = get_session().get_service_model("ssm")
    read = service.operation_model("DescribeActivations")
    filters = read.input_shape.members["Filters"].member.members["FilterKey"].enum
    assert "ActivationIds" in filters
    assert "Tags" in read.output_shape.members["ActivationList"].member.members
    resource_types = (
        service.operation_model("ListTagsForResource")
        .input_shape.members["ResourceType"]
        .enum
    )
    assert "Activation" not in resource_types


async def test_expiry_during_node_read_refuses_ready_claim(fixture):
    async def expire(*args, **kwargs):
        fixture.operation.grant.lease.runtime_deadline = datetime.now(UTC) - timedelta(
            seconds=1
        )
        return httpx.Response(200, json=fixture.node)

    fixture.provider.workspace.request.side_effect = expire
    with pytest.raises(OperationRefused, match="deadline exhausted"):
        await check(fixture)


async def test_join_waits_for_original_ssm_registration_and_exact_gpu_node(
    fixture, monkeypatch
):
    records = fixture.ssm.describe_instance_information.return_value
    success = deepcopy(records)
    fixture.ssm.describe_instance_information.side_effect = [
        {"InstanceInformationList": []},
        success,
        success,
    ]
    first_node = httpx.Response(404)
    ready_node = httpx.Response(200, json=fixture.node)
    fixture.provider.workspace.request.side_effect = [first_node, ready_node]
    sleeps = []

    async def sleep(seconds):
        sleeps.append(seconds)

    monkeypatch.setattr(hybrid_observation.asyncio, "sleep", sleep)
    result = await wait_for_join(
        fixture.provider,
        fixture.operation,
        fixture.target,
        fixture.plan,
        fixture.instance,
        ACTIVATION,
        fixture.authorize,
    )
    assert result == (MANAGED, "node-uid", "10.0.0.10")
    assert fixture.ssm.describe_instance_information.call_count == 3
    assert fixture.provider.workspace.request.await_count == 2
    assert sleeps == [2, 2]


async def test_join_respects_original_command_observation_deadline(fixture):
    with pytest.raises(OperationRefused, match="join deadline"):
        await wait_for_join(
            fixture.provider,
            fixture.operation,
            fixture.target,
            fixture.plan,
            fixture.instance,
            ACTIVATION,
            fixture.authorize,
            deadline=datetime.now(UTC) - timedelta(seconds=1),
        )
    fixture.ssm.describe_activations.assert_not_called()


async def test_join_timeout_never_returns_stale_success(fixture, monkeypatch):
    async def sleep(_seconds):
        fixture.operation.grant.lease.runtime_deadline = datetime.now(UTC) - timedelta(
            seconds=1
        )

    monkeypatch.setattr(hybrid_observation.asyncio, "sleep", sleep)
    fixture.ssm.describe_instance_information.return_value[
        "InstanceInformationList"
    ] = []
    with pytest.raises(OperationRefused, match="join deadline exhausted"):
        await wait_for_join(
            fixture.provider,
            fixture.operation,
            fixture.target,
            fixture.plan,
            fixture.instance,
            ACTIVATION,
            fixture.authorize,
        )
    fixture.provider.workspace.request.assert_not_awaited()
