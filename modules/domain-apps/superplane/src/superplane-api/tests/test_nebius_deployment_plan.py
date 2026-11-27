"""Nebius capacity stays separate from the registered AWS EKS destination."""

import base64
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import pytest
from harness_jobs.identity import OperationRefused, OperationRequest
from superplane_contracts.registered_profiles import (
    valid_compute_connection,
    valid_nebius_capacity,
)
from superplane_executor.deployment_plan import BATCH_FIELDS, compact, validate_request

from tests.test_controller_deployment_plan import build, profile_fixture


def hybrid_fixture(count=2):
    return {
        "version": 1,
        "role_arn": "arn:aws:iam::000000000002:role/hybrid-node",
        "role_id": "AROA" + "A" * 16,
        "trust_sha256": "a" * 64,
        "nodeadm_version": "v1.0.0",
        "nodeadm_sha256": "b" * 64,
        "kubernetes_version": "1.34",
        "wireguard_version": "1.0.20210914-1ubuntu2",
        "nvidia_toolkit_version": "1.18.0-1",
        "gateway": {
            "instance_id": "i-0123456789abcdef0",
            "eni_id": "eni-0123456789abcdef0",
            "eni_mac": "00:11:22:33:44:55",
            "vpc_cidr": "10.0.0.0/16",
            "endpoint": "192.0.2.10",
            "public_key": base64.b64encode(b"x" * 32).decode(),
            "tunnel_ip": "10.250.0.1",
            "port": 51820,
        },
        "nodes": [
            {
                "gateway_vpc_ip": f"10.0.1.{10 + i}",
                "node_tunnel_ip": f"10.250.0.{2 + i}",
            }
            for i in range(count)
        ],
        "allowed_cidrs": ["10.0.0.0/16", "172.20.0.0/16"],
        "eks_remote_node_cidrs": ["10.250.0.0/24"],
        "nodeadm_validation_skips": ["node-ip-validation", "cni-validation"],
    }


def nebius_profile(spot=False, count=2):
    profile = profile_fixture(uuid4())
    for key in (
        "image_id",
        "instance_type",
        "instance_profile",
        "vpc_name",
        "security_group",
    ):
        profile.pop(key)
    profile.update(
        region="eu-north1",
        accelerators=["H100:1"],
        max_gpus_per_node=1,
        cpus=16,
        memory_gb=64,
        node_count=count,
        physical_gpus=count,
        spot=spot,
        model_options={},
        serving_auth_contract=None,
        hybrid=hybrid_fixture(count),
        compute_connection={
            "provider": "nebius",
            "credential_id": "90000000-0000-0000-0000-000000000001",
            "tenant_id": "tenant-fixture0001",
            "project_id": "project-fixture0001",
        },
    )
    profile["workload"].update(kind="batch", port=None, auth_secret=None)
    return profile


def preview_for(profile=None):
    profile = profile or nebius_profile()
    return build(
        profile,
        model_options={},
        workload_kind="batch",
        batch_options={key: profile["workload"][key] for key in BATCH_FIELDS},
    )


def parsed(preview, values, parameters=None):
    request = (
        preview.request
        if parameters is None
        else OperationRequest(
            action="provision",
            idempotency_key=preview.request.idempotency_key,
            parameters=parameters,
        )
    )
    return validate_request(
        request,
        values["target"],
        org_id=values["org_id"],
        workspace_id=values["workspace_id"],
    )


