"""Registered Spot placement stays distinct from legacy controller capacity."""

import json
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

import pytest
from harness_jobs.execution import CallOutcome
from harness_jobs.identity import OperationRefused
from superplane_executor.plan import Plan


def operation():
    return SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id="org-a",
                workspace_id="workspace-a",
                runtime_deadline=SimpleNamespace(timestamp=lambda: 1_800_000_000),
            )
        )
    )


def plan(regions, *, spot_only):
    account = "000000000002"
    return Plan(
        {
            "version": 4,
            "cluster_arn": f"arn:aws:eks:us-west-2:{account}:cluster/existing",
            "endpoint": "https://existing.example.invalid",
            "certificate_authority": "public-cert",
            "service_cidr": "172.20.0.0/16",
            "provider_account_id": account,
            "namespace": "models",
            "node_count": 1,
            "disk_size": 100,
            "accelerators": ["A10G:1"],
            "max_gpus_per_node": 2,
            "cpus": 4,
            "memory_gb": 32,
            "regions": [
                {
                    "region": region,
                    "image_id": "ami-" + str(index + 1) * 8,
                    "instance_profile": "approved",
                    "vpc_name": "approved",
                    "security_group": "approved",
                    "vpc_id": "vpc-approved",
                    "subnet_ids": ["subnet-approved"],
                    "security_group_id": "sg-approved",
                }
                for index, region in enumerate(regions)
            ],
        },
        "sp-" + "a" * 32,
        (),
        spot_only=spot_only,
    )


def test_registered_same_region_uses_spot_and_native_join():
    from superplane_executor.provider import launch_overrides

    selected = plan(["us-west-2"], spot_only=True)
    selected.require_supported_join()
    assert selected.join_path("us-west-2") == "native"
    task = json.loads(selected.task(operation()))
    assert task["resources"]["use_spot"] is True
    assert task["resources"]["labels"]["superplane-spot-only"] == "true"
    assert task["resources"]["any_of"][0]["use_spot"] is True
    assert task["resources"]["any_of"][0]["labels"]["superplane-spot-only"] == "true"
    assert all(
        "_cluster_config_overrides" not in choice
        for choice in task["resources"]["any_of"]
    )
    assert launch_overrides(selected) == {
        "aws": {
            "remote_identity": "approved",
            "vpc_name": "approved",
            "security_group_name": "approved",
            "disk_encrypted": True,
        }
    }


@pytest.mark.parametrize("regions", [["us-east-1"], ["us-west-2", "us-east-1"]])
def test_native_launch_never_applies_one_regions_network_to_remote_candidates(regions):
    from superplane_executor.provider import launch_overrides

    with pytest.raises(OperationRefused, match="cluster region"):
        launch_overrides(plan(regions, spot_only=True))


def test_expired_registered_workload_deadline_refuses_provision_but_allows_teardown():
    lease_deadline = datetime.now(UTC) + timedelta(minutes=30)
    original = SimpleNamespace(
        request=SimpleNamespace(
            action="provision",
            parameters={
                "registered_deadline_utc": (
                    datetime.now(UTC) - timedelta(minutes=5)
                ).strftime("%Y-%m-%dT%H:%M:%SZ")
            },
        ),
        grant=SimpleNamespace(lease=SimpleNamespace(runtime_deadline=lease_deadline)),
    )
    with pytest.raises(OperationRefused, match="deadline expired"):
        Plan.operation_deadline(original)
    original.request.action = "teardown"
    assert Plan.operation_deadline(original) == lease_deadline
    original.request.parameters["registered_deadline_utc"] = "not-a-deadline"
    with pytest.raises(ValueError):
        Plan.operation_deadline(original)


def test_remote_spot_candidate_refused_before_native_bootstrap_or_launch():
    selected = plan(["us-west-2", "us-east-1"], spot_only=True)
    assert selected.join_path("us-east-1") == "hybrid"
    with pytest.raises(OperationRefused, match="approved hybrid joining"):
        selected.require_supported_join()
    with pytest.raises(OperationRefused, match="outside approval"):
        selected.join_path("eu-west-1")
    assert all(
        candidate["use_spot"] is True
        for candidate in json.loads(selected.task(operation()))["resources"]["any_of"]
    )


