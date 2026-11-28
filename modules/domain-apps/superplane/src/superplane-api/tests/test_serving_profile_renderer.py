"""Serving promotion preserves provider identities and existing policy entries."""

from copy import deepcopy
from pathlib import Path
import json

import pytest

from tests.test_aws_hybrid_profile_renderer import renderer
from tests.test_nebius_deployment_plan import hybrid_fixture
from tests.test_registered_dispatch import registered_scope


def test_reusable_single_replica_explicitly_binds_shm_without_changing_legacy():
    from tests.test_controller_deployment_plan import build

    legacy, _ = build()
    reusable, _ = build(reusable_serving=True)
    assert "serving_replicas" not in json.loads(
        legacy.request.parameters["controller_plan"]
    )
    assert (
        json.loads(reusable.request.parameters["controller_plan"])["serving_replicas"]
        == 1
    )


def inputs(tmp_path):
    _, _, scope, _, _ = registered_scope(tmp_path)
    for region in scope["profile"]["plan"]["regions"]:
        region["instance_profile"] = "shared-role"
    base = renderer().build_native_profile(
        scope["profile"], hybrid_fixture(1), prefix="base"
    )["base-native"]
    runtime = deepcopy(base)
    runtime["plan"].update(serving_runtime="vllm", node_count=4)
    runtime["plan"]["hybrid"] = hybrid_fixture(4)
    runtime["plan"]["hybrid"]["wireguard_version"] = "1.0.20210914-1ubuntu4"
    runtime["plan"]["model_options"]["replicas"] = 4
    runtime["plan"]["workload"]["command"] = ["python3", "/opt/adp-serving/serve.py"]
    runtime["plan"]["workload"]["args"] = []
    return {
        "org_id": "org-a",
        "adp_org_id": "adp-a",
        "unrelated": "unchanged",
        "controller_profiles": {
            "version": 1,
            "tenants": {
                "org-a": {
                    "adp_org_id": "adp-a",
                    "workspaces": {},
                    "registered_profiles": {"base": base, "runtime": runtime},
                }
            },
        },
    }, {
        "serving": {
            "capacity_profile": "base",
            "runtime_profile": "runtime",
            "spot": False,
            "accelerators": ["A10G:1", "A10G:4"],
        }
    }


def test_additive_profile_reuses_roster_and_keeps_provider_bootstrap(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from installation.serving_profiles import extend

    environment, recipes = inputs(tmp_path)
    before = deepcopy(environment)
    result = extend(environment, recipes)
    assert environment == before
    profiles = result["controller_profiles"]["tenants"]["org-a"]["registered_profiles"]
    for name in ("base", "runtime"):
        assert (
            profiles[name]
            == before["controller_profiles"]["tenants"]["org-a"]["registered_profiles"][
                name
            ]
        )
    plan = profiles["serving"]["plan"]
    assert plan["hybrid"]["nodes"] == profiles["runtime"]["plan"]["hybrid"]["nodes"]
    assert (
        plan["hybrid"]["wireguard_version"]
        == profiles["base"]["plan"]["hybrid"]["wireguard_version"]
    )
    assert plan["aws_native_placement"]["spot"] is False
    assert plan["workload"] == profiles["runtime"]["plan"]["workload"]
    assert result["unrelated"] == "unchanged"


def test_broad_accelerator_catalogue_passes_registration_discovery(
    tmp_path, monkeypatch
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from installation.serving_profiles import extend
    from app.services.registered_dispatch import validate_registration_profile

    environment, recipes = inputs(tmp_path)
    choices = [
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
    ]
    recipes["serving"]["accelerators"] = choices
    result = extend(environment, recipes)
    profile = result["controller_profiles"]["tenants"]["org-a"]["registered_profiles"][
        "serving"
    ]
    _, _, scope, _, _ = registered_scope(tmp_path)
    validate_registration_profile(
        "org-a",
        scope["operation_id"],
        scope["binding"] | {"name": "gpu-test"},
        "serving",
        profile,
    )
    assert profile["plan"]["accelerators"] == choices
    assert profile["plan"]["max_gpus_per_node"] == 8


def native_serving_request(tmp_path, monkeypatch, spot):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from installation.serving_profiles import extend
    from app.services.registered_profiles import render_registered_profiles

    environment, recipes = inputs(tmp_path)
    recipes["serving"]["spot"] = spot
    profile = extend(environment, recipes)["controller_profiles"]["tenants"]["org-a"][
        "registered_profiles"
    ]["serving"]
    _, handoff, scope, target, _ = registered_scope(tmp_path)
    scope.update(profile=profile, profile_id="serving", execution_mode="issue-agent")
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"serving": profile})
    )
    plan = profile["plan"]
    # Select one suitable accelerator and one node from the reusable catalogue.
    handoff["task"]["num_nodes"] = 1
    handoff["task"]["resources"] = {
        "cloud": "aws",
        "use_spot": spot,
        "accelerators": {"A10G": 1},
        "cpus": f"{plan['cpus']}+",
        "memory": f"{plan['memory_gb']}+",
        "disk_size": plan["disk_size"],
    }
    handoff["operation"].update(spot=spot, allowed_regions=[], join_path_by_region={})
    options = {**plan["model_options"], "replicas": 1}
    return handoff, {
        **scope,
        "target": target,
        "name": "model-server",
        "model_options": options,
    }


