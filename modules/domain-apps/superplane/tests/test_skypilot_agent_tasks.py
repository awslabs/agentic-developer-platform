"""Issue constraints reach SkyPilot without an agent picking a machine."""

import importlib.util
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parents[1] / "agent/skills/skypilot/scripts/capacity_task.py"
MODEL_FIXTURE = (
    Path(__file__).parents[1] / "agent/skills/skypilot/references/model-workload.json"
)
REPO_ROOT = Path(__file__).resolve().parents[4]
spec = importlib.util.spec_from_file_location("skypilot_capacity_task", SCRIPT)
builder = importlib.util.module_from_spec(spec)
spec.loader.exec_module(builder)


def task(**overrides):
    return builder.capacity_task(
        **{
            "name": "issue-123-capacity",
            "gpus": ["H100:1", "A100-80GB:1"],
            "nodes": 2,
            "disk_gb": 100,
            "hold_seconds": 900,
            **overrides,
        }
    )


@pytest.mark.parametrize("nodes", [1, 2])
@pytest.mark.parametrize("spot", [False, True])
def test_nebius_handoff_keeps_per_node_gpu_count_and_hybrid_target(nodes, spot):
    capacity = task(
        clouds=["nebius"], region="eu-north1", gpus=["H100:1"], nodes=nodes, spot=spot
    )
    handoff = builder.operation_handoff(
        capacity,
        None,
        workspace="registered-workspace",
        target="existing-eks",
        eks_region="us-east-1",
        budget_usd="20.00",
        deadline_utc="2030-01-01T00:00:00Z",
        retention="cleanup",
        workload_kind="batch",
    )
    assert capacity["num_nodes"] == nodes
    assert capacity["resources"]["accelerators"] == {"H100": 1}
    assert capacity["resources"]["use_spot"] is spot
    assert handoff["operation"]["provider"] == "nebius"
    assert handoff["operation"]["spot"] is spot
    assert handoff["operation"]["allowed_regions"] == ["eu-north1"]
    assert handoff["operation"]["join_path_by_region"] == {"eu-north1": "hybrid"}
    assert handoff["operation"]["budget_usd"] == "20.00"
    assert handoff["status"] == "planned-not-submitted"


def test_nebius_model_planning_preserves_explicit_memory_assumptions():
    assumptions = {
        "parameters_b": 30,
        "weight_bits": 8,
        "kv_cache_gb_per_1024_tokens": 1,
        "context_tokens": 32768,
        "concurrency": 1,
        "runtime_overhead_gb": 10,
        "gpu_memory_gb": {"H100": 80},
    }
    capacity = task(
        clouds=["nebius"],
        region="eu-north1",
        gpus=["H100:1"],
        nodes=1,
        model_requirements=assumptions,
    )
    handoff = builder.operation_handoff(
        capacity,
        assumptions,
        workspace="registered-workspace",
        target="existing-eks",
        eks_region="us-east-1",
        budget_usd="20",
        deadline_utc="2030-01-01T00:00:00Z",
        retention="cleanup",
    )
    assert handoff["sizing"]["required_gpu_memory_gb"] == 72
    assert handoff["model_requirements"] == assumptions
    assert capacity["resources"]["accelerators"] == {"H100": 1}


@pytest.mark.parametrize(
    "changes",
    [
        {"clouds": ["aws", "nebius"], "region": None},
        {"region": "us-east-1"},
        {"region": None},
        {"clouds": ["lambda"], "region": "eu-north1"},
    ],
)
def test_nebius_handoff_refuses_implicit_provider_or_region(changes):
    capacity = task(**{"clouds": ["nebius"], "region": "eu-north1", **changes})
    with pytest.raises(builder.InvalidRequest, match="operation handoff requires"):
        builder.operation_handoff(
            capacity,
            None,
            workspace="registered-workspace",
            target="existing-eks",
            eks_region="us-east-1",
            budget_usd="20",
            deadline_utc="2030-01-01T00:00:00Z",
            retention="cleanup",
            workload_kind="batch",
        )


