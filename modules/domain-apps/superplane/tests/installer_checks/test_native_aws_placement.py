"""Native placement verifies actual Sky choices without a regional allowlist."""

import copy
import sys
from types import ModuleType, SimpleNamespace as NS
from unittest.mock import Mock

import pytest

from installation import skypilot_runtime as runtime

ACCOUNT = "000000000002"
IMAGE = "ami-0123456789abcdef0"
SUBNET = "subnet-0123456789abcdef0"
GROUP = "sg-0123456789abcdef0"
VPC = "vpc-0123456789abcdef0"


@pytest.fixture
def native(monkeypatch):
    aws = NS(_get_default_ami=Mock(return_value=IMAGE))
    clouds = ModuleType("sky.clouds")
    clouds.AWS = aws
    monkeypatch.setitem(sys.modules, "sky.clouds", clouds)
    aws_provision = ModuleType("sky.provision.aws")
    aws_provision.adp_fallback_cleanup = NS(NATIVE_SECURITY_GROUPS=True)
    monkeypatch.setitem(sys.modules, "sky.provision.aws", aws_provision)
    monkeypatch.setattr(runtime, "selected_account", lambda client: ACCOUNT)
    client = Mock()
    client.meta.region_name = "ap-southeast-2"
    client.describe_images.return_value = {
        "Images": [
            {
                "ImageId": IMAGE,
                "State": "available",
                "Public": True,
                "Architecture": "x86_64",
                "RootDeviceType": "ebs",
            }
        ]
    }
    client.describe_subnets.return_value = {
        "Subnets": [
            {
                "SubnetId": SUBNET,
                "VpcId": VPC,
                "OwnerId": ACCOUNT,
            }
        ]
    }
    client.describe_security_groups.return_value = {
        "SecurityGroups": [
            {
                "GroupId": GROUP,
                "VpcId": VPC,
                "OwnerId": ACCOUNT,
                "Tags": [{"Key": "skypilot", "Value": "true"}],
            }
        ]
    }
    client.describe_vpcs.return_value = {"Vpcs": [{"VpcId": VPC, "IsDefault": True}]}
    labels = {
        "superplane-placement": "native-aws-v1",
        "superplane-account": ACCOUNT,
        "superplane-profile": "example-shared-node",
        "superplane-disk-gb": "100",
        "superplane-node-count": "1",
        "superplane-max-gpus-per-node": "1",
        "superplane-spot-only": "true",
    }
    parameters = {
        "ImageId": IMAGE,
        "InstanceMarketOptions": {"MarketType": "spot"},
        "InstanceType": "g4dn.xlarge",
        "MinCount": 1,
        "MaxCount": 1,
        "SubnetId": SUBNET,
        "SecurityGroupIds": [GROUP],
        "IamInstanceProfile": {"Name": "example-shared-node"},
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [{"Key": k, "Value": v} for k, v in labels.items()],
            }
        ],
        "BlockDeviceMappings": [
            {"DeviceName": "/dev/sda1", "Ebs": {"VolumeSize": 100, "Encrypted": True}}
        ],
    }
    return client, parameters, aws


def test_native_selection_in_any_region_keeps_original_request_unchanged(native):
    client, parameters, aws = native
    original = copy.deepcopy(parameters)
    runtime.verify_native_placement(client, parameters)
    assert parameters == original
    aws._get_default_ami.assert_called_once_with("ap-southeast-2", "g4dn.xlarge")