@pytest.mark.parametrize("spot,count", [(False, 2), (True, 1)])
def test_nebius_plan_task_and_inventory_keep_compute_and_eks_separate(spot, count):
    profile = nebius_profile(spot, count)
    preview, values = preview_for(profile)
    plan = parsed(preview, values)
    assert plan.data["version"] == 5
    assert preview.request.parameters["provider"] == "nebius"
    assert preview.request.parameters["credential_service"] == "aws"
    assert plan.cluster_region == "us-west-2"
    assert plan.region_bindings == ({"region": "eu-north1"},)
    assert plan.join_path("eu-north1") == "hybrid"
    assert plan.hybrid == profile["hybrid"]
    assert plan.network is None
    assert (
        plan.resource_reference("instance", "compute-fixture01", "eu-north1")
        == "nebius://project-fixture0001/eu-north1/instance/compute-fixture01"
    )
    operation = SimpleNamespace(
        request=preview.request,
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                runtime_deadline=datetime.now(UTC) + timedelta(minutes=15),
                org_id=values["org_id"],
                workspace_id=values["workspace_id"],
                operation_id=str(uuid4()),
            )
        ),
    )
    task = json.loads(plan.task(operation))
    assert task["num_nodes"] == count
    assert task["resources"]["cloud"] == "nebius"
    assert task["resources"]["region"] == "eu-north1"
    assert task["resources"]["use_spot"] is spot
    assert task["resources"]["accelerators"] == "H100:1"
    assert task["resources"]["disk_size"] == profile["disk_size"]
    assert task["resources"]["labels"]["superplane-project"] == "project-fixture0001"
    assert "image_id" not in task["resources"]
    assert "nodeadm install 1.34" in task["setup"]
    from superplane_executor.nebius_task import completion_marker

    assert task["setup"].endswith(completion_marker(operation))
    assert task["setup"].index("wg --version") < task["setup"].index(
        "nebius-setup-complete.json"
    )
    assert "activation_code" not in json.dumps(task)
    assert plan.steps[0]["operation_kind"] == "launch"
    assert plan.steps[0]["provider"] == "nebius"
    assert len(plan.steps) == 2 + 5 * count
    assert plan.steps[-1]["operation_kind"] == f"cleanup-node-{count - 1}"
    plan.require_supported_join()


@pytest.mark.parametrize(
    "change",
    [
        "spot",
        "region",
        "connection",
        "bootstrap",
        "mode",
        "retention",
        "steps",
        "target",
        "certificate",
    ],
)
def test_registered_plan_refuses_changed_approval_bindings(change):
    preview, values = preview_for()
    p = dict(preview.request.parameters)
    p.update(
        registered_binding_sha256="a" * 64,
        registered_profile_sha256="b" * 64,
        registered_task_sha256="c" * 64,
        registered_profile_id="nebius-batch",
        registered_regions='["eu-north1"]',
        registered_spot="false",
        registered_deadline_utc="2099-01-01T00:00:00Z",
        registered_retention="cleanup",
        product_run_id="run",
        registered_execution_mode="issue-agent",
        registered_bootstrap="skypilot-hybrid",
    )
    parsed(preview, values, p)
    if change == "spot":
        p["registered_spot"] = "true"
    elif change == "region":
        p["registered_regions"] = '["eu-west1"]'
    elif change == "connection":
        descriptor = json.loads(p["registered_compute_connection"])
        descriptor["project_id"] = "project-another0001"
        p["registered_compute_connection"] = compact(descriptor)
    elif change == "bootstrap":
        p["registered_bootstrap"] = "skypilot-native"
    elif change == "mode":
        p["registered_execution_mode"] = "worker"
    elif change == "retention":
        p["registered_retention"] = "retain"
    elif change == "steps":
        steps = json.loads(p["execution_steps"])
        steps[0]["provider"] = "aws"
        p["execution_steps"] = compact(steps)
    elif change == "target":
        values["target"]["namespace"] = "foreign"
    elif change == "certificate":
        p["controller_certificate_authority"] += "changed"
    with pytest.raises(OperationRefused):
        parsed(preview, values, p)


@pytest.mark.parametrize(
    "change",
    [
        {"spot": "false"},
        {"node_count": 3},
        {"cpus": 2},
        {"memory_gb": 8},
        {"disk_size": 0},
        {"physical_gpus": 1},
        {"accelerators": ["H100:2"]},
        {"region": "us-west-2"},
        {"hybrid": {}},
        {"image_id": "ami-0123456789abcdef0"},
    ],
)
def test_nebius_profile_refuses_unsupported_or_unbounded_capacity(change):
    profile = nebius_profile()
    profile.update(change)
    with pytest.raises(OperationRefused):
        preview_for(profile)


