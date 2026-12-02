"""Native Sky placement is explicit in approval and carries no regional map."""

import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace as NS
from uuid import uuid4

import pytest
from harness_jobs.identity import OperationRefused
from superplane_executor.provider import launch_overrides
from test_aws_hybrid_plan import profile, preview


def native_profile():
    source = profile()
    source.pop("regions")
    source["accelerators"] = ["H100:1"]
    source["aws_native_placement"] = {
        "version": 1,
        "instance_profile": "existing-native-node",
    }
    return source


@pytest.mark.parametrize("spot", [True, False])
def test_native_plan_leaves_region_image_network_and_instance_type_to_sky(spot):
    source = native_profile()
    if not spot:
        source["aws_native_placement"]["spot"] = False
    result, args, plan = preview(source)
    assert result.request.parameters["controller_regions"] == "[]"
    assert plan.native_aws == source["aws_native_placement"]
    assert not plan.region_bindings
    operation = NS(
        request=result.request,
        grant=NS(
            lease=NS(
                org_id=args["org_id"],
                workspace_id=args["workspace_id"],
                operation_id=str(uuid4()),
                runtime_deadline=datetime.now(UTC) + timedelta(minutes=10),
            )
        ),
    )
    task = json.loads(plan.task(operation))
    resources = task["resources"]
    assert resources["cloud"] == "aws" and resources["use_spot"] is spot
    assert resources["accelerators"] == "H100:1"
    assert (
        not {
            "region",
            "image_id",
            "instance_type",
            "any_of",
            "_cluster_config_overrides",
            "ports",
        }
        & resources.keys()
    )
    assert resources["labels"]["superplane-placement"] == "native-aws-v1"
    assert resources["labels"]["superplane-spot-only"] == str(spot).lower()
    assert resources["labels"]["superplane-profile"] == "existing-native-node"
    assert (
        not {
            "superplane-approved-regions",
            "superplane-region",
            "superplane-image",
            "superplane-vpc",
            "superplane-subnets",
        }
        & resources["labels"].keys()
    )
    assert launch_overrides(plan) == {
        "aws": {"remote_identity": "existing-native-node", "disk_encrypted": True}
    }
    assert plan.join_path(plan.cluster_region) == "hybrid"
    assert plan.resource_reference(
        "instance", "i-0123456789abcdef0", "ap-south-2"
    ).startswith("arn:aws:ec2:ap-south-2:")
    assert [s["operation_kind"] for s in plan.steps].count("launch") == 1
    assert "nodeadm install" in task["setup"] and "activation_code" not in task["setup"]


@pytest.mark.parametrize(
    "change",
    [
        "policy-version",
        "extra-key",
        "no-profile",
        "nine-nodes",
        "regional-mix",
        "no-hybrid",
    ],
)
def test_native_opt_in_cannot_weaken_existing_approval_bounds(change):
    source = native_profile()
    if change == "policy-version":
        source["aws_native_placement"]["version"] = 2
    elif change == "extra-key":
        source["aws_native_placement"]["vpc_name"] = "arbitrary"
    elif change == "no-profile":
        source["aws_native_placement"]["instance_profile"] = ""
    elif change == "nine-nodes":
        source["node_count"] = 9
    elif change == "regional-mix":
        source["regions"] = profile()["regions"]
    else:
        source.pop("hybrid")
    with pytest.raises(OperationRefused):
        preview(source)


@pytest.mark.asyncio
@pytest.mark.parametrize("capability", [None, 0, 1])
async def test_native_api_requires_guard_and_cleanup_capability_before_launch(
    capability,
):
    from unittest.mock import AsyncMock
    from superplane_executor.native_aws_backend import NativeAWSBackend

    _, _, plan = preview(native_profile())
    identity = {
        "version": 1,
        "provider": "aws",
        "account_id": plan.data["provider_account_id"],
        "role_arn": "arn:aws:iam::000000000002:role/connected",
        "credential_source": "web_identity",
        "allocation_tags": ["instance", "volume", "network-interface"],
        "regional_binding_guard": 1,
        "capacity_constraints": ["physical_gpu_limit"],
        "spot_guard": 1,
    }
    if capability is not None:
        identity["native_placement_guard"] = capability
    sky = NS(identity=AsyncMock(return_value=identity))
    backend = NativeAWSBackend(sky, plan, AsyncMock(), identity["role_arn"])
    if capability == 1:
        assert await backend.identity() == identity
    else:
        with pytest.raises(OperationRefused):
            await backend.identity()


