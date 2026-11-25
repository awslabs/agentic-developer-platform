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
