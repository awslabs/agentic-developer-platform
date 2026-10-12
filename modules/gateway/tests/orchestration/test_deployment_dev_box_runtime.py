"""A workflow receipt cannot stand in for a live private host and controller."""

from datetime import UTC, datetime
from types import SimpleNamespace

import pytest

from src.orchestration.deployment_runtime_contract import ReleaseArtifact
from src.orchestration.deployment_runtime_reader import PilotRuntimeReader
from src.orchestration.review_cycle import CycleBlockedError

ACCOUNT = "000000000000"
SHA = "a" * 40
DIGEST = "sha256:" + "b" * 64
IMAGE = "ami-0123456789abcdef0"
TEMPLATE = "lt-0123456789abcdef0"
GUEST = f"arn:aws:iam::{ACCOUNT}:role/example-guest"
CONTROLLER = f"arn:aws:iam::{ACCOUNT}:role/example-controller"
PROFILE = f"arn:aws:iam::{ACCOUNT}:instance-profile/example-guest"
GROUP = "sg-33333333333333333"
GATEWAY = "sg-11111111111111111"


def release(*, ready=True):
    receipt = {
        "schema_version": 1,
        "component": "dev-box",
        "release_manifest_sha256": "d" * 64,
        "source_revision": SHA,
        "definition_revision": SHA,
        "account_id": ACCOUNT,
        "region": "us-east-1",
        "module_sha256": "e" * 64,
        "image_id": IMAGE,
        "launch_template_id": TEMPLATE,
        "launch_template_version": 4,
        "guest_security_group_id": GROUP,
        "gateway_security_group_id": GATEWAY,
        "private_subnet_id": "subnet-0123456789abcdef0",
        "guest_instance_profile_arn": PROFILE,
        "guest_role_arn": GUEST,
        "controller_role_arn": CONTROLLER,
        "dashboard_enabled": True,
        "controller_status": "present" if ready else "absent",
        "controller_digest": DIGEST if ready else None,
        "controller_ready": ready,
        "verified_at": datetime.now(UTC),
    }
    return ReleaseArtifact(
        schema_version=1,
        repository_id=17,
        run_id=42,
        run_attempt=1,
        source_revision=SHA,
        workflow_revision=SHA,
        workflow_path=".github/workflows/dev-box-deploy.yml",
        account_id=ACCOUNT,
        region="us-east-1",
        resource_id=TEMPLATE,
        component="dev-box",
        image_digest=DIGEST if ready else None,
        dev_box_receipt=receipt,
        assets={"dev-box-module.tar.gz": "e" * 64},
        produced_at=datetime.now(UTC),
    )


@pytest.fixture
def provider():
    template = {
        "ImageId": IMAGE,
        "MetadataOptions": {"HttpTokens": "required"},
        "IamInstanceProfile": {"Arn": PROFILE},
        "NetworkInterfaces": [{"AssociatePublicIpAddress": False, "Groups": [GROUP], "SubnetId": "subnet-0123456789abcdef0"}],
        "BlockDeviceMappings": [{"Ebs": {"Encrypted": True}}],
    }
    ec2 = SimpleNamespace(
        describe_images=lambda **kwargs: {"Images": [{"ImageId": IMAGE, "OwnerId": ACCOUNT, "Tags": [{"Key": "adp:source-revision", "Value": SHA}]}]},
        describe_launch_template_versions=lambda **kwargs: {"LaunchTemplateVersions": [{"VersionNumber": 4, "LaunchTemplateData": template}]},
        describe_security_groups=lambda **kwargs: {
            "SecurityGroups": [
                {
                    "GroupId": GROUP,
                    "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "UserIdGroupPairs": [{"GroupId": GATEWAY}]}],
                }
            ]
        },
    )
    iam = SimpleNamespace(
        get_instance_profile=lambda **kwargs: {"InstanceProfile": {"Arn": PROFILE, "Roles": [{"Arn": GUEST}]}},
        get_role=lambda **kwargs: {"Role": {"Arn": GUEST if kwargs["RoleName"] == "example-guest" else CONTROLLER}},
        list_attached_role_policies=lambda **kwargs: {
            "AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"}]
            if kwargs["RoleName"] == "example-guest"
            else []
        },
        list_role_policies=lambda **kwargs: {
            "PolicyNames": [] if kwargs["RoleName"] == "example-guest" else ["owned-host-lifecycle", "selected-ebs-key-only"]
        },
    )
    scoped = SimpleNamespace(region_name="us-east-1", client=lambda name, **kwargs: {"ec2": ec2, "iam": iam}[name])
    observed = {"healthy": True, "image_digest": DIGEST, "source_revision": SHA, "release_sha256": "d" * 64}
    reader = PilotRuntimeReader(dev_box_controller=lambda scoped, receipt: observed)
    return SimpleNamespace(ec2=ec2, iam=iam, scoped=scoped, observed=observed, reader=reader, template=template)


def inspect(provider, artifact=None):
    return provider.reader.inspect(
        provider.scoped,
        {"LaunchTemplateId": TEMPLATE},
        None,
        artifact=artifact or release(),
        artifact_hash="f" * 64,
        evidence_ref="github/actions/runs/42/artifacts/77",
        environment="dev",
    )


def test_verified_controller_and_immutable_host_are_accepted(provider):
    result = inspect(provider)
    assert result.component == "dev-box" and result.image_digest == DIGEST
    assert result.host_image_id == IMAGE and result.host_template_id == TEMPLATE


def test_absent_or_unobserved_controller_never_claims_ready(provider):
    with pytest.raises(CycleBlockedError, match="controller_unready"):
        inspect(provider, release(ready=False))
    provider.reader.dev_box_controller = None
    with pytest.raises(CycleBlockedError, match="controller_unready"):
        inspect(provider)


@pytest.mark.parametrize("failure", ["digest", "service", "subnet", "public", "ingress", "role"])
def test_green_workflow_cannot_hide_changed_provider_state(provider, failure):
    if failure == "digest":
        provider.observed["image_digest"] = "sha256:" + "c" * 64
    elif failure == "service":
        provider.observed["healthy"] = False
    elif failure == "subnet":
        provider.template["NetworkInterfaces"][0]["SubnetId"] = "subnet-99999999999999999"
    elif failure == "public":
        provider.template["NetworkInterfaces"][0]["AssociatePublicIpAddress"] = True
    elif failure == "ingress":
        provider.ec2.describe_security_groups = lambda **kwargs: {
            "SecurityGroups": [
                {"GroupId": GROUP, "IpPermissions": [{"IpProtocol": "tcp", "FromPort": 8443, "ToPort": 8443, "IpRanges": [{"CidrIp": "0.0.0.0/0"}]}]}
            ]
        }
    else:
        provider.iam.list_attached_role_policies = lambda **kwargs: {
            "AttachedPolicies": [{"PolicyArn": "arn:aws:iam::aws:policy/AdministratorAccess"}]
        }
    with pytest.raises(CycleBlockedError, match="deployment_dev_box_"):
        inspect(provider)