def test_remote_non_spot_candidate_cannot_use_native_join():
    selected = plan(["us-west-2", "us-east-1"], spot_only=False)
    with pytest.raises(OperationRefused, match="approved hybrid joining"):
        selected.require_supported_join()


@pytest.mark.parametrize("regions", [["us-east-1"], ["us-west-2", "us-east-1"]])
def test_complete_hybrid_approval_preserves_compute_candidates(regions):
    from hybrid_worker_support import descriptor

    selected = replace(
        plan(regions, spot_only=True),
        node_bootstrap=descriptor("000000000002", "us-west-2"),
        network={"approved": True},
    )
    selected.require_supported_join()
    task = json.loads(selected.task(operation()))
    assert task["setup"] == "true"
    assert [candidate["region"] for candidate in task["resources"]["any_of"]] == regions
    assert all(
        candidate["use_spot"] is True for candidate in task["resources"]["any_of"]
    )


@pytest.mark.parametrize(
    "fault",
    ["network", "wrapper_sha256", "nodeadm_sha256", "key_region", "role_account"],
)
def test_incomplete_hybrid_approval_refuses_before_provider_work(fault):
    from hybrid_worker_support import descriptor

    selected = replace(
        plan(["us-west-2", "us-east-1"], spot_only=True),
        node_bootstrap=descriptor("000000000002", "us-west-2"),
        network={"approved": True},
    )
    if fault == "network":
        selected = replace(selected, network=None)
    elif fault == "key_region":
        selected.node_bootstrap["hybrid"]["secret_key_arn"] = selected.node_bootstrap[
            "hybrid"
        ]["secret_key_arn"].replace("us-west-2", "us-east-1")
    elif fault == "role_account":
        selected.node_bootstrap["hybrid"]["role_arn"] = selected.node_bootstrap[
            "hybrid"
        ]["role_arn"].replace("000000000002", "000000000003")
    else:
        selected.node_bootstrap["hybrid"].pop(fault)
    with pytest.raises(OperationRefused, match="approved hybrid joining"):
        selected.require_supported_join()


@pytest.mark.parametrize(
    "region,access_type",
    [
        ("us-west-2", "EC2_LINUX"),
        ("us-east-1", "HYBRID_LINUX"),
    ],
)
def test_eks_access_entry_matches_selected_join_path(region, access_type):
    from superplane_executor.provider import require_node_access

    selected = plan(["us-west-2", "us-east-1"], spot_only=True)
    require_node_access(selected, region, {"type": access_type})
    with pytest.raises(OperationRefused, match="EKS prerequisites"):
        require_node_access(selected, region, {"type": "STANDARD"})
    with pytest.raises(OperationRefused, match="EKS prerequisites"):
        require_node_access(selected, region, {})
    with pytest.raises(OperationRefused, match="EKS prerequisites"):
        require_node_access(
            selected,
            region,
            {"type": "EC2_LINUX" if access_type == "HYBRID_LINUX" else "HYBRID_LINUX"},
        )


