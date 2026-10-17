"""Exercise the real runtime verifier against isolated EC2 and IAM substitutes."""

import hashlib
import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

MODULE_DIR = Path(__file__).resolve().parents[1]
SPEC = importlib.util.spec_from_file_location("dev_box_runtime", MODULE_DIR / "runtime.py")
RUNTIME = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(RUNTIME)
RELEASE_SPEC = importlib.util.spec_from_file_location("dev_box_release", MODULE_DIR / "release.py")
RELEASE = importlib.util.module_from_spec(RELEASE_SPEC)
RELEASE_SPEC.loader.exec_module(RELEASE)
ACCOUNT = "000000000000"
GUEST = f"arn:aws:iam::{ACCOUNT}:role/example-guest"
CONTROLLER = f"arn:aws:iam::{ACCOUNT}:role/example-controller-role"
PROFILE = f"arn:aws:iam::{ACCOUNT}:instance-profile/example-guest"


def sign(manifest):
    unsigned = {key: value for key, value in manifest.items() if key != "manifest_sha256"}
    manifest["manifest_sha256"] = hashlib.sha256(json.dumps(unsigned, sort_keys=True, separators=(",", ":")).encode()).hexdigest()


class Ec2Fixture:
    def __init__(self, manifest):
        self.expected_image_id = manifest["image_id"]
        self.calls = []
        self.images = [
            {
                "ImageId": manifest["image_id"],
                "OwnerId": ACCOUNT,
                "Tags": [
                    {"Key": "adp:component", "Value": "dev-box"},
                    {"Key": "adp:source-revision", "Value": manifest["source_revision"]},
                    {"Key": "adp:image-revision", "Value": manifest["image_revision"]},
                ],
                "BlockDeviceMappings": [{"Ebs": {"Encrypted": True}}],
            }
        ]
        self.version = [
            {
                "VersionNumber": 4,
                "LaunchTemplateData": {
                    "ImageId": manifest["image_id"],
                    "InstanceType": manifest["instance_size"],
                    "MetadataOptions": {"HttpTokens": "required"},
                    "IamInstanceProfile": {"Arn": PROFILE},
                    "NetworkInterfaces": [
                        {"AssociatePublicIpAddress": False, "SubnetId": manifest["private_subnet_id"], "Groups": ["sg-33333333333333333"]}
                    ],
                    "BlockDeviceMappings": [{"Ebs": {"Encrypted": True, "DeleteOnTermination": True}}],
                },
            }
        ]
        self.group = [
            {
                "GroupId": "sg-33333333333333333",
                "IpPermissions": [],
                "IpPermissionsEgress": [
                    {"IpProtocol": "tcp", "FromPort": 443, "ToPort": 443, "UserIdGroupPairs": [{"GroupId": group}]}
                    for group in (manifest["gateway_security_group_id"], manifest["ssm_endpoint_security_group_id"])
                ],
            }
        ]

    def describe_images(self, **kwargs):
        self.calls.append("describe_images")
        assert kwargs["ImageIds"] == [self.expected_image_id]
        return {"Images": self.images}

    def describe_launch_template_versions(self, **kwargs):
        self.calls.append("describe_launch_template_versions")
        assert kwargs["Versions"] == ["4"]
        return {"LaunchTemplateVersions": self.version}

    def describe_security_groups(self, **kwargs):
        self.calls.append("describe_security_groups")
        assert kwargs["GroupIds"] == [self.group[0]["GroupId"]]
        return {"SecurityGroups": self.group}