@pytest.mark.parametrize("spot", [True, False])
def test_native_serving_preview_keeps_region_discovery_and_purchase_mode(
    tmp_path, monkeypatch, spot
):
    from app.services.registered_dispatch import approved_preview
    from superplane_executor.deployment_plan import validate_request

    handoff, arguments = native_serving_request(tmp_path, monkeypatch, spot)
    preview = approved_preview(handoff, **arguments)
    plan = validate_request(
        preview.request,
        preview.deployment_target,
        org_id=arguments["principal"].org_id,
        workspace_id=arguments["principal"].workspace_id,
    )
    assert plan.native_aws["spot"] is spot
    assert not plan.region_bindings
    assert plan.data["memory_gb"] == arguments["profile"]["plan"]["memory_gb"]
    assert plan.data["node_count"] == 1
    assert plan.join_path("ap-southeast-2") == "hybrid"
    assert plan.join_path(plan.cluster_region) == "hybrid"
    assert json.loads(preview.request.parameters["registered_regions"]) == []
    assert "region" not in preview.deployment_request["planning"]["task"]["resources"]


@pytest.mark.parametrize("field", ["memory", "cpus", "disk_size"])
def test_native_handoff_mismatch_names_setting_and_can_be_corrected(
    tmp_path, monkeypatch, field
):
    from app.services.registered_dispatch import (
        RegisteredDispatchRefused,
        approved_preview,
    )

    handoff, arguments = native_serving_request(tmp_path, monkeypatch, True)
    resources = handoff["task"]["resources"]
    expected = resources[field]
    resources[field] = (
        expected + 1 if field == "disk_size" else f"{int(expected[:-1]) + 64}+"
    )
    with pytest.raises(RegisteredDispatchRefused) as failure:
        approved_preview(handoff, **arguments)
    assert f"planning.task.resources.{field}" in str(failure.value)
    assert f"expected {expected}" in str(failure.value)
    # Correct only the copied host setting; approval/regions/GPU choice stay intact.
    resources[field] = expected
    assert approved_preview(handoff, **arguments).request.action == "provision"


@pytest.mark.parametrize("fault", ["replace", "target", "gateway", "unknown"])
def test_profile_recipe_cannot_replace_existing_or_retarget(
    tmp_path, monkeypatch, fault
):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[3]))
    from installation.serving_profiles import extend

    environment, recipes = inputs(tmp_path)
    runtime = environment["controller_profiles"]["tenants"]["org-a"][
        "registered_profiles"
    ]["runtime"]
    if fault == "replace":
        recipes = {"base": recipes["serving"]}
    elif fault == "target":
        runtime["plan"]["namespace"] = "another"
    elif fault == "gateway":
        runtime["plan"]["hybrid"]["gateway"]["instance_id"] = "i-00000000000000001"
    else:
        recipes["serving"]["role_arn"] = "new-role"
    with pytest.raises(ValueError):
        extend(environment, recipes)


@pytest.mark.parametrize("concurrency", [None, 8])
@pytest.mark.parametrize("gpus,replicas", [(1, 1), (8, 4), (8, 8)])
def test_strands_native_preview_uses_decision_adapter_and_replica_count(
    tmp_path, monkeypatch, concurrency, gpus, replicas
):
    from app.services.registered_dispatch import approved_preview
    from app.services.proxy import create_deployment_manifest
    from app.schemas.proxy import CreateDeploymentRequest
    from superplane_executor.deployment_plan import validate_request

    handoff, arguments = native_serving_request(tmp_path, monkeypatch, True)
    arguments["profile"]["plan"]["serving_runtime"] = "strands-decider"
    arguments["model_options"]["serving_framework"] = "strands-decider"
    arguments["model_options"]["precision"] = "bf16"
    arguments["model_options"]["replicas"] = replicas
    arguments["profile"]["plan"].update(
        accelerators=["H100:1", "H100:8"], physical_gpus=8, max_gpus_per_node=8
    )
    handoff["task"]["resources"]["accelerators"] = {"H100": gpus}
    arguments["profile"]["plan"]["model_options"] = {
        **arguments["model_options"],
        "replicas": 1,
    }
    if concurrency is not None:
        arguments["profile"]["plan"]["workload"]["max_concurrency"] = concurrency
    from app.services.registered_profiles import render_registered_profiles

    arguments["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"serving": arguments["profile"]})
    )
    # Discovery validates the installed template before a request renders it.
    from app.services.registered_dispatch import validate_registration_profile

    validate_registration_profile(
        "org-a",
        arguments["operation_id"],
        arguments["binding"] | {"name": "decision-test"},
        "serving",
        arguments["profile"],
    )
    preview = approved_preview(handoff, **arguments)
    plan = validate_request(
        preview.request,
        preview.deployment_target,
        org_id=arguments["principal"].org_id,
        workspace_id=arguments["principal"].workspace_id,
    )
    assert plan.data["workload"]["command"] == [
        "python3",
        "/opt/adp-serving/strands.py",
    ]
    assert plan.data["serving_replicas"] == replicas
    assert plan.data["node_count"] == 1
    assert plan.data["workload"]["gpu_count"] == 1
    assert plan.data["accelerators"] == [f"H100:{gpus}"]
    argv = plan.data["workload"]["args"]
    if concurrency is None:
        assert "--max-concurrency" not in argv
    else:
        assert argv[argv.index("--max-concurrency") + 1] == str(concurrency)
    assert (
        CreateDeploymentRequest(
            name="decision-test",
            model_name="org/model",
            serving_framework="strands-decider",
        ).serving_framework
        == "strands-decider"
    )
    with pytest.raises(ValueError, match="registered serving profile"):
        create_deployment_manifest(
            "test",
            "org/model",
            serving_framework="strands-decider",
            namespace="tenant",
            workspace_id="workspace-a",
        )