@pytest.mark.parametrize("spot_only", [True, False])
@pytest.mark.parametrize(
    "operation_kind",
    [
        "launch",
        "deploy",
        "status",
        "run-node-bootstrap",
        "run-node-probe",
        "delete_cluster",
    ],
)
async def test_remote_candidate_refused_before_provider_effects(
    monkeypatch, spot_only, operation_kind
):
    from superplane_executor.provider import Provider

    selected = plan(["us-west-2", "us-east-1"], spot_only=spot_only)
    monkeypatch.setattr(Plan, "read", lambda *_: selected)
    operation = SimpleNamespace(
        job_id="job",
        reservation_state="confirmed",
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id="org",
                workspace_id="workspace",
                attempt_id="attempt",
                fence_token="fence",
            )
        ),
    )
    call = SimpleNamespace(
        operation_id="operation",
        org_id="org",
        workspace_id="workspace",
        job_id="job",
        attempt_id="attempt",
        fence_token="fence",
        operation_kind=operation_kind,
        target=selected.cluster_name,
    )
    provider = object.__new__(Provider)
    provider.registry = SimpleNamespace(
        verify=AsyncMock(return_value=(operation, {}, None, None))
    )
    acquire = Mock(side_effect=AssertionError("no database effect permitted"))
    provider.execution_pool = SimpleNamespace(acquire=acquire)
    provider.sky = SimpleNamespace(submit=AsyncMock())

    outcome, _, _ = await provider(call)

    assert outcome is CallOutcome.UNKNOWN
    if operation_kind == "delete_cluster":
        acquire.assert_called_once()
    else:
        acquire.assert_not_called()
    provider.sky.submit.assert_not_awaited()


@pytest.mark.parametrize("region", ["us-east-1", "eu-west-1"])
def test_native_command_refuses_remote_or_unapproved_instance(region):
    from superplane_executor.node_command import validate_instances

    selected = plan(["us-west-2", "us-east-1"], spot_only=True)
    instance = {
        "InstanceId": "i-" + "a" * 17,
        "SuperplaneRegion": region,
        "Placement": {"AvailabilityZone": region + "a"},
        "State": {"Name": "running"},
        "ImageId": "ami-22222222",
        "IamInstanceProfile": {
            "Arn": "arn:aws:iam::000000000002:instance-profile/approved"
        },
    }
    with pytest.raises(OperationRefused, match="hybrid joining|outside approval"):
        validate_instances(selected, [instance])


def test_existing_controller_plan_keeps_its_market_setting():
    selected = plan(["us-west-2"], spot_only=False)
    selected.require_supported_join()
    task = json.loads(selected.task(operation()))
    assert task["resources"]["use_spot"] is False
    assert "superplane-spot-only" not in task["resources"]["labels"]


@pytest.mark.parametrize("guard", [None, 0, False, "1"])
def test_older_backend_cannot_advertise_spot_allocation(guard):
    from superplane_executor.provider import verify_sky_identity

    selected = plan(["us-west-2"], spot_only=True)
    role = "arn:aws:iam::000000000002:role/approved"
    identity = {
        "version": 1,
        "provider": "aws",
        "account_id": "000000000002",
        "role_arn": role,
        "credential_source": "web_identity",
        "allocation_tags": ["instance", "volume", "network-interface"],
        "regional_binding_guard": 1,
        "capacity_constraints": ["physical_gpu_limit"],
        "spot_guard": guard,
    }
    with pytest.raises(OperationRefused, match="provider identity mismatch"):
        verify_sky_identity(identity, selected, role)
    identity["spot_guard"] = 1
    verify_sky_identity(identity, selected, role)
    identity.pop("spot_guard")
    verify_sky_identity(identity, plan(["us-west-2"], spot_only=False), role)


@pytest.mark.parametrize(
    "fault", [None, "owner", "arch", "state", "version", "name", "root"]
)
def test_simple_bootstrap_requires_aws_published_eks_nvidia_image(fault):
    from superplane_executor.provider import require_native_eks_image

    image = {
        "OwnerId": "602401143452",
        "Architecture": "x86_64",
        "State": "available",
        "RootDeviceType": "ebs",
        "Name": "amazon-eks-node-al2023-x86_64-nvidia-1.33-v20261101",
    }
    if fault:
        key, value = {
            "owner": ("OwnerId", "123456789012"),
            "arch": ("Architecture", "arm64"),
            "state": ("State", "pending"),
            "version": ("Name", "amazon-eks-node-al2023-x86_64-nvidia-1.34-v20261101"),
            "name": ("Name", "custom-ubuntu"),
            "root": ("RootDeviceType", "instance-store"),
        }[fault]
        image[key] = value
        with pytest.raises(OperationRefused):
            require_native_eks_image(image, "1.33")
    else:
        require_native_eks_image(image, "1.33")