class IamFixture:
    def __init__(self, manifest):
        self.manifest = manifest
        self.calls = []
        prefix = f"arn:aws:ec2:us-east-1:{ACCOUNT}"
        request = {
            "StringEquals": {"aws:RequestTag/adp:deployment-id": manifest["deployment_id"], "aws:RequestTag/adp:component": "dev-box"},
            "Null": {"aws:RequestTag/adp:owner-id": "false"},
        }
        owned = {
            "StringEquals": {"aws:ResourceTag/adp:deployment-id": manifest["deployment_id"], "aws:ResourceTag/adp:component": "dev-box"},
            "Null": {"aws:ResourceTag/adp:owner-id": "false"},
        }
        specs = [
            (
                "Inventory",
                ["ec2:DescribeInstances", "ec2:DescribeVolumes", "ec2:DescribeImages", "ssm:DescribeInstanceInformation"],
                "*",
                {"StringEquals": {"aws:RequestedRegion": "us-east-1"}},
            ),
            (
                "LaunchApprovedInputs",
                ["ec2:RunInstances"],
                [
                    f"arn:aws:ec2:us-east-1::image/{manifest['image_id']}",
                    f"{prefix}:subnet/{manifest['private_subnet_id']}",
                    f"{prefix}:security-group/sg-33333333333333333",
                    f"{prefix}:launch-template/lt-0123456789abcdef0",
                ],
                {},
            ),
            (
                "LaunchOwnedInstance",
                ["ec2:RunInstances"],
                f"{prefix}:instance/*",
                {
                    **request,
                    "StringEquals": {
                        **request["StringEquals"],
                        "ec2:InstanceType": "t3.small",
                        "ec2:InstanceProfile": PROFILE,
                        "ec2:MetadataHttpTokens": "required",
                    },
                },
            ),
            (
                "LaunchOwnedInterface",
                ["ec2:RunInstances"],
                f"{prefix}:network-interface/*",
                {**request, "Bool": {"ec2:AssociatePublicIpAddress": "false"}},
            ),
            ("LaunchOwnedVolume", ["ec2:RunInstances"], f"{prefix}:volume/*", request),
            (
                "CreateOwnedDisk",
                ["ec2:CreateVolume"],
                f"{prefix}:volume/*",
                {
                    **request,
                    "Bool": {"ec2:Encrypted": "true"},
                    "NumericLessThanEquals": {"ec2:VolumeSize": 40},
                    "NumericGreaterThanEquals": {"ec2:VolumeSize": 8},
                },
            ),
            ("OperateOwnedInstances", ["ec2:StartInstances", "ec2:StopInstances", "ec2:TerminateInstances"], f"{prefix}:instance/*", owned),
            ("OperateOwnedDisks", ["ec2:AttachVolume", "ec2:DetachVolume", "ec2:DeleteVolume"], f"{prefix}:volume/*", owned),
            ("OperateOwnedAttachments", ["ec2:AttachVolume", "ec2:DetachVolume"], f"{prefix}:instance/*", owned),
            ("SendOwnedCommand", ["ssm:SendCommand"], "arn:aws:ssm:us-east-1::document/AWS-RunShellScript", {}),
            ("SendOwnedInstanceCommand", ["ssm:SendCommand"], f"{prefix}:instance/*", owned),
            ("ReadCommandResult", ["ssm:GetCommandInvocation"], "*", {"StringEquals": {"aws:RequestedRegion": "us-east-1"}}),
            (
                "TagOnCreation",
                ["ec2:CreateTags"],
                [f"{prefix}:instance/*", f"{prefix}:volume/*", f"{prefix}:network-interface/*"],
                {**request, "StringEquals": {**request["StringEquals"], "ec2:CreateAction": ["RunInstances", "CreateVolume"]}},
            ),
            ("PassOnlyGuest", ["iam:PassRole"], GUEST, {"StringEquals": {"iam:PassedToService": "ec2.amazonaws.com"}}),
        ]
        service = {"StringEquals": {"kms:ViaService": "ec2.us-east-1.amazonaws.com", "kms:CallerAccount": ACCOUNT}}
        self.policies = {
            "owned-host-lifecycle": {
                "Statement": [
                    {"Sid": sid, "Effect": "Allow", "Action": actions, "Resource": resource, "Condition": condition}
                    for sid, actions, resource, condition in specs
                ]
            },
            "selected-ebs-key-only": {
                "Statement": [
                    {
                        "Effect": "Allow",
                        "Action": ["kms:DescribeKey", "kms:Decrypt", "kms:GenerateDataKeyWithoutPlaintext", "kms:ReEncryptFrom", "kms:ReEncryptTo"],
                        "Resource": manifest["kms_key_arn"],
                        "Condition": service,
                    },
                    {
                        "Effect": "Allow",
                        "Action": ["kms:CreateGrant"],
                        "Resource": manifest["kms_key_arn"],
                        "Condition": {**service, "Bool": {"kms:GrantIsForAWSResource": "true"}},
                    },
                ]
            },
        }

    def get_role(self, **kwargs):
        self.calls.append("get_role")
        guest = kwargs["RoleName"] == "example-guest"
        return {
            "Role": {
                "Arn": GUEST if guest else CONTROLLER,
                "Tags": [{"Key": "adp:component", "Value": "dev-box"}, {"Key": "adp:deployment-id", "Value": self.manifest["deployment_id"]}],
                "AssumeRolePolicyDocument": {
                    "Statement": [
                        {
                            "Effect": "Allow",
                            "Action": "sts:AssumeRole",
                            "Principal": {"Service": "ec2.amazonaws.com"} if guest else {"AWS": self.manifest["controller_principal_arn"]},
                        }
                    ]
                },
            }
        }

    def list_attached_role_policies(self, **kwargs):
        self.calls.append("list_attached_role_policies")
        if kwargs["RoleName"] == "example-guest":
            return {
                "AttachedPolicies": [
                    {"PolicyName": "AmazonSSMManagedInstanceCore", "PolicyArn": "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"}
                ]
            }
        return {"AttachedPolicies": []}

    def list_role_policies(self, **kwargs):
        self.calls.append("list_role_policies")
        if kwargs["RoleName"] == "example-guest":
            return {"PolicyNames": ["approved-model-route-only"] if self.manifest.get("gateway_execute_arn") else []}
        return {"PolicyNames": [name for name in self.policies if name != "approved-model-route-only"]}

    def get_role_policy(self, **kwargs):
        self.calls.append("get_role_policy")
        return {"PolicyDocument": self.policies[kwargs["PolicyName"]]}

    def get_instance_profile(self, **kwargs):
        self.calls.append("get_instance_profile")
        assert kwargs["InstanceProfileName"] == "example-guest"
        return {"InstanceProfile": {"Arn": PROFILE, "Roles": [{"Arn": GUEST}]}}


