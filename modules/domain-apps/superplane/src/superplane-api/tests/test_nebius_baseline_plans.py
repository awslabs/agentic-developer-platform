"""Real pinned workload invocations fit the existing sealed operation contract."""

import pytest

from workload_baselines.nebius import recommendations, workload
from tests.test_nebius_deployment_plan import nebius_profile, parsed, preview_for


@pytest.mark.parametrize("case", ["gpu", "qwen", "nccl"])
def test_pinned_baseline_fits_complete_v5_plan(case):
    sizing = recommendations(case)
    profile = nebius_profile(count=sizing["node_count"])
    profile["workload"].update(workload(case))
    profile.update(
        {
            k: v
            for k, v in sizing.items()
            if k
            in {"node_count", "cpus", "memory_gb", "disk_size", "batch_parallelism"}
        }
    )
    preview, values = preview_for(profile)
    assert len(preview.request.parameters["controller_plan"]) <= 2000
    plan = parsed(preview, values)
    assert plan.data["workload"]["image"] == workload(case)["image"]
    if case == "nccl":
        assert plan.data["batch_parallelism"] == 2