def staged_skill(tmp_path):
    source = tmp_path / "source"
    shutil.copytree(
        REPO_ROOT / "modules/agent-factory/rules/personas",
        source / "agent-factory/personas",
    )
    shutil.copytree(
        REPO_ROOT / "modules/agent-factory/skills", source / "agent-factory/skills"
    )
    shutil.copytree(SCRIPT.parents[3], source / "domain-apps/superplane/agent")
    stage = tmp_path / "stage"
    subprocess.run(
        [
            "bash",
            str(
                REPO_ROOT / "modules/agent-factory/agent-worker-image/stage-personas.sh"
            ),
            str(source),
            str(stage),
        ],
        check=True,
        capture_output=True,
        text=True,
    )
    installed = tmp_path / "app/skills/skypilot"
    shutil.copytree(stage / "skills/skypilot", installed)
    return installed


def test_fixed_model_sizing_and_aws_spot_alternatives(tmp_path):
    assumptions = json.loads(MODEL_FIXTURE.read_text())
    sizing = builder.model_sizing(**assumptions)
    assert sizing["weights_gb"] == 140
    assert sizing["kv_cache_gb"] == 8
    assert sizing["runtime_overhead_gb"] == 10
    assert sizing["required_gpu_memory_gb"] == 158
    assert sizing["minimum_gpu_count"] == {"H100": 2, "A100-80GB": 2}

    installed = staged_skill(tmp_path)
    installed_script = installed / "scripts/capacity_task.py"
    installed_fixture = installed / "references/model-workload.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed_script),
            "--name",
            "fixture-spot",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--region",
            "us-west-2",
            "--spot",
            "--model-requirements",
            str(installed_fixture),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    payload = json.loads(result.stdout)
    assert payload["resources"]["use_spot"] is True
    assert payload["resources"]["any_of"] == [
        {"accelerators": {gpu: 2}, "cloud": "aws", "region": region}
        for region in ("us-east-1", "us-west-2")
        for gpu in ("H100", "A100-80GB")
    ]
    assert "instance_type" not in result.stdout


def test_installed_planning_handoff_preserves_limits_outside_task(tmp_path):
    installed = staged_skill(tmp_path)
    handoff_path = tmp_path / "handoff.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--region",
            "us-west-2",
            "--spot",
            "--model-requirements",
            str(installed / "references/model-workload.json"),
            "--handoff-output",
            str(handoff_path),
            "--workspace",
            "fixture-workspace",
            "--target",
            "fixture-cluster",
            "--eks-region",
            "us-east-1",
            "--budget-usd",
            "20.00",
            "--deadline-utc",
            "2030-01-01T00:00:00Z",
            "--retention",
            "cleanup",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    task = json.loads(result.stdout)
    handoff = json.loads(handoff_path.read_text())
    assert handoff["status"] == "planned-not-submitted"
    assert handoff["task"] == task
    assert handoff["sizing"]["required_gpu_memory_gb"] == 158
    assert handoff["model_requirements"]["context_tokens"] == 4096
    operation = handoff["operation"]
    assert operation == {
        "workspace": "fixture-workspace",
        "target": "fixture-cluster",
        "eks_region": "us-east-1",
        "provider": "aws",
        "spot": True,
        "allowed_regions": ["us-east-1", "us-west-2"],
        "budget_usd": "20.00",
        "deadline_utc": "2030-01-01T00:00:00Z",
        "retention": "cleanup",
        "join_path_by_region": {"us-east-1": "native", "us-west-2": "hybrid"},
    }
    assert (
        not {"budget_usd", "deadline_utc", "retention", "target", "workspace"}
        & task.keys()
    )