@pytest.fixture
def provider():
    dispatch = {
        "adp_correlation": "c" * 64,
        "adp_source_revision": "a" * 40,
        "adp_definition_revision": "b" * 40,
        "customer_aws_label": "example-connection",
        "customer_account_id": ACCOUNT,
        "environment": "dev",
        "region": "us-east-1",
        "image_id": "ami-0123456789abcdef0",
        "image_revision": "base-v1",
        "template_revision": "example-r1",
        "instance_size": "t3.small",
        "workspace_disk_gb": 40,
        "allowed_sizes": ["t3.small"],
        "max_disk_gb": 64,
        "infra_sha256": "d" * 64,
        "module_sha256": "e" * 64,
        "private_subnet_id": "subnet-0123456789abcdef0",
        "gateway_security_group_id": "sg-11111111111111111",
        "ssm_endpoint_security_group_id": "sg-22222222222222222",
        "controller_principal_arn": f"arn:aws:iam::{ACCOUNT}:role/example-controller",
        "deployment_id": "example-deployment",
        "kms_key_arn": f"arn:aws:kms:us-east-1:{ACCOUNT}:key/00000000-0000-0000-0000-000000000000",
        "dashboard_enabled": False,
    }
    manifest = RELEASE.create_manifest(dispatch, "a" * 40, "b" * 40)
    outputs = {
        name: {"value": value}
        for name, value in {
            "launch_template_id": "lt-0123456789abcdef0",
            "launch_template_version": 4,
            "guest_security_group_id": "sg-33333333333333333",
            "guest_instance_profile_arn": PROFILE,
            "guest_role_arn": GUEST,
            "controller_role_arn": CONTROLLER,
        }.items()
    }
    return SimpleNamespace(manifest=manifest, outputs=outputs, ec2=Ec2Fixture(manifest), iam=IamFixture(manifest))


