"""The SSM activation role is not inferred from the EC2 launch profile."""

import hashlib
import json
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.node_command_plan import validate
from superplane_executor.node_runner import NODEADM_COMMIT
from superplane_executor.plan import Plan
from superplane_executor.provider import Provider, access_principal, require_node_access


TRUST = {
    "Version": "2012-10-17",
    "Statement": [
        {
            "Effect": "Allow",
            "Principal": {"Service": "ssm.amazonaws.com"},
            "Action": "sts:AssumeRole",
        }
    ],
}
ROLE_ARN = "arn:aws:iam::000000000002:role/hybrid-node"
ROLE_ID = "AROA" + "A" * 16


def descriptor():
    return {
        "version": 1,
        "bootstrap_wrapper_sha256": "c" * 64,
        "probe_wrapper_sha256": "d" * 64,
        "runtime_manifest": {
            "version": 1,
            "nodeadm_commit": NODEADM_COMMIT,
            "artifact_sha256": "a" * 64,
            "architecture": "x86_64",
            "kubelet_version": "v1.34.1",
            "containerd_version": "2.2.3",
            "cni": "aws-vpc-cni",
            "cni_version": "v1.20.1",
            "nvidia_driver_version": "580.65.06",
            "nvidia_runtime_version": "1.17.8",
            "device_plugin_image": "sha256:" + "b" * 64,
            "ssm_agent_version": "3.3.3050.0",
        },
        "hybrid": {
            "role_arn": ROLE_ARN,
            "role_id": ROLE_ID,
            "trust_sha256": hashlib.sha256(
                json.dumps(TRUST, sort_keys=True, separators=(",", ":")).encode()
            ).hexdigest(),
        },
    }


def selected(descriptor_value):
    return Plan(
        {
            "version": 4,
            "cluster_arn": "arn:aws:eks:us-west-2:000000000002:cluster/existing",
            "provider_account_id": "000000000002",
            "regions": [{"region": "us-west-2"}, {"region": "us-east-1"}],
        },
        "sp-fixture",
        (),
        node_bootstrap=descriptor_value,
    )


def test_native_role_kept_and_remote_requires_exact_ssm_role():
    approved = validate(descriptor())
    plan = selected(approved)
    profile = {"Roles": [{"Arn": "arn:aws:iam::000000000002:role/native-node"}]}
    iam = SimpleNamespace(
        get_role=Mock(
            return_value={
                "Role": {
                    "RoleName": "hybrid-node",
                    "Arn": ROLE_ARN,
                    "RoleId": ROLE_ID,
                    "AssumeRolePolicyDocument": TRUST,
                }
            }
        )
    )
    assert (
        access_principal(plan, "us-west-2", profile, iam) == profile["Roles"][0]["Arn"]
    )
    iam.get_role.assert_not_called()
    assert access_principal(plan, "us-east-1", profile, iam) == ROLE_ARN
    iam.get_role.assert_called_once_with(RoleName="hybrid-node")
    require_node_access(
        plan, "us-east-1", {"type": "HYBRID_LINUX", "principalArn": ROLE_ARN}, ROLE_ARN
    )
    with pytest.raises(OperationRefused, match="EKS prerequisites"):
        require_node_access(
            plan,
            "us-east-1",
            {"type": "HYBRID_LINUX", "principalArn": profile["Roles"][0]["Arn"]},
            ROLE_ARN,
        )


@pytest.mark.parametrize("difference", ["missing", "account", "id", "trust"])
def test_remote_role_refuses_missing_or_replaced_prerequisites(difference):
    approved = descriptor()
    if difference == "missing":
        del approved["hybrid"]
    elif difference == "account":
        approved["hybrid"]["role_arn"] = ROLE_ARN.replace(
            "000000000002", "000000000003"
        )
    iam_role = {
        "Arn": ROLE_ARN,
        "RoleId": ROLE_ID if difference != "id" else "AROA" + "B" * 16,
        "AssumeRolePolicyDocument": TRUST
        if difference != "trust"
        else {
            **TRUST,
            "Statement": [
                {
                    "Effect": "Allow",
                    "Principal": {"AWS": "*"},
                    "Action": "sts:AssumeRole",
                }
            ],
        },
    }
    iam = SimpleNamespace(get_role=Mock(return_value={"Role": iam_role}))
    with pytest.raises(OperationRefused, match="hybrid activation role"):
        access_principal(selected(approved), "us-east-1", {"Roles": []}, iam)
    if difference in {"missing", "account"}:
        iam.get_role.assert_not_called()


@pytest.mark.parametrize("change", ["role_arn", "role_id", "trust_sha256", "secret"])
def test_descriptor_refuses_unapproved_hybrid_identity_or_material(change):
    approved = descriptor()
    if change == "secret":
        approved["hybrid"]["activation_code"] = "never-stored"
    else:
        approved["hybrid"][change] = "not-an-identity"
    with pytest.raises(ValueError, match="hybrid activation role"):
        validate(approved)