@pytest.mark.parametrize(
    ("kind", "extra", "message"),
    [
        ("batch", [], None),
        (None, [], "serving handoff requires model assumptions"),
        (
            "batch",
            ["--model-requirements", str(MODEL_FIXTURE)],
            "must not include model assumptions",
        ),
        ("batch", ["--budget-usd", "0"], "positive finite amount"),
        ("batch", ["--cloud", "nebius"], "requires AWS Spot and allowed regions"),
    ],
)
def test_installed_batch_handoff_needs_no_model_but_preserves_limits(
    tmp_path, kind, extra, message
):
    installed = staged_skill(tmp_path)
    handoff_path = tmp_path / "handoff.json"
    arguments = [
        sys.executable,
        "-I",
        str(installed / "scripts/capacity_task.py"),
        "--name",
        "cuda-check",
        "--gpu",
        "T4:1",
        "--nodes",
        "1",
        "--disk-gb",
        "80",
        "--hold-seconds",
        "600",
        "--cloud",
        "aws",
        "--region",
        "us-east-1",
        "--spot",
        "--handoff-output",
        str(handoff_path),
        "--workspace",
        "fixture-workspace",
        "--target",
        "fixture-cluster",
        "--eks-region",
        "us-east-1",
        "--budget-usd",
        "10.00",
        "--deadline-utc",
        "2030-01-01T00:00:00Z",
        "--retention",
        "cleanup",
    ]
    if kind is not None:
        arguments.extend(["--workload-kind", kind])
    # Cloud is repeatable, so replace it rather than adding a second provider.
    if extra[:1] == ["--cloud"]:
        arguments[arguments.index("--cloud") + 1] = extra[1]
    else:
        arguments.extend(extra)
    result = subprocess.run(
        arguments, cwd=tmp_path, capture_output=True, text=True, check=False
    )
    if message:
        assert result.returncode != 0
        assert message in result.stderr
        assert not result.stdout
        assert not handoff_path.exists()
        return
    assert result.returncode == 0, result.stderr
    handoff = json.loads(handoff_path.read_text())
    assert set(handoff) == {"status", "task", "operation"}
    assert handoff["status"] == "planned-not-submitted"
    assert handoff["task"] == json.loads(result.stdout)
    assert handoff["task"]["resources"]["accelerators"] == {"T4": 1}
    assert handoff["operation"] == {
        "workspace": "fixture-workspace",
        "target": "fixture-cluster",
        "eks_region": "us-east-1",
        "provider": "aws",
        "spot": True,
        "allowed_regions": ["us-east-1"],
        "budget_usd": "10.00",
        "deadline_utc": "2030-01-01T00:00:00Z",
        "retention": "cleanup",
        "join_path_by_region": {"us-east-1": "native"},
    }


@pytest.mark.parametrize(
    ("changes", "message"),
    [
        ({"--gpu": ["H100:1", "A100-80GB:2"]}, "H100 needs at least 2 GPUs"),
        ({"--cloud": ["nebius"]}, "requires AWS, allowed regions and Spot"),
        ({"--spot": []}, "requires AWS, allowed regions and Spot"),
        ({"--cloud": []}, "a region requires exactly one selected cloud"),
        ({"--region": ["us-east-1", "us-east-1"]}, "regions must be distinct"),
    ],
)
def test_installed_cli_rejects_constraints_without_fallback(tmp_path, changes, message):
    installed = staged_skill(tmp_path)
    options = {
        "--gpu": ["H100:2", "A100-80GB:2"],
        "--cloud": ["aws"],
        "--region": ["us-east-1"],
        "--spot": ["--spot"],
    }
    options.update(changes)
    arguments = [
        sys.executable,
        "-I",
        str(installed / "scripts/capacity_task.py"),
        "--name",
        "fixture-spot",
        "--nodes",
        "1",
        "--disk-gb",
        "100",
        "--hold-seconds",
        "600",
        "--model-requirements",
        str(installed / "references/model-workload.json"),
    ]
    for flag, values in options.items():
        arguments.extend(
            values
            if flag == "--spot"
            else [part for value in values for part in (flag, value)]
        )
    result = subprocess.run(
        arguments, cwd=tmp_path, capture_output=True, text=True, check=False
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert not result.stdout


@pytest.mark.parametrize("body", ["null", "[]", "{}", '{"parameters_b": 70}'])
def test_installed_cli_rejects_missing_model_inputs(tmp_path, body):
    installed = staged_skill(tmp_path)
    bad_model = tmp_path / "bad-model.json"
    bad_model.write_text(body)
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--gpu",
            "H100:2",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--spot",
            "--model-requirements",
            str(bad_model),
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "model requirements must include exactly" in result.stderr
    assert not result.stdout


def test_missing_runtime_refuses_execution_check_without_provider_calls(tmp_path):
    installed = staged_skill(tmp_path)
    handoff = tmp_path / "handoff.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--spot",
            "--model-requirements",
            str(installed / "references/model-workload.json"),
            "--handoff-output",
            str(handoff),
            "--workspace",
            "fixture-workspace",
            "--target",
            "fixture-cluster",
            "--eks-region",
            "us-east-1",
            "--budget-usd",
            "20.00",
            "--deadline-utc",
            "2030-01-01T00:00:00Z",
            "--retention",
            "cleanup",
            "--require-runtime",
        ],
        env={**os.environ, "PATH": str(tmp_path / "no-binaries")},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "SkyPilot CLI unavailable" in result.stderr
    assert not result.stdout
    assert not handoff.exists()