def test_approved_foundation_checks_provider_and_does_not_claim_controller_ready(provider):
    receipt = RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)
    assert receipt["image_id"] == provider.manifest["image_id"]
    assert receipt["launch_template_version"] == 4
    assert receipt["release_manifest_sha256"] == provider.manifest["manifest_sha256"]
    assert receipt["controller_status"] == "absent" and receipt["controller_ready"] is False
    assert provider.ec2.calls == ["describe_images", "describe_launch_template_versions", "describe_security_groups"]
    assert "get_role_policy" in provider.iam.calls


def test_present_controller_requires_digest_and_release_bound_health(provider):
    provider.manifest["controller_status"] = "present"
    provider.manifest["controller_digest"] = "sha256:" + "f" * 64
    sign(provider.manifest)
    controller = SimpleNamespace(
        observe=lambda: {
            "image_digest": provider.manifest["controller_digest"],
            "source_revision": provider.manifest["source_revision"],
            "release_sha256": provider.manifest["manifest_sha256"],
            "healthy": True,
        }
    )
    receipt = RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam, controller)
    assert receipt["controller_ready"] is True


@pytest.mark.parametrize(
    "tamper,expected",
    [
        ("image_identity", "AMI identity mismatch"),
        ("image_revision", "AMI source revision mismatch"),
        ("template_image", "launch template AMI mismatch"),
    ],
)
def test_wrong_ami_rejected_even_with_healthy_controller_observation(provider, tamper, expected):
    provider.manifest["controller_status"] = "present"
    provider.manifest["controller_digest"] = "sha256:" + "f" * 64
    sign(provider.manifest)
    controller = SimpleNamespace(
        observe=lambda: {
            "image_digest": provider.manifest["controller_digest"],
            "source_revision": provider.manifest["source_revision"],
            "release_sha256": provider.manifest["manifest_sha256"],
            "healthy": True,
            "status_code": 200,
        }
    )
    if tamper == "image_identity":
        provider.ec2.images[0]["ImageId"] = "ami-11111111111111111"
    elif tamper == "image_revision":
        provider.ec2.images[0]["Tags"][2]["Value"] = "wrong-version"
    else:
        provider.ec2.version[0]["LaunchTemplateData"]["ImageId"] = "ami-11111111111111111"
    with pytest.raises(RUNTIME.VerificationError, match=expected):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam, controller)


@pytest.mark.parametrize(
    "observed,expected",
    [
        ({"image_digest": "sha256:" + "0" * 64, "healthy": True, "status_code": 200}, "controller digest mismatch"),
        ({"image_digest": "sha256:" + "f" * 64, "healthy": True, "status_code": 200}, "controller source mismatch"),
        (
            {"image_digest": "sha256:" + "f" * 64, "source_revision": "a" * 40, "healthy": True, "status_code": 200},
            "controller service identity mismatch",
        ),
        ({"status_code": 200}, "controller digest mismatch"),
    ],
)
def test_controller_digest_or_release_identity_required_despite_http_200(provider, observed, expected):
    provider.manifest["controller_status"] = "present"
    provider.manifest["controller_digest"] = "sha256:" + "f" * 64
    sign(provider.manifest)
    with pytest.raises(RUNTIME.VerificationError, match=expected):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam, SimpleNamespace(observe=lambda: observed))


def test_missing_expected_controller_digest_cannot_assert_readiness(provider):
    provider.manifest["controller_status"] = "present"
    sign(provider.manifest)
    with pytest.raises(RUNTIME.VerificationError, match="controller digest missing or invalid"):
        RUNTIME.verify_release(
            provider.manifest, provider.outputs, provider.ec2, provider.iam, SimpleNamespace(observe=lambda: {"status_code": 200, "healthy": True})
        )


def profile_image(provider):
    provider.manifest["crew_profile_revision"] = "crew-r1"
    provider.ec2.images[0]["Tags"].append({"Key": "adp:profile-revision", "Value": "crew-r1"})


def test_gateway_only_dashboard_ingress_is_verified_when_enabled(provider):
    provider.manifest["dashboard_enabled"] = True
    profile_image(provider)
    sign(provider.manifest)
    provider.ec2.group[0]["IpPermissions"] = [
        {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "UserIdGroupPairs": [{"GroupId": provider.manifest["gateway_security_group_id"]}]}
    ]
    receipt = RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)
    assert receipt["controller_ready"] is False
    assert receipt["crew_profile_revision"] == "crew-r1"