@pytest.mark.parametrize(
    "accelerators",
    [
        ["H100:1", "A100:1"],
        [
            "T4:1",
            "T4:4",
            "L4:1",
            "L4:4",
            "L4:8",
            "A10G:1",
            "A10G:4",
            "A10G:8",
            "H100:1",
            "H100:8",
        ],
    ],
)
def test_native_multi_gpu_choices_have_independent_complete_labels(accelerators):
    source = native_profile()
    source["accelerators"] = accelerators
    source["max_gpus_per_node"] = source["physical_gpus"] = max(
        int(choice.rsplit(":", 1)[1]) for choice in accelerators
    )
    result, args, plan = preview(source)
    operation = NS(
        request=result.request,
        grant=NS(
            lease=NS(
                org_id=args["org_id"],
                workspace_id=args["workspace_id"],
                operation_id=str(uuid4()),
                runtime_deadline=datetime.now(UTC) + timedelta(minutes=10),
            )
        ),
    )
    resources = json.loads(plan.task(operation))["resources"]
    assert "labels" not in resources and "accelerators" not in resources
    choices = resources["any_of"]
    assert [choice["accelerators"] for choice in choices] == source["accelerators"]
    assert all(set(choice) == {"accelerators", "labels"} for choice in choices)
    assert choices[0]["labels"] == choices[1]["labels"]
    assert choices[0]["labels"]["superplane-placement"] == "native-aws-v1"
    choices[0]["labels"]["superplane-placement"] = "mutated"
    assert choices[1]["labels"]["superplane-placement"] == "native-aws-v1"


def test_join_path_retains_existing_plan_adapter_protocol():
    from superplane_executor.plan import Plan

    _, _, regional = preview(profile())
    # Existing node command adapters delegate these methods and expose plan data,
    # region bindings and cluster region, without every Plan convenience property.
    adapter = NS(
        data=regional.data,
        region_bindings=regional.region_bindings,
        cluster_region=regional.cluster_region,
    )
    approved_region = regional.region_bindings[0]["region"]
    assert Plan.join_path(adapter, approved_region) == "hybrid"
    with pytest.raises(OperationRefused):
        Plan.join_path(adapter, "ap-south-2")
    adapter.region_bindings = [{"region": adapter.cluster_region}]
    assert Plan.join_path(adapter, adapter.cluster_region) == "native"
    _, _, native = preview(native_profile())
    adapter.data = native.data
    adapter.region_bindings = native.region_bindings
    assert Plan.join_path(adapter, adapter.cluster_region) == "hybrid"
    assert Plan.join_path(adapter, "ap-south-2") == "hybrid"
    with pytest.raises(OperationRefused):
        Plan.join_path(adapter, "not-a-region")


@pytest.mark.parametrize("mode", ["false", 0, None])
def test_native_policy_rejects_non_boolean_purchase_mode(mode):
    source = native_profile()
    source["aws_native_placement"]["spot"] = mode
    with pytest.raises(OperationRefused):
        preview(source)


@pytest.mark.parametrize("spot", [True, False])
def test_native_backend_preserves_approved_mode_in_selected_binding(spot):
    from unittest.mock import AsyncMock
    from superplane_executor.native_aws_backend import NativeAWSBackend
    from test_aws_hybrid_backend import selected

    source = native_profile()
    if not spot:
        source["aws_native_placement"]["spot"] = False
    _, _, plan = preview(source)
    backend = NativeAWSBackend(NS(), plan, AsyncMock(), "role")
    binding = selected()["binding"]
    binding["instance_profile"] = source["aws_native_placement"]["instance_profile"]
    backend.bind(binding)
    assert backend.policy.get("spot", True) is spot
    assert backend.selected.get("spot", True) is spot
    if spot:
        assert "spot" not in backend.policy and "spot" not in backend.selected