@pytest.mark.parametrize(
    "fault",
    [
        "image",
        "unavailable",
        "private_image",
        "arm",
        "nondefault_vpc",
        "subnet_owner",
        "security_owner",
        "security_vpc",
        "untagged_sg",
        "profile",
        "node_count",
        "disk",
        "unencrypted",
        "launch_template",
        "fixed_region",
        "missing_limit",
        "unknown_mode",
        "missing_cleanup",
    ],
)
def test_dynamic_selection_retains_binding_and_limit_checks(native, fault):
    client, parameters, aws = native
    tags = parameters["TagSpecifications"][0]["Tags"]
    if fault == "image":
        aws._get_default_ami.return_value = "ami-00000000000000000"
    elif fault in {"unavailable", "private_image", "arm"}:
        key, value = {
            "unavailable": ("State", "pending"),
            "private_image": ("Public", False),
            "arm": ("Architecture", "arm64"),
        }[fault]
        client.describe_images.return_value["Images"][0][key] = value
    elif fault == "nondefault_vpc":
        client.describe_vpcs.return_value["Vpcs"][0]["IsDefault"] = False
    elif fault == "subnet_owner":
        client.describe_subnets.return_value["Subnets"][0]["OwnerId"] = "000000000003"
    elif fault in {"security_owner", "security_vpc", "untagged_sg"}:
        key, value = {
            "security_owner": ("OwnerId", "000000000003"),
            "security_vpc": ("VpcId", "vpc-00000000000000000"),
            "untagged_sg": ("Tags", []),
        }[fault]
        client.describe_security_groups.return_value["SecurityGroups"][0][key] = value
    elif fault == "profile":
        parameters["IamInstanceProfile"] = {"Name": "another-node-role"}
    elif fault == "node_count":
        parameters["MaxCount"] = 2
    elif fault in {"disk", "unencrypted"}:
        key, value = ("VolumeSize", 101) if fault == "disk" else ("Encrypted", False)
        parameters["BlockDeviceMappings"][0]["Ebs"][key] = value
    elif fault == "launch_template":
        parameters["LaunchTemplate"] = {"LaunchTemplateId": "lt-example"}
    elif fault == "fixed_region":
        tags.append({"Key": "superplane-region", "Value": "us-east-1"})
    elif fault == "missing_limit":
        tags[:] = [tag for tag in tags if tag["Key"] != "superplane-node-count"]
    elif fault == "unknown_mode":
        tags[0]["Value"] = "native-unchecked"
    elif fault == "missing_cleanup":
        sys.modules[
            "sky.provision.aws"
        ].adp_fallback_cleanup.NATIVE_SECURITY_GROUPS = False
    with pytest.raises(ValueError):
        runtime.verify_native_placement(client, parameters)


def test_old_requests_do_not_enter_native_placement(native):
    client, parameters, aws = native
    parameters["TagSpecifications"][0]["Tags"] = []
    runtime.verify_native_placement(client, parameters)
    aws._get_default_ami.assert_not_called()
    client.describe_images.assert_not_called()


@pytest.mark.parametrize("spot", [True, False])
def test_native_purchase_mode_requires_exact_market(native, spot):
    client, parameters, _ = native
    for tag in parameters["TagSpecifications"][0]["Tags"]:
        if tag["Key"] == "superplane-spot-only":
            tag["Value"] = str(spot).lower()
    if not spot:
        parameters.pop("InstanceMarketOptions")
    runtime.verify_native_placement(client, parameters)
    if spot:
        parameters.pop("InstanceMarketOptions")
    else:
        parameters["InstanceMarketOptions"] = {"MarketType": "spot"}
    with pytest.raises(ValueError):
        runtime.verify_native_placement(client, parameters)


def test_on_demand_cannot_bypass_native_mode_or_launch_template(native):
    _, parameters, _ = native
    parameters.pop("InstanceMarketOptions")
    tags = parameters["TagSpecifications"][0]["Tags"]
    for tag in tags:
        if tag["Key"] == "superplane-spot-only":
            tag["Value"] = "false"
    parameters["LaunchTemplate"] = {"LaunchTemplateId": "lt-example"}
    with pytest.raises(ValueError):
        runtime.verify_spot_only(parameters)
    parameters.pop("LaunchTemplate")
    tags[:] = [tag for tag in tags if tag["Key"] != "superplane-placement"]
    with pytest.raises(ValueError):
        runtime.verify_spot_only(parameters)