@pytest.mark.parametrize(
    "permission",
    [
        {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]},
        {"IpProtocol": "tcp", "FromPort": 22, "ToPort": 22, "UserIdGroupPairs": [{"GroupId": "sg-44444444444444444"}]},
        {"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "UserIdGroupPairs": [{"GroupId": "sg-44444444444444444"}]},
    ],
)
def test_broad_dashboard_ingress_rejected_even_when_health_is_good(provider, permission):
    provider.manifest["controller_status"] = "present"
    provider.manifest["controller_digest"] = "sha256:" + "f" * 64
    provider.manifest["dashboard_enabled"] = True
    profile_image(provider)
    sign(provider.manifest)
    provider.ec2.group[0]["IpPermissions"] = [permission]
    controller = SimpleNamespace(
        observe=lambda: {
            "image_digest": provider.manifest["controller_digest"],
            "source_revision": provider.manifest["source_revision"],
            "release_sha256": provider.manifest["manifest_sha256"],
            "healthy": True,
            "status_code": 200,
        }
    )
    with pytest.raises(RUNTIME.VerificationError, match="dashboard ingress mismatch"):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam, controller)


def test_public_egress_is_rejected(provider):
    provider.ec2.group[0]["IpPermissionsEgress"].append({"IpProtocol": "-1", "IpRanges": [{"CidrIp": "0.0.0.0/0"}]})
    with pytest.raises(RUNTIME.VerificationError, match="private egress mismatch"):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)


@pytest.mark.parametrize(
    "tamper,expected",
    [
        ("new_action", "action scope mismatch"),
        ("wildcard_resource", "resource scope mismatch"),
        ("wildcard_region_resource", "resource scope mismatch"),
        ("inventory_global", "inventory region scope mismatch"),
        ("missing_owner", "owner scope missing"),
        ("foreign_deployment", "deployment scope mismatch"),
        ("broad_kms", "KMS key scope mismatch"),
        ("guest_admin", "guest role grants mismatch"),
    ],
)
def test_excess_iam_permissions_rejected(provider, tamper, expected):
    statements = provider.iam.policies["owned-host-lifecycle"]["Statement"]
    owned = next(statement for statement in statements if statement["Sid"] == "OperateOwnedInstances")
    if tamper == "new_action":
        owned["Action"].append("iam:CreateUser")
    elif tamper == "wildcard_resource":
        owned["Resource"] = "*"
    elif tamper == "wildcard_region_resource":
        owned["Resource"] = "arn:aws:ec2:*"
    elif tamper == "inventory_global":
        next(statement for statement in statements if statement["Sid"] == "Inventory")["Condition"] = {}
    elif tamper == "missing_owner":
        owned["Condition"]["Null"] = {}
    elif tamper == "foreign_deployment":
        owned["Condition"]["StringEquals"]["aws:ResourceTag/adp:deployment-id"] = "other-deployment"
    elif tamper == "broad_kms":
        provider.iam.policies["selected-ebs-key-only"]["Statement"][0]["Resource"] = "*"
    else:
        provider.iam.list_attached_role_policies = lambda **_: {
            "AttachedPolicies": [{"PolicyName": "AdministratorAccess", "PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}]
        }
    with pytest.raises(RUNTIME.VerificationError, match=expected):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)


def test_guest_policy_rejects_broad_api_or_direct_bedrock_grants(provider):
    enable_host_policies(provider)
    expected = f"{provider.manifest['gateway_execute_arn']}/POST/agent/model/*/invoke"
    RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)
    for resource, actions in (
        ("*", ["execute-api:Invoke"]),
        (expected.replace("/POST/agent/model/*/invoke", "/*/*/agent/*"), ["execute-api:Invoke"]),
        (expected, ["execute-api:Invoke", "bedrock:InvokeModel"]),
        ("arn:aws:bedrock:us-east-1:000000000000:foundation-model/*", ["bedrock:InvokeModel"]),
    ):
        provider.iam.policies["approved-model-route-only"]["Statement"][0].update(Resource=resource, Action=actions)
        with pytest.raises(RUNTIME.VerificationError, match="guest gateway route scope mismatch"):
            RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)


