"""Regional installation candidates preserve the user's workload and target."""

from copy import deepcopy
import importlib.util
from pathlib import Path
import json

import pytest

from tests.test_nebius_deployment_plan import hybrid_fixture
from tests.test_registered_dispatch import registered_scope


def renderer():
    source = Path(__file__).resolve().parents[3] / "installation/aws_hybrid_profiles.py"
    spec = importlib.util.spec_from_file_location("aws_hybrid_profile_renderer", source)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def bindings():
    return {
        region: {
            "region": region,
            "image_ids": [f"ami-{index:017x}"],
            "instance_types": ["g5.xlarge"],
            "vpc_name": f"selected-{region}",
            "vpc_id": f"vpc-{index:017x}",
            "security_group": f"selected-{region}",
            "security_group_id": f"sg-{index:017x}",
            "subnet_ids": [f"subnet-{index:017x}"],
            "instance_profile": "selected-empty-ec2-role",
        }
        for index, region in enumerate(("us-east-1", "eu-west-1"), 1)
    }


def test_two_regions_preserve_workload_sizing_budget_and_eks_target(tmp_path):
    _, _, scope, _, _ = registered_scope(tmp_path)
    base = scope["profile"]
    before = deepcopy(base)
    hybrid = hybrid_fixture(base["plan"]["node_count"])
    candidates = renderer().build_profiles(base, hybrid, bindings(), prefix="workload")
    assert base == before
    assert set(candidates) == {"workload-us-east-1", "workload-eu-west-1"}
    for name, profile in candidates.items():
        plan = profile["plan"]
        assert profile["selector"] == base["selector"]
        for field in (
            "cluster_arn",
            "namespace",
            "credential_reference",
            "workload",
            "model_options",
            "accelerators",
            "physical_gpus",
            "node_count",
            "cpus",
            "memory_gb",
            "max_cost_micros",
            "max_runtime_seconds",
        ):
            assert plan[field] == base["plan"][field]
        assert plan["spot"] is True and plan["bootstrap_mode"] == "skypilot-hybrid"
        assert len(plan["regions"]) == 1
        assert name == "workload-" + plan["regions"][0]["region"]
        assert plan["hybrid"] == hybrid
        assert not {"compute_connection", "node_bootstrap", "network"} & plan.keys()
        assert plan["provider_probe"][0]["instance_type"] == "g5.xlarge"
    # Changing a candidate cannot mutate the others or the original workload.
    candidates["workload-us-east-1"]["plan"]["hybrid"]["gateway"]["port"] = 60000
    assert (
        candidates["workload-eu-west-1"]["plan"]["hybrid"]["gateway"]["port"] == 51820
    )
    assert base == before


def test_rendered_candidates_build_real_remote_hybrid_previews(tmp_path):
    from app.services.registered_dispatch import approved_preview
    from app.services.registered_profiles import render_registered_profiles

    _, handoff, scope, target, _ = registered_scope(tmp_path)
    base = scope["profile"]
    candidates = renderer().build_profiles(
        base, hybrid_fixture(base["plan"]["node_count"]), bindings(), prefix="workload"
    )
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", candidates)
    )
    for profile_id, candidate in candidates.items():
        scope.update(
            profile=candidate, profile_id=profile_id, execution_mode="issue-agent"
        )
        region = candidate["plan"]["regions"][0]["region"]
        handoff["task"]["resources"] = {
            "use_spot": True,
            "any_of": [
                {"cloud": "aws", "region": region, "accelerators": {model: int(count)}}
                for model, count in (
                    choice.rsplit(":", 1)
                    for choice in candidate["plan"]["accelerators"]
                )
            ],
        }
        handoff["operation"].update(
            allowed_regions=[region], join_path_by_region={region: "hybrid"}
        )
        preview = approved_preview(
            handoff,
            target=target,
            name="model-server",
            model_options=candidate["plan"]["model_options"],
            **scope,
        )
        plan = json.loads(preview.request.parameters["controller_plan"])
        assert plan["cluster_arn"] == base["plan"]["cluster_arn"]
        assert (
            json.loads(preview.request.parameters["controller_regions"])[0]["region"]
            == region
        )
        assert preview.request.parameters["registered_bootstrap"] == "skypilot-hybrid"
        steps = json.loads(preview.request.parameters["execution_steps"])
        assert {step["provider"] for step in steps} == {"aws"}
        assert any(step["operation_kind"] == "join-node-0" for step in steps)


def test_multiple_images_require_explicit_selection_from_installed_set(tmp_path):
    _, _, scope, _, _ = registered_scope(tmp_path)
    base = scope["profile"]
    installed = bindings()
    installed["us-east-1"]["image_ids"].append("ami-00000000000000003")
    hybrid = hybrid_fixture(base["plan"]["node_count"])
    with pytest.raises(ValueError, match="Select an installed image_id"):
        renderer().build_profiles(base, hybrid, installed, prefix="workload")
    selected = renderer().build_profiles(
        base,
        hybrid,
        installed,
        prefix="workload",
        selections={"us-east-1": {"image_id": "ami-00000000000000003"}},
    )
    assert selected["workload-us-east-1"]["plan"]["regions"][0]["image_id"].endswith(
        "3"
    )
    with pytest.raises(ValueError, match="Select an installed image_id"):
        renderer().build_profiles(
            base,
            hybrid,
            installed,
            prefix="workload",
            selections={"us-east-1": {"image_id": "ami-fffffffffffffffff"}},
        )


@pytest.mark.parametrize(
    "fault", ["region", "no_subnets", "foreign_account", "secrets"]
)
def test_renderer_refuses_uninstalled_or_mismatched_bindings(tmp_path, fault):
    _, _, scope, _, _ = registered_scope(tmp_path)
    base = deepcopy(scope["profile"])
    installed = bindings()
    if fault == "region":
        installed["us-east-1"]["region"] = "us-west-1"
    elif fault == "no_subnets":
        installed["us-east-1"]["subnet_ids"] = []
    elif fault == "foreign_account":
        base["plan"]["provider_account_id"] = "111111111111"
    else:
        installed["us-east-1"]["secret_access_key"] = "must-not-enter-profile"
    with pytest.raises(ValueError):
        renderer().build_profiles(
            base,
            hybrid_fixture(base["plan"]["node_count"]),
            installed,
            prefix="workload",
        )