@pytest.mark.parametrize(
    "change",
    [
        {"credential_id": "not-a-uuid"},
        {"provider": "aws"},
        {"secret": "private"},
        {"project_id": "../project"},
    ],
)
def test_compute_descriptor_is_closed_and_public(change):
    descriptor = nebius_profile()["compute_connection"] | change
    assert not valid_compute_connection(descriptor)
    profile = nebius_profile()
    profile["compute_connection"] = descriptor
    assert not valid_nebius_capacity(profile)
    with pytest.raises(OperationRefused):
        preview_for(profile)


def test_resource_reference_refuses_wrong_region_and_path_injection():
    preview, values = preview_for()
    plan = parsed(preview, values)
    for kind, resource, region in [
        ("instance", "compute-fixture01", "us-west-2"),
        ("instance", "../foreign", "eu-north1"),
        ("../instance", "compute-fixture01", "eu-north1"),
    ]:
        with pytest.raises(OperationRefused):
            plan.resource_reference(kind, resource, region)


def test_installed_nebius_gpu_count_is_per_node_before_request_total():
    from superplane_contracts.registered_profiles import valid_profile

    plan = nebius_profile(count=2)
    plan.update(provider="nebius", physical_gpus=1)
    installed = {
        "selector": {
            "aws_account_id": "000000000002",
            "product_id": "product",
            "project_id": "project",
            "credential_reference_id": "cred-fixture",
            "role_arn": "arn:aws:iam::000000000002:role/fixture",
        },
        "plan": plan,
    }
    assert valid_profile(installed)
    plan["physical_gpus"] = 2
    assert not valid_profile(installed)


@pytest.mark.parametrize("parallelism", [1, 2, 0, 3, True, "2"])
def test_optional_nebius_batch_parallelism_is_approval_bound(parallelism):
    from harness_jobs.identity import payload_digest
    from superplane_executor.deployment_plan import build_deployment_preview

    profile = nebius_profile(count=2)
    profile["batch_parallelism"] = parallelism
    if type(parallelism) is not int or parallelism not in (1, 2):
        with pytest.raises(OperationRefused):
            preview_for(profile)
        return
    preview, values = preview_for(profile)
    plan = parsed(preview, values)
    assert plan.data["batch_parallelism"] == parallelism
    # Same allocation, target, workload and envelope; only parallelism changes.
    profile.pop("batch_parallelism")
    original = build_deployment_preview(**values)
    assert payload_digest(preview.request) != payload_digest(original.request)
    assert "batch_parallelism" not in parsed(original, values).data


def test_registered_execution_preserves_optional_batch_parallelism():
    from app.services.registered_dispatch import execution_profile

    plan = nebius_profile(count=2)
    plan.update(provider="nebius", physical_gpus=1, batch_parallelism=2)
    binding = {
        "cluster_arn": plan["cluster_arn"],
        "endpoint": plan["endpoint"],
        "namespace": plan["namespace"],
        "aws_account_id": plan["provider_account_id"],
        "credential_reference_id": plan["credential_reference"]["credential_id"],
    }
    selected = execution_profile({"plan": plan}, binding, plan["cluster_id"])
    assert selected["batch_parallelism"] == 2
    assert selected["physical_gpus"] == 2
    plan.pop("batch_parallelism")
    assert "batch_parallelism" not in execution_profile(
        {"plan": plan}, binding, plan["cluster_id"]
    )


@pytest.mark.parametrize("prerequisite_exit", [0, 1])
def test_setup_marker_is_atomic_scoped_and_only_after_success(
    tmp_path, prerequisite_exit
):
    import subprocess
    from superplane_executor.nebius_task import completion_marker, SETUP_MARKER

    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id="original-org",
                workspace_id="original-workspace",
                operation_id="original-operation",
            )
        ),
        request=SimpleNamespace(parameters={"allocation_id": "original-allocation"}),
    )
    marker = tmp_path / "owned" / "nebius-setup-complete.json"
    command = completion_marker(operation).replace(SETUP_MARKER, str(marker))
    # Local fixture executes the generated writer with no privilege elevation.
    script = (
        'set -eu; sudo() { "$@"; }; (exit ' + str(prerequisite_exit) + ")\n" + command
    )
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert result.returncode == prerequisite_exit
    if prerequisite_exit:
        assert not marker.exists()
    else:
        assert json.loads(marker.read_text()) == {
            "version": 1,
            "status": "complete",
            "org_id": "original-org",
            "workspace_id": "original-workspace",
            "operation_id": "original-operation",
            "allocation_id": "original-allocation",
        }
        assert marker.stat().st_mode & 0o777 == 0o600
        assert marker.parent.stat().st_mode & 0o777 == 0o700
        assert not marker.with_suffix(".tmp").exists()
        repeated = subprocess.run(
            ["bash", "-c", script], capture_output=True, text=True
        )
        assert repeated.returncode != 0