def test_missing_adp_operation_cli_refuses_handoff_without_running_sky(tmp_path):
    installed = staged_skill(tmp_path)
    binaries = tmp_path / "binaries"
    binaries.mkdir()
    sky_binary = binaries / "sky"
    sky_binary.write_text("#!/bin/sh\nexit 51\n")
    sky_binary.chmod(0o755)
    handoff = tmp_path / "handoff.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--spot",
            "--model-requirements",
            str(installed / "references/model-workload.json"),
            "--handoff-output",
            str(handoff),
            "--workspace",
            "fixture-workspace",
            "--target",
            "fixture-cluster",
            "--eks-region",
            "us-east-1",
            "--budget-usd",
            "20.00",
            "--deadline-utc",
            "2030-01-01T00:00:00Z",
            "--retention",
            "cleanup",
            "--require-runtime",
        ],
        env={**os.environ, "PATH": str(binaries)},
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert "ADP CLI unavailable" in result.stderr
    assert not result.stdout
    assert not handoff.exists()


@pytest.mark.parametrize(
    ("budget", "deadline", "message"),
    [
        ("0", "2030-01-01T00:00:00Z", "budget USD must be a positive finite amount"),
        ("NaN", "2030-01-01T00:00:00Z", "budget USD must be a positive finite amount"),
        ("20.00", "not-a-deadline", "deadline must be an ISO UTC timestamp"),
    ],
)
def test_installed_cli_rejects_invalid_operation_limits(
    tmp_path, budget, deadline, message
):
    installed = staged_skill(tmp_path)
    handoff = tmp_path / "handoff.json"
    result = subprocess.run(
        [
            sys.executable,
            "-I",
            str(installed / "scripts/capacity_task.py"),
            "--name",
            "fixture-spot",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
            "--gpu",
            "H100:2",
            "--gpu",
            "A100-80GB:2",
            "--cloud",
            "aws",
            "--region",
            "us-east-1",
            "--spot",
            "--model-requirements",
            str(installed / "references/model-workload.json"),
            "--handoff-output",
            str(handoff),
            "--workspace",
            "fixture-workspace",
            "--target",
            "fixture-cluster",
            "--eks-region",
            "us-east-1",
            "--budget-usd",
            budget,
            "--deadline-utc",
            deadline,
            "--retention",
            "retain",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=False,
    )
    assert result.returncode != 0
    assert message in result.stderr
    assert not result.stdout
    assert not handoff.exists()


def test_requirement_only_request_leaves_placement_to_skypilot():
    result = task(cpus=4, memory_gb=32)
    assert result["num_nodes"] == 2
    resources = result["resources"]
    assert resources["cpus"] == "4+"
    assert resources["memory"] == "32+"
    assert resources["any_of"] == [
        {"accelerators": {"H100": 1}},
        {"accelerators": {"A100-80GB": 1}},
    ]
    for key in ("instance_type", "cloud", "region", "image_id", "ordered"):
        assert key not in json.dumps(resources)
    assert result["run"] == "sleep 900"
    assert not {"setup", "envs", "file_mounts", "workdir", "service"} & result.keys()


def test_allowed_clouds_remain_alternatives_in_one_allocation():
    result = task(clouds=["aws", "nebius"], spot=True)
    resources = result["resources"]
    assert resources["use_spot"] is True
    choices = {
        (item["cloud"], tuple(item["accelerators"].items()))
        for item in resources["any_of"]
    }
    assert choices == {
        (cloud, ((gpu, 1),))
        for cloud in ("aws", "nebius")
        for gpu in ("H100", "A100-80GB")
    }
    assert result["num_nodes"] == 2  # Not multiplied by alternative count.


def test_explicit_mixed_providers_have_distinct_tasks_for_one_eks_workflow():
    aws = task(name="issue-123-aws", clouds=["aws"], region="us-west-2")
    nebius = task(name="issue-123-nebius", clouds=["nebius"], region="eu-north1")
    assert aws["name"] != nebius["name"]
    assert {c["cloud"] for c in aws["resources"]["any_of"]} == {"aws"}
    assert {c["cloud"] for c in nebius["resources"]["any_of"]} == {"nebius"}


@pytest.mark.parametrize(
    "change",
    [
        {"name": "bad;run-command"},
        {"name": "BadName"},
        {"gpus": []},
        {"gpus": ["H100:0"]},
        {"gpus": ["H100:1;uname"]},
        {"gpus": ["H100:1", "H100:1"]},
        {"nodes": 0},
        {"nodes": True},
        {"disk_gb": 0},
        {"hold_seconds": 0},
        {"hold_seconds": 86401},
        {"hold_seconds": "900; true"},
        {"clouds": ["unreviewed"]},
        {"clouds": [{}]},
        {"clouds": ["aws", "aws"]},
        {"region": "us-west-2"},
        {"clouds": ["aws", "nebius"], "region": "us-west-2"},
        {"cpus": 0},
        {"memory_gb": False},
        {"spot": "false"},
    ],
)
def test_invalid_or_ambiguous_constraints_are_refused(change):
    with pytest.raises(builder.InvalidRequest):
        task(**change)


def test_cli_emits_task_json_without_provider_clients(tmp_path):
    result = subprocess.run(
        [
            sys.executable,
            "-I",  # No installed ADP package or current-directory imports needed.
            str(SCRIPT),
            "--name",
            "issue-123",
            "--gpu",
            "H100:1",
            "--nodes",
            "1",
            "--disk-gb",
            "100",
            "--hold-seconds",
            "600",
        ],
        cwd=tmp_path,
        capture_output=True,
        text=True,
        check=True,
    )
    value = json.loads(result.stdout)
    assert value["resources"] == {
        "accelerators": {"H100": 1},
        "disk_size": 100,
        "use_spot": False,
    }
    assert not list(tmp_path.iterdir())


@pytest.mark.parametrize("workload_kind", ["serving", "batch"])
def test_installed_cli_native_aws_spot_handoff_has_no_placement_override(
    tmp_path, workload_kind
):
    installed = staged_skill(tmp_path)
    handoff_path = tmp_path / "native-handoff.json"
    arguments = [
        sys.executable,
        "-I",
        str(installed / "scripts/capacity_task.py"),
        "--name",
        "native-spot",
        "--gpu",
        "H100:2",
        "--gpu",
        "A100-80GB:2",
        "--nodes",
        "1",
        "--disk-gb",
        "100",
        "--hold-seconds",
        "600",
        "--cloud",
        "aws",
        "--spot",
        "--workload-kind",
        workload_kind,
        "--handoff-output",
        str(handoff_path),
        "--workspace",
        "fixture-workspace",
        "--target",
        "fixture-cluster",
        "--eks-region",
        "us-east-1",
        "--budget-usd",
        "20.00",
        "--deadline-utc",
        "2030-01-01T00:00:00Z",
        "--retention",
        "cleanup",
    ]
    if workload_kind == "serving":
        arguments.extend(
            ["--model-requirements", str(installed / "references/model-workload.json")]
        )
    result = subprocess.run(
        arguments, cwd=tmp_path, capture_output=True, text=True, check=True
    )
    capacity = json.loads(result.stdout)
    handoff = json.loads(handoff_path.read_text())
    assert handoff["status"] == "planned-not-submitted"
    assert handoff["task"] == capacity
    assert capacity["resources"]["use_spot"] is True
    assert capacity["resources"]["any_of"] == [
        {"accelerators": {gpu: 2}, "cloud": "aws"} for gpu in ("H100", "A100-80GB")
    ]
    assert (
        not {"region", "image_id", "instance_type", "_cluster_config_overrides"}
        & capacity["resources"].keys()
    )
    assert handoff["operation"] == {
        "workspace": "fixture-workspace",
        "target": "fixture-cluster",
        "eks_region": "us-east-1",
        "provider": "aws",
        "spot": True,
        "allowed_regions": [],
        "join_path_by_region": {},
        "budget_usd": "20.00",
        "deadline_utc": "2030-01-01T00:00:00Z",
        "retention": "cleanup",
    }
    if workload_kind == "serving":
        assert handoff["sizing"]["required_gpu_memory_gb"] == 158
        assert handoff["model_requirements"]["context_tokens"] == 4096
    else:
        assert set(handoff) == {"status", "task", "operation"}
