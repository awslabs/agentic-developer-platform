"""The pinned backend makes detached AWS resources discoverable from creation."""

import copy
import json
from types import SimpleNamespace

import boto3
import pytest
from botocore.client import BaseClient
from botocore.stub import Stubber

from installation.skypilot_runtime import (
    install,
    prepare_instances,
    verify_region_binding,
    verify_spot_only,
)


def parameters():
    return {
        "ImageId": "ami-0123456789abcdef0",
        "InstanceType": "g5.xlarge",
        "MinCount": 1,
        "MaxCount": 1,
        "TagSpecifications": [
            {
                "ResourceType": "instance",
                "Tags": [
                    {"Key": "superplane-capacity", "Value": "sp-" + "a" * 32},
                ],
            }
        ],
    }


@pytest.mark.parametrize(
    "market,accepted",
    [
        ({"MarketType": "spot"}, True),
        ({"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "one-time"}}, True),
        (
            {"MarketType": "spot", "SpotOptions": {"SpotInstanceType": "persistent"}},
            False,
        ),
        (
            {
                "MarketType": "spot",
                "SpotOptions": {"InstanceInterruptionBehavior": "hibernate"},
            },
            False,
        ),
        ({"MarketType": "spot", "SpotOptions": None}, False),
        ({"MarketType": "on-demand"}, False),
        (None, False),
        ({}, False),
    ],
)
def test_registered_launch_refuses_on_demand_at_ec2_boundary(market, accepted):
    values = parameters()
    values["TagSpecifications"][0]["Tags"].append(
        {"Key": "superplane-spot-only", "Value": "true"}
    )
    if market is not None:
        values["InstanceMarketOptions"] = market
    if accepted:
        verify_spot_only(values)
    else:
        with pytest.raises(ValueError, match="requires Spot"):
            verify_spot_only(values)


def test_legacy_run_instances_is_not_relabelled_spot():
    verify_spot_only(parameters())


def test_provider_identity_reports_only_installed_spot_guard(monkeypatch, tmp_path):
    from installation import skypilot_bootstrap, skypilot_runtime

    skypilot_runtime.install()
    identity_file = tmp_path / "identity.json"
    monkeypatch.setattr(skypilot_bootstrap, "Path", lambda _: identity_file)
    for name in (
        "AWS_ACCESS_KEY_ID",
        "AWS_SECRET_ACCESS_KEY",
        "AWS_SESSION_TOKEN",
        "AWS_PROFILE",
        "AWS_DEFAULT_PROFILE",
        "AWS_CONTAINER_CREDENTIALS_RELATIVE_URI",
        "AWS_CONTAINER_CREDENTIALS_FULL_URI",
    ):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("AWS_ROLE_ARN", "arn:aws:iam::000000000002:role/approved")
    monkeypatch.setenv("AWS_CONFIG_FILE", "/dev/null")
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", "/dev/null")
    monkeypatch.setattr(
        boto3,
        "client",
        lambda _: SimpleNamespace(
            get_caller_identity=lambda: {
                "Account": "000000000002",
                "Arn": "arn:aws:sts::000000000002:assumed-role/approved/session",
            }
        ),
    )
    skypilot_bootstrap.provider_identity()
    assert json.loads(identity_file.read_text())["spot_guard"] == 1
    monkeypatch.setattr(BaseClient._make_api_call, "_superplane_spot_guard", False)
    skypilot_bootstrap.provider_identity()
    assert "spot_guard" not in json.loads(identity_file.read_text())


def test_pinned_backend_checks_spot_before_ec2_receives_a_run(monkeypatch):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    values = parameters()
    values["TagSpecifications"][0]["Tags"].append(
        {"Key": "superplane-spot-only", "Value": "true"}
    )
    with Stubber(client) as stub:
        with pytest.raises(ValueError, match="requires Spot"):
            client.run_instances(**values)
        values["InstanceMarketOptions"] = {"MarketType": "spot"}
        expected = copy.deepcopy(values)
        prepare_instances(expected)
        stub.add_response("run_instances", {"Instances": []}, expected)
        client.run_instances(**values)
        stub.assert_no_pending_responses()


def test_guard_tags_volumes_and_interfaces_in_the_same_run_instances_call(monkeypatch):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    expected = parameters()
    prepare_instances(expected)
    assert {s["ResourceType"] for s in expected["TagSpecifications"]} == {
        "instance",
        "volume",
        "network-interface",
    }
    with Stubber(client) as stub:
        stub.add_response("run_instances", {"Instances": []}, expected)
        client.run_instances(**parameters())
        stub.assert_no_pending_responses()


@pytest.mark.parametrize("mutation", ["missing", "foreign"])
def test_guard_refuses_unattributed_and_mixed_allocation_resources(mutation):
    values = copy.deepcopy(parameters())
    if mutation == "missing":
        values["TagSpecifications"] = []
    else:
        values["TagSpecifications"].append(
            {
                "ResourceType": "volume",
                "Tags": [
                    {"Key": "superplane-capacity", "Value": "sp-" + "b" * 32},
                ],
            }
        )
    with pytest.raises(ValueError):
        prepare_instances(values)


def hybrid_parameters():
    values = parameters()
    values["InstanceMarketOptions"] = {"MarketType": "spot"}
    values["TagSpecifications"][0]["Tags"].extend(
        {"Key": "superplane-" + key, "Value": value}
        for key, value in (
            ("org", "org-example"),
            ("workspace", "workspace-example"),
            ("operation", "operation-example"),
            ("allocation", "allocation-example"),
        )
    )
    return values


def test_hybrid_launch_tags_every_owned_resource_in_one_actual_sdk_call(monkeypatch):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="us-west-2",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    values = hybrid_parameters()
    expected = copy.deepcopy(values)
    labels = {
        tag["Key"]: tag["Value"] for tag in values["TagSpecifications"][0]["Tags"]
    }
    tags = [{"Key": "superplane-capacity", "Value": labels["superplane-capacity"]}]
    tags.extend(
        {"Key": key, "Value": labels[key]}
        for key in sorted(labels)
        if key != "superplane-capacity"
    )
    expected["TagSpecifications"].extend(
        {"ResourceType": kind, "Tags": copy.deepcopy(tags)}
        for kind in ("volume", "network-interface", "spot-instances-request")
    )
    with Stubber(client) as stub:
        stub.add_response("run_instances", {"Instances": []}, expected)
        client.run_instances(**values)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "kind", ["volume", "network-interface", "spot-instances-request"]
)
def test_hybrid_launch_refuses_other_operations_tags(kind):
    values = hybrid_parameters()
    values["TagSpecifications"].append(
        {
            "ResourceType": kind,
            "Tags": [{"Key": "superplane-operation", "Value": "another-operation"}],
        }
    )
    with pytest.raises(ValueError, match="allocation tag mismatch"):
        prepare_instances(values)


@pytest.mark.parametrize("fault", ["missing_scope", "duplicate_scope", "on_demand"])
def test_hybrid_launch_refuses_partial_ownership_and_on_demand(fault):
    values = hybrid_parameters()
    if fault == "missing_scope":
        values["TagSpecifications"][0]["Tags"].pop()
    elif fault == "duplicate_scope":
        values["TagSpecifications"][0]["Tags"].append(
            {"Key": "superplane-operation", "Value": "another-operation"}
        )
    else:
        values.pop("InstanceMarketOptions")
    with pytest.raises(ValueError):
        prepare_instances(values)


@pytest.mark.parametrize("count", [1, 8, None, True])
def test_selected_physical_gpu_count_is_checked_before_run_instances(
    monkeypatch, count
):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    values = parameters()
    values["TagSpecifications"][0]["Tags"].append(
        {"Key": "superplane-max-gpus-per-node", "Value": "1"}
    )
    record = {"InstanceType": values["InstanceType"]}
    if count is not None:
        record["GpuInfo"] = {"Gpus": [{"Count": count}]}
    with Stubber(client) as stub:
        # Model-level bool validation would hide the runtime's malformed-value
        # check, so inject that response at the read boundary in that one case.
        if count is True:
            monkeypatch.setattr(
                client,
                "describe_instance_types",
                lambda **_: {"InstanceTypes": [record]},
            )
        else:
            stub.add_response(
                "describe_instance_types",
                {"InstanceTypes": [record]},
                {"InstanceTypes": [values["InstanceType"]]},
            )
        if type(count) is int and count == 1:
            expected = copy.deepcopy(values)
            prepare_instances(expected)
            stub.add_response("run_instances", {"Instances": []}, expected)
            client.run_instances(**values)
        else:
            with pytest.raises(ValueError):
                client.run_instances(**values)
        stub.assert_no_pending_responses()


def approved_regions():
    return [
        ["us-east-1", "ami-0123456789abcdef0"],
        ["us-west-2", "ami-0123456789abcdef1"],
    ]


def test_region_binding_absent_leaves_single_region_plans_unaffected():
    """#5925 acceptance 2: single-region plans (no approved-regions tag) keep
    their existing contract -- this guard only engages for a regional plan.
    """
    verify_region_binding(
        type(
            "Client", (), {"meta": type("Meta", (), {"region_name": "us-east-1"})()}
        )(),
        parameters(),
    )


@pytest.mark.parametrize(
    "selected_region,selected_image,accepted",
    [
        ("us-east-1", "ami-0123456789abcdef0", True),
        ("us-west-2", "ami-0123456789abcdef1", True),
        ("us-west-2", "ami-0123456789abcdef0", False),  # cross-region AMI reuse
        ("eu-west-1", "ami-0123456789abcdef0", False),  # unapproved region
        ("us-east-1", "ami-deadbeefdeadbeef0", False),  # unapproved image
    ],
)
def test_region_binding_matches_only_the_approved_region_image_pair(
    selected_region, selected_image, accepted
):
    """#5925 acceptance 2: the actually-selected region+image must be one of the
    approved pairs, checked before RunInstances -- regional AMI IDs are never
    reused across regions, so a mismatched pairing is refused even when both
    the region and the image are independently approved for some other pair.
    """
    values = parameters()
    values["ImageId"] = selected_image
    values["TagSpecifications"][0]["Tags"].append(
        {
            "Key": "superplane-approved-regions",
            "Value": json.dumps(approved_regions(), separators=(",", ":")),
        }
    )
    client = type(
        "Client", (), {"meta": type("Meta", (), {"region_name": selected_region})()}
    )()
    if accepted:
        verify_region_binding(client, values)
    else:
        with pytest.raises(ValueError):
            verify_region_binding(client, values)


@pytest.mark.parametrize(
    "mutation",
    ["not-json", "not-list", "too-many", "wrong-shape", "duplicate-tag"],
)
def test_region_binding_rejects_malformed_approved_set(mutation):
    values = parameters()
    tag_value = json.dumps(approved_regions(), separators=(",", ":"))
    if mutation == "not-json":
        tag_value = "not-json"
    elif mutation == "not-list":
        tag_value = json.dumps({"us-east-1": "ami-0123456789abcdef0"})
    elif mutation == "too-many":
        tag_value = json.dumps(approved_regions() * 3, separators=(",", ":"))
    elif mutation == "wrong-shape":
        tag_value = json.dumps([["us-east-1"]], separators=(",", ":"))
    tags = [{"Key": "superplane-approved-regions", "Value": tag_value}]
    if mutation == "duplicate-tag":
        tags.append(
            {
                "Key": "superplane-approved-regions",
                "Value": json.dumps(approved_regions(), separators=(",", ":")),
            }
        )
    values["TagSpecifications"][0]["Tags"].extend(tags)
    client = type(
        "Client", (), {"meta": type("Meta", (), {"region_name": "us-east-1"})()}
    )()
    with pytest.raises(ValueError):
        verify_region_binding(client, values)


def test_region_binding_runs_before_run_instances_creates_anything(monkeypatch):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="eu-west-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    values = parameters()
    values["TagSpecifications"][0]["Tags"].append(
        {
            "Key": "superplane-approved-regions",
            "Value": json.dumps(approved_regions(), separators=(",", ":")),
        }
    )
    with Stubber(client) as stub:
        # No response queued: a call reaching run_instances would fail on an
        # empty stub queue, which would mask this guard rejecting it first.
        with pytest.raises(ValueError):
            client.run_instances(**values)
        stub.assert_no_pending_responses()


def test_gpu_inspection_failure_never_falls_through_to_instance_creation(monkeypatch):
    monkeypatch.setattr(BaseClient, "_make_api_call", BaseClient._make_api_call)
    install()
    client = boto3.client(
        "ec2",
        region_name="us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    values = parameters()
    values["TagSpecifications"][0]["Tags"].append(
        {"Key": "superplane-max-gpus-per-node", "Value": "1"}
    )
    from botocore.exceptions import ClientError

    with Stubber(client) as stub:
        stub.add_client_error(
            "describe_instance_types",
            service_error_code="UnauthorizedOperation",
            expected_params={"InstanceTypes": [values["InstanceType"]]},
        )
        with pytest.raises(ClientError):
            client.run_instances(**values)
        stub.assert_no_pending_responses()


@pytest.mark.parametrize(
    "mutation",
    [
        None,
        "account",
        "subnet",
        "group",
        "profile",
        "image",
        "region",
        "count",
        "disk",
        "unencrypted",
        "interface",
        "missing-binding",
    ],
)
def test_actual_run_instances_enforces_complete_regional_binding(monkeypatch, mutation):
    from installation import skypilot_runtime as runtime

    values = parameters()
    binding = {
        "superplane-approved-regions": json.dumps(
            approved_regions(), separators=(",", ":")
        ),
        "superplane-binding-version": "1",
        "superplane-account": "123456789012",
        "superplane-region": "us-east-1",
        "superplane-image": values["ImageId"],
        "superplane-vpc": "vpc-0123456789abcdef0",
        "superplane-subnets": "subnet-0123456789abcdef0",
        "superplane-security-group": "sg-0123456789abcdef0",
        "superplane-profile": "approved",
        "superplane-disk-gb": "100",
        "superplane-node-count": "1",
    }
    if mutation == "missing-binding":
        del binding["superplane-binding-version"]
    values["TagSpecifications"][0]["Tags"].extend(
        {"Key": k, "Value": v} for k, v in binding.items()
    )
    values.update(
        SubnetId="subnet-0123456789abcdef0",
        SecurityGroupIds=["sg-0123456789abcdef0"],
        IamInstanceProfile={"Name": "approved"},
        BlockDeviceMappings=[
            {"DeviceName": "/dev/sda1", "Ebs": {"Encrypted": True, "VolumeSize": 100}}
        ],
    )
    if mutation == "subnet":
        values["SubnetId"] = "subnet-fffffffffffffffff"
    if mutation == "group":
        values["SecurityGroupIds"] = ["sg-fffffffffffffffff"]
    if mutation == "profile":
        values["IamInstanceProfile"] = {"Name": "foreign"}
    if mutation == "image":
        values["ImageId"] = "ami-fffffffffffffffff"
    if mutation == "count":
        values["MaxCount"] = 2
    if mutation == "disk":
        values["BlockDeviceMappings"][0]["Ebs"]["VolumeSize"] = 101
    if mutation == "unencrypted":
        values["BlockDeviceMappings"][0]["Ebs"]["Encrypted"] = False
    if mutation == "interface":
        values["NetworkInterfaces"] = [
            {"NetworkInterfaceId": "eni-fffffffffffffffff", "DeviceIndex": 0}
        ]
    calls = []

    def underlying(client, operation, args):
        if operation == "DescribeSubnets":
            return {
                "Subnets": [
                    {
                        "SubnetId": values["SubnetId"],
                        "VpcId": binding["superplane-vpc"],
                        "OwnerId": "123456789012",
                    }
                ]
            }
        if operation == "DescribeSecurityGroups":
            return {
                "SecurityGroups": [
                    {
                        "GroupId": binding["superplane-security-group"],
                        "VpcId": binding["superplane-vpc"],
                        "OwnerId": "123456789012",
                    }
                ]
            }
        assert operation == "RunInstances"
        calls.append(args)
        return {"Instances": []}

    monkeypatch.setattr(BaseClient, "_make_api_call", underlying)
    monkeypatch.setattr(
        runtime,
        "selected_account",
        lambda _: "000000000000" if mutation == "account" else "123456789012",
    )
    install()
    client = boto3.client(
        "ec2",
        region_name="eu-west-1" if mutation == "region" else "us-east-1",
        aws_access_key_id="test",
        aws_secret_access_key="test",
    )
    if mutation is None:
        client.run_instances(**values)
        assert len(calls) == 1
    else:
        with pytest.raises(ValueError):
            client.run_instances(**values)
        assert calls == []


@pytest.mark.parametrize(
    "contents,writable,accepted",
    [
        (b"", False, True),
        (b"[default]\naws_access_key_id=test", False, False),
        (b"", True, False),
    ],
)
def test_provider_regular_config_contains_no_credentials(
    monkeypatch, tmp_path, contents, writable, accepted
):
    from installation import skypilot_bootstrap as bootstrap

    config = tmp_path / "empty-aws-config"
    config.write_bytes(contents)
    monkeypatch.setattr(bootstrap, "Path", lambda _: config)
    monkeypatch.setattr(bootstrap.os, "access", lambda *_: writable)
    monkeypatch.setenv("AWS_CONFIG_FILE", bootstrap.EMPTY_AWS_CONFIG)
    monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", bootstrap.EMPTY_AWS_CONFIG)
    if accepted:
        bootstrap.validate_credential_files()
    else:
        with pytest.raises(RuntimeError, match="empty and read-only"):
            bootstrap.validate_credential_files()


def test_provider_config_rejects_mixed_or_alternate_paths(monkeypatch):
    from installation import skypilot_bootstrap as bootstrap

    monkeypatch.setenv("AWS_CONFIG_FILE", bootstrap.EMPTY_AWS_CONFIG)
    for value in ("/dev/null", "/tmp/empty-aws-config"):
        monkeypatch.setenv("AWS_SHARED_CREDENTIALS_FILE", value)
        with pytest.raises(RuntimeError, match="must be disabled"):
            bootstrap.validate_credential_files()


def test_native_on_demand_tags_owned_resources_without_spot_request():
    values = hybrid_parameters()
    values.pop("InstanceMarketOptions")
    values["TagSpecifications"][0]["Tags"].extend(
        [
            {"Key": "superplane-placement", "Value": "native-aws-v1"},
            {"Key": "superplane-spot-only", "Value": "false"},
        ]
    )
    prepare_instances(values)
    assert {spec["ResourceType"] for spec in values["TagSpecifications"]} == {
        "instance",
        "volume",
        "network-interface",
    }
    for spec in values["TagSpecifications"]:
        labels = {tag["Key"]: tag["Value"] for tag in spec["Tags"]}
        assert labels["superplane-operation"] == "operation-example"
        assert labels["superplane-allocation"] == "allocation-example"
