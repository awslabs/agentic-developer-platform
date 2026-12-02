"""The installer renders a real approved preview without inventing an EKS binding."""

from copy import deepcopy
import importlib.util
import json
from pathlib import Path
import subprocess

from app.services.registered_dispatch import approved_preview
from app.services.registered_profiles import render_registered_profiles
from tests.test_nebius_deployment_plan import nebius_profile
from tests.test_registered_dispatch import registered_scope


def renderer():
    path = Path(__file__).resolve().parents[3] / "installation/nebius_profile.py"
    spec = importlib.util.spec_from_file_location("nebius_profile_renderer", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_rendered_profile_is_bound_and_builds_indexed_job_preview(tmp_path):
    _, handoff, scope, target, _ = registered_scope(tmp_path)
    original = deepcopy(scope["profile"])
    sample = nebius_profile(count=2)
    generated = renderer().build_profile(
        original,
        sample["compute_connection"],
        sample["hybrid"],
        sample["workload"],
        region="eu-north1",
        node_count=2,
        cpus=16,
        memory_gb=200,
        disk_size=200,
        max_runtime_seconds=900,
        max_cost_micros=500000,
        spot=False,
        batch_parallelism=2,
    )
    assert original == scope["profile"]
    assert generated["selector"] == original["selector"]
    assert (
        generated["plan"]["credential_reference"]
        == original["plan"]["credential_reference"]
    )
    assert (
        not {"image_id", "instance_profile", "network", "node_bootstrap"}
        & generated["plan"].keys()
    )
    scope["profile"] = generated
    scope["execution_mode"] = "issue-agent"
    scope["profile_path"].write_text(
        render_registered_profiles("org-a", "adp-a", {"gpu": generated})
    )
    handoff["task"]["num_nodes"] = 2
    handoff["task"]["resources"] = {
        "cloud": "nebius",
        "region": "eu-north1",
        "use_spot": False,
        "accelerators": {"H100": 1},
    }
    handoff["operation"].update(
        provider="nebius",
        spot=False,
        allowed_regions=["eu-north1"],
        join_path_by_region={"eu-north1": "hybrid"},
    )
    preview = approved_preview(
        handoff, target=target, name="two-ranks", model_options={}, **scope
    )
    assert (
        json.loads(preview.request.parameters["controller_plan"])["batch_parallelism"]
        == 2
    )
    assert preview.request.parameters["max_resource_units"] == "2"
    from superplane_executor.nebius_hybrid_plan import setup

    assert (
        subprocess.run(
            ["bash", "-n"], input=setup(sample["hybrid"]).encode(), capture_output=True
        ).returncode
        == 0
    )
