"""Stock EKS images need rsync before SkyPilot's first SSH file transfer."""

import copy
from types import SimpleNamespace
from unittest.mock import Mock

import pytest
import yaml

from installation.skypilot_runtime import (
    NATIVE_RSYNC_BOOTCMD,
    prepare_native_file_transfer,
)


@pytest.fixture
def launch():
    cloud = {
        "users": [
            {
                "name": "ubuntu",
                "shell": "/bin/bash",
                "sudo": "ALL=(ALL) NOPASSWD:ALL",
                "ssh_authorized_keys": ["ssh-ed25519 public-test-key"],
            }
        ],
        "bootcmd": ["systemctl daemon-reload"],
        "write_files": [{"path": "/etc/example", "content": "preserved"}],
    }
    parameters = {
        "ImageId": "ami-0123456789abcdef0",
        "UserData": "#cloud-config\n" + yaml.safe_dump(cloud),
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "superplane-spot-only", "Value": "true"},
                    {
                        "Key": "superplane-approved-regions",
                        "Value": '[["us-east-1","ami-0123456789abcdef0"]]',
                    },
                ],
            }
        ],
    }
    image = {
        "ImageId": parameters["ImageId"],
        "OwnerId": "602401143452",
        "Name": "amazon-eks-node-al2023-x86_64-nvidia-1.33-v20261119",
        "Architecture": "x86_64",
        "State": "available",
    }
    client = SimpleNamespace(describe_images=Mock(return_value={"Images": [image]}))
    return client, parameters, cloud, image


def test_native_preparation_preserves_ssh_identity_and_runs_before_existing_boot_commands(
    launch,
):
    client, parameters, cloud, _ = launch
    before = copy.deepcopy(parameters)
    prepare_native_file_transfer(client, parameters)
    after = yaml.safe_load(parameters["UserData"])
    assert after == {**cloud, "bootcmd": [NATIVE_RSYNC_BOOTCMD, *cloud["bootcmd"]]}
    assert {k: v for k, v in parameters.items() if k != "UserData"} == {
        k: v for k, v in before.items() if k != "UserData"
    }
    client.describe_images.assert_called_once_with(ImageIds=[parameters["ImageId"]])
    first = parameters["UserData"]
    prepare_native_file_transfer(client, parameters)
    assert parameters["UserData"] == first


@pytest.mark.parametrize(
    "change", ["legacy", "on-demand", "custom-owner", "custom-image"]
)
def test_no_bootstrap_changes_for_legacy_or_prepared_images(launch, change):
    client, parameters, _, image = launch
    if change == "legacy":
        parameters["TagSpecifications"] = []
    elif change == "on-demand":
        parameters["TagSpecifications"][0]["Tags"] = parameters["TagSpecifications"][0][
            "Tags"
        ][1:]
    elif change == "custom-owner":
        image["OwnerId"] = "123456789012"
    else:
        image["Name"] = "custom-prepared-image"
    before = copy.deepcopy(parameters)
    prepare_native_file_transfer(client, parameters)
    assert parameters == before
    if change in {"legacy", "on-demand"}:
        client.describe_images.assert_not_called()


@pytest.mark.parametrize(
    "fault",
    [
        "image-id",
        "missing-image",
        "pending",
        "shell-userdata",
        "invalid-yaml",
        "missing-user",
        "unexpected-user",
        "bootcmd-type",
        "oversize",
    ],
)
def test_native_preparation_refuses_ambiguous_images_and_bootstrap_shapes(
    launch, fault
):
    client, parameters, cloud, image = launch
    if fault == "image-id":
        image["ImageId"] = "ami-11111111111111111"
    elif fault == "missing-image":
        client.describe_images.return_value = {"Images": []}
    elif fault == "pending":
        image["State"] = "pending"
    elif fault == "shell-userdata":
        parameters["UserData"] = "#!/bin/bash\necho test"
    elif fault == "invalid-yaml":
        parameters["UserData"] = "#cloud-config\nusers: ["
    elif fault == "oversize":
        parameters["UserData"] += "#" * 16384
    else:
        if fault == "missing-user":
            cloud.pop("users")
        elif fault == "unexpected-user":
            cloud["users"][0]["name"] = "root"
        else:
            cloud["bootcmd"] = "arbitrary"
        parameters["UserData"] = "#cloud-config\n" + yaml.safe_dump(cloud)
    before = copy.deepcopy(parameters)
    with pytest.raises(ValueError):
        prepare_native_file_transfer(client, parameters)
    assert parameters == before