async def test_cloud_preflight_checks_each_regions_exact_access_principal(monkeypatch):
    approved = validate(descriptor())
    plan = selected(approved)
    account = plan.data["provider_account_id"]
    plan.data.update(
        endpoint="https://existing.example.invalid",
        certificate_authority="fixture-public-ca",
        service_cidr="172.20.0.0/16",
    )
    for index, binding in enumerate(plan.data["regions"]):
        binding.update(
            vpc_name=f"vpc-{index}",
            vpc_id=f"vpc-{index + 1:08x}",
            security_group=f"gpu-{index}",
            security_group_id=f"sg-{index + 1:08x}",
            instance_profile=f"profile-{index}",
            subnet_ids=[f"subnet-{index + 1:08x}"],
            image_id=f"ami-{index + 1:08x}",
        )
    profiles = {}
    ec2_clients = {}
    for binding in plan.data["regions"]:
        region = binding["region"]
        profiles[region] = {
            "Arn": f"arn:aws:iam::{account}:instance-profile/{binding['instance_profile']}",
            "Roles": [{"Arn": f"arn:aws:iam::{account}:role/native-{region}"}],
        }
        ec2_clients[region] = SimpleNamespace(
            describe_vpcs=lambda binding=binding, **_: {
                "Vpcs": [{"VpcId": binding["vpc_id"]}]
            },
            describe_security_groups=lambda binding=binding, **_: {
                "SecurityGroups": [{"GroupId": binding["security_group_id"]}]
            },
            describe_subnets=lambda binding=binding, **_: {
                "Subnets": [
                    {
                        "SubnetId": binding["subnet_ids"][0],
                        "VpcId": binding["vpc_id"],
                        "OwnerId": account,
                    }
                ]
            },
            describe_images=lambda binding=binding, **_: {
                "Images": [{"ImageId": binding["image_id"], "State": "available"}]
            },
        )
    iam = SimpleNamespace(
        get_instance_profile=lambda *, InstanceProfileName: {
            "InstanceProfile": next(
                profile
                for profile in profiles.values()
                if profile["Arn"].endswith("/" + InstanceProfileName)
            )
        },
        get_role=lambda **_: {
            "Role": {
                "Arn": ROLE_ARN,
                "RoleId": ROLE_ID,
                "AssumeRolePolicyDocument": TRUST,
            }
        },
    )
    seen = []

    def describe_access_entry(**kwargs):
        seen.append(kwargs)
        return {
            "accessEntry": {
                "principalArn": kwargs["principalArn"],
                "type": "EC2_LINUX"
                if kwargs["principalArn"] == profiles["us-west-2"]["Roles"][0]["Arn"]
                else "HYBRID_LINUX",
            }
        }

    eks = SimpleNamespace(
        describe_cluster=lambda **_: {
            "cluster": {
                "name": "existing",
                "arn": plan.data["cluster_arn"],
                "endpoint": plan.data["endpoint"],
                "status": "ACTIVE",
                "certificateAuthority": {"data": plan.data["certificate_authority"]},
                "kubernetesNetworkConfig": {
                    "serviceIpv4Cidr": plan.data["service_cidr"]
                },
                "resourcesVpcConfig": {"vpcId": plan.data["regions"][0]["vpc_id"]},
            }
        },
        describe_access_entry=describe_access_entry,
    )

    def client(service, *, region_name):
        if service == "sts":
            return SimpleNamespace(get_caller_identity=lambda: {"Account": account})
        if service == "eks" and region_name == "us-west-2":
            return eks
        if service == "iam":
            return iam
        if service == "ec2":
            return ec2_clients[region_name]
        raise AssertionError("unapproved cloud client")

    role = f"arn:aws:iam::{account}:role/provider"
    monkeypatch.setattr(
        Provider,
        "session_for",
        AsyncMock(return_value=(SimpleNamespace(client=client), role)),
    )
    sky = SimpleNamespace(
        identity=AsyncMock(
            return_value={
                "version": 1,
                "provider": "aws",
                "account_id": account,
                "role_arn": role,
                "credential_source": "web_identity",
                "allocation_tags": ["instance", "volume", "network-interface"],
                "regional_binding_guard": 1,
                "capacity_constraints": ["physical_gpu_limit"],
                "spot_guard": 1,
            }
        )
    )
    provider = Provider(sky=sky, workspace=None, domain_pool=None, execution_pool=None)
    plan = Plan(
        plan.data,
        plan.cluster_name,
        plan.steps,
        node_bootstrap=plan.node_bootstrap,
        spot_only=True,
    )
    await provider.cloud(SimpleNamespace(), plan)
    assert seen == [
        {
            "clusterName": "existing",
            "principalArn": profiles["us-west-2"]["Roles"][0]["Arn"],
        },
        {"clusterName": "existing", "principalArn": ROLE_ARN},
    ]