def enable_host_policies(provider, *, gateway=True):
    table = "arn:aws:dynamodb:us-east-1:000000000000:table/example-runs"
    provider.manifest["run_table_arn"] = table
    provider.outputs["run_table_arn"] = {"value": table}
    provider.iam.policies["owner-bound-host-runs"] = {
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["dynamodb:PutItem", "dynamodb:UpdateItem", "dynamodb:GetItem", "dynamodb:Query", "dynamodb:DeleteItem"],
                "Resource": table,
            }
        ]
    }
    if gateway:
        provider.manifest["gateway_execute_arn"] = "arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev"
        provider.iam.policies["approved-model-route-only"] = {
            "Statement": [
                {
                    "Effect": "Allow",
                    "Action": ["execute-api:Invoke"],
                    "Resource": [
                        f"{provider.manifest['gateway_execute_arn']}/POST/agent/model/*/invoke",
                        f"{provider.manifest['gateway_execute_arn']}/POST/agent/crew/model-token/refresh",
                        f"{provider.manifest['gateway_execute_arn']}/POST/agent/crew/host-restore/context",
                        f"{provider.manifest['gateway_execute_arn']}/POST/agent/crew/host-restore/grant",
                        f"{provider.manifest['gateway_execute_arn']}/POST/agent/crew/host-restore/release",
                    ],
                }
            ]
        }
    sign(provider.manifest)


@pytest.mark.parametrize("gateway", [False, True])
def test_host_release_records_and_verifies_exact_scoped_policies(provider, gateway):
    enable_host_policies(provider, gateway=gateway)
    receipt = RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)
    assert receipt["run_table_arn"] == provider.manifest["run_table_arn"]
    assert receipt["gateway_execute_arn"] == provider.manifest.get("gateway_execute_arn")


@pytest.mark.parametrize("tamper", ["missing_put", "missing_update", "unsupported_action", "broad_table", "extra_policy", "global_ssm"])
def test_host_release_rejects_wrong_item_permissions_and_command_scope(provider, tamper):
    enable_host_policies(provider)
    statement = provider.iam.policies["owner-bound-host-runs"]["Statement"][0]
    if tamper == "missing_put":
        statement["Action"].remove("dynamodb:PutItem")
    elif tamper == "missing_update":
        statement["Action"].remove("dynamodb:UpdateItem")
    elif tamper == "unsupported_action":
        statement["Action"].append("dynamodb:TransactWriteItems")
    elif tamper == "broad_table":
        statement["Resource"] = "*"
    elif tamper == "extra_policy":
        provider.iam.policies["unexpected"] = {"Statement": []}
    else:
        next(row for row in provider.iam.policies["owned-host-lifecycle"]["Statement"] if row["Sid"] == "ReadCommandResult")["Condition"] = {}
    with pytest.raises(RUNTIME.VerificationError):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)


@pytest.mark.parametrize("tag", [None, "crew-r2"])
def test_dashboard_release_rejects_missing_or_foreign_profile_image(provider, tag):
    provider.manifest["dashboard_enabled"] = True
    provider.manifest["crew_profile_revision"] = "crew-r1"
    sign(provider.manifest)
    if tag:
        provider.ec2.images[0]["Tags"].append({"Key": "adp:profile-revision", "Value": tag})
    with pytest.raises(RUNTIME.VerificationError, match="Crew profile AMI mismatch"):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)


def test_dashboard_release_rejects_missing_profile_pin(provider):
    provider.manifest["dashboard_enabled"] = True
    provider.ec2.images[0]["Tags"].append({"Key": "adp:profile-revision", "Value": "crew-r1"})
    sign(provider.manifest)
    with pytest.raises(RUNTIME.VerificationError, match="Crew profile AMI mismatch"):
        RUNTIME.verify_release(provider.manifest, provider.outputs, provider.ec2, provider.iam)