@pytest.mark.parametrize("prerequisite", ["true", "false", "false | true", "exit 7"])
def test_generated_setup_records_terminal_outcome_without_running_past_failure(
    tmp_path, monkeypatch, prerequisite
):
    import subprocess
    from superplane_executor import nebius_task

    operation = SimpleNamespace(
        grant=SimpleNamespace(
            lease=SimpleNamespace(
                org_id="original-org",
                workspace_id="original-workspace",
                operation_id="original-operation",
            )
        ),
        request=SimpleNamespace(parameters={"allocation_id": "original-allocation"}),
    )
    past_failure = tmp_path / "must-not-run"
    monkeypatch.setattr(
        nebius_task, "setup", lambda _: prerequisite + "\ntouch " + str(past_failure)
    )
    directory = tmp_path / "private"
    script = nebius_task.setup_with_marker({}, operation).replace(
        "/var/lib/adp-superplane", str(directory)
    )
    script = 'sudo() { "$@"; }; export -f sudo;\n' + script
    result = subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    failed = prerequisite != "true"
    assert bool(result.returncode) is failed
    assert past_failure.exists() is not failed
    success = directory / "nebius-setup-complete.json"
    failure = directory / "nebius-setup-failed.json"
    assert success.exists() is not failed
    assert failure.exists() is failed
    marker = failure if failed else success
    assert json.loads(marker.read_text()) == {
        "version": 1,
        "status": "failed" if failed else "complete",
        "org_id": "original-org",
        "workspace_id": "original-workspace",
        "operation_id": "original-operation",
        "allocation_id": "original-allocation",
        **({"stage": "setup", "reason": "prerequisite_failed"} if failed else {}),
    }
    assert marker.stat().st_mode & 0o777 == 0o600
    assert directory.stat().st_mode & 0o777 == 0o700
    original = marker.read_bytes()
    subprocess.run(["bash", "-c", script], capture_output=True, text=True)
    assert marker.read_bytes() == original  # Terminal evidence is never overwritten.


@pytest.mark.parametrize("count", [1, 4, 8])
def test_nebius_serving_replicas_reach_task_workload_and_cleanup(count):
    from superplane_executor.workspace import Workspace

    profile = nebius_profile(spot=True, count=count)
    defaults = profile_fixture(uuid4())
    profile["model_options"] = defaults["model_options"] | {"replicas": count}
    profile["workload"] = defaults["workload"]
    profile["serving_auth_contract"] = defaults["serving_auth_contract"]
    preview, values = build(profile)
    plan = parsed(preview, values)
    assert plan.data.get("serving_replicas", 1) == count
    assert len(plan.hybrid["nodes"]) == count
    operation = SimpleNamespace(
        request=preview.request,
        plan_digest="a" * 64,
        grant=SimpleNamespace(
            lease=SimpleNamespace(workspace_id=values["workspace_id"])
        ),
    )
    deployment, service = Workspace.objects(None, operation, values["target"], plan)
    assert deployment["spec"]["replicas"] == count
    assert service["spec"]["selector"] == deployment["spec"]["selector"]["matchLabels"]
    actions = [step["operation_kind"] for step in plan.steps]
    assert "delete_cluster" in actions
    assert all(f"cleanup-node-{i}" in actions for i in range(count))


def test_nebius_gpu_family_is_a_capacity_choice():
    profile = nebius_profile()
    profile["accelerators"] = ["H100:1", "A100:1"]
    preview, values = preview_for(profile)
    assert parsed(preview, values).data["accelerators"] == ["H100:1", "A100:1"]
