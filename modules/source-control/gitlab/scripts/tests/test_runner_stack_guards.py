import hashlib
import importlib.util
import json
from pathlib import Path
import subprocess
from unittest.mock import patch

import pytest


ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts"


def load(name):
    spec = importlib.util.spec_from_file_location(name.replace("-", "_"), SCRIPT / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


preflight = load("runner-stack-preflight")
plan_guard = load("runner-stack-plan-guard")


@pytest.fixture
def plan():
    return {
        "complete": True,
        "applyable": True,
        "errored": False,
        "variables": {
            "environment": {"value": "dev"},
            "aws_region": {"value": "us-east-1"},
            "platform_state": {"value": {"bucket": "private-bucket", "key": "dev/platform/terraform.tfstate", "region": "us-east-1"}},
            "groups": {"value": {"42": {"token_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:adp/dev/gitlab-runner/42-Ab12Cd"}}},
            "job_endpoints": {"value": {"42": {"gitlab_eni_id": "eni-0123456789abcdef0"}}},
            "runner_chart_archive": {"value": ""},
        },
        "planned_values": {"outputs": {"group_namespaces": {"value": {
            "42": {"manager": "gitlab-runner-42", "jobs": "gitlab-jobs-42"}
        }}}},
        "configuration": {"root_module": {"resources": [
            {"type": "aws_autoscaling_group"}, {"type": "aws_launch_template"}, {"type": "helm_release"},
        ]}},
        "resource_changes": [{"type": "aws_autoscaling_group", "name": "group", "address": 'aws_autoscaling_group.group["42"]',
                              "mode": "managed", "change": {"actions": ["create"]}}],
    }


def check(plan, operation="apply"):
    plan_guard.check_saved_plan(plan, operation, "123456789012", "us-east-1", "private-bucket")


def test_scoped_saved_plan_accepts_approved_runner_resources(plan):
    check(plan)
    plan["resource_changes"][0]["change"]["actions"] = ["delete"]
    check(plan, "destroy")


def test_saved_plan_accepts_real_rendered_resource_inventory(plan, tmp_path):
    with (tmp_path / "render.jsonl").open("w+") as output:
        rendered = subprocess.run(
            ["terraform", "test", "-filter=tests/rendered_config.tftest.hcl", "-json", "-verbose", "-no-color"],
            cwd=ROOT / "runners", stdout=output, stderr=subprocess.PIPE, text=True, timeout=180,
        )
        assert rendered.returncode == 0, rendered.stderr
        output.seek(0)
        inventory = next(event["test_plan"]["resource_changes"] for line in output
                         if (event := json.loads(line)).get("type") == "test_plan")
    plan["resource_changes"] = inventory
    types = {item["type"] for item in inventory if item["mode"] == "managed"}
    assert {"aws_s3_bucket_versioning", "aws_ssm_parameter", "aws_vpc_endpoint",
            "kubernetes_config_map_v1", "kubernetes_resource_quota_v1"} <= types
    check(plan)
    for resource in inventory:
        resource["change"]["actions"] = ["delete"] if resource["mode"] == "managed" else ["no-op"]
    check(plan, "destroy")


def test_unchanged_secret_arn_plan_is_safe_to_apply_for_rotation(plan, tmp_path):
    (tmp_path / "main.tf").write_text('''
variable "token_secret_arn" { type = string }
resource "terraform_data" "rotation" { input = var.token_secret_arn }
output "token_secret_arn" { value = terraform_data.rotation.output }
''')
    (tmp_path / "terraform.tfvars.json").write_text(json.dumps({
        "token_secret_arn": plan["variables"]["groups"]["value"]["42"]["token_secret_arn"],
    }))
    for args in (("init", "-backend=false", "-input=false"), ("apply", "-auto-approve", "-input=false"),
                 ("plan", "-input=false", "-out=rotation.tfplan")):
        subprocess.run(["terraform", *args], cwd=tmp_path, capture_output=True, check=True, timeout=30)
    rendered = subprocess.run(["terraform", "show", "-json", "rotation.tfplan"], cwd=tmp_path,
                              capture_output=True, text=True, check=True, timeout=30)
    unchanged = json.loads(rendered.stdout)
    for field in ("complete", "applyable", "errored", "resource_changes", "output_changes"):
        plan[field] = unchanged[field]
    assert plan["applyable"] is False
    check(plan)
    applied = subprocess.run(["terraform", "apply", "-input=false", "rotation.tfplan"], cwd=tmp_path,
                             capture_output=True, text=True, check=True, timeout=30)
    assert "0 added, 0 changed, 0 destroyed" in applied.stdout


@pytest.mark.parametrize("field,value", [
    ("complete", False), ("errored", True), ("deferred_changes", [{"reason": "deferred_prereq"}]),
    ("applyable", None), ("applyable", "false"),
])
def test_noop_still_requires_complete_error_free_metadata(plan, field, value):
    plan["resource_changes"][0]["change"]["actions"] = ["no-op"]
    plan["applyable"] = False
    plan[field] = value
    with pytest.raises(ValueError, match="complete, executable and error-free"):
        check(plan)


@pytest.mark.parametrize("actions", [["create"], ["update"], ["delete"], ["read"], []])
def test_nonapplyable_output_changes_are_not_noop(plan, actions):
    plan["resource_changes"][0]["change"]["actions"] = ["no-op"]
    plan["applyable"] = False
    plan["output_changes"] = {"output": {"actions": actions}}
    with pytest.raises(ValueError, match="complete, executable and error-free"):
        check(plan)


@pytest.mark.parametrize("change,reason", [
    (lambda plan: plan["variables"]["job_endpoints"]["value"].clear(), "endpoints"),
    (lambda plan: plan["variables"]["job_endpoints"]["value"].update({"43": {"gitlab_eni_id": "eni-0123456789abcdef1"}}), "endpoints"),
    (lambda plan: plan["variables"]["job_endpoints"]["value"]["42"].update(gitlab_eni_id="eni-invalid"), "endpoints"),
    (lambda plan: plan["variables"]["runner_chart_archive"].update(value="unreviewed.tgz"), "runner chart"),
    (lambda plan: plan["planned_values"]["outputs"]["group_namespaces"]["value"]["42"].update(manager="gitlab-runner-43"), "namespaces"),
    (lambda plan: plan["planned_values"]["outputs"]["group_namespaces"]["value"].clear(), "namespaces"),
])
def test_apply_rejects_private_input_or_output_drift(plan, change, reason):
    change(plan)
    with pytest.raises(ValueError, match=reason):
        check(plan)


def test_destroy_does_not_require_apply_only_endpoint_outputs(plan):
    del plan["planned_values"]
    del plan["variables"]["job_endpoints"]
    plan["resource_changes"][0]["change"]["actions"] = ["delete"]
    check(plan, "destroy")



@pytest.mark.parametrize("field,value", [
    ("complete", False), ("applyable", False), ("errored", True),
    ("complete", "true"), ("deferred_changes", [{"reason": "deferred_prereq"}]),
])
@pytest.mark.parametrize("operation", ["apply", "destroy"])
def test_partial_saved_plan_with_plausible_resources_is_refused(plan, field, value, operation):
    plan[field] = value
    with pytest.raises(ValueError, match="complete, executable and error-free"):
        check(plan, operation)


@pytest.mark.parametrize("field", ["complete", "applyable", "errored"])
def test_missing_plan_execution_metadata_is_refused(plan, field):
    del plan[field]
    with pytest.raises(ValueError, match="complete, executable and error-free"):
        check(plan)


@pytest.mark.parametrize("resource_type", ["aws_instance", "aws_vpc", "aws_eks_cluster", "aws_db_instance", "aws_ssm_document"])
@pytest.mark.parametrize("operation,action", [("apply", "create"), ("destroy", "delete")])
def test_no_collateral_instance_or_platform_mutation(plan, resource_type, operation, action):
    plan["resource_changes"][0].update(type=resource_type, address=f"{resource_type}.group", change={"actions": [action]})
    with pytest.raises(ValueError, match="non-runner resource"):
        check(plan, operation)


@pytest.mark.parametrize("field,value", [("environment", "prod"), ("aws_region", "eu-west-1")])
def test_wrong_environment_or_region_is_rejected(plan, field, value):
    plan["variables"][field]["value"] = value
    with pytest.raises(ValueError, match="protected dev region"):
        check(plan)


def test_wrong_platform_state_or_group_secret_account_is_rejected(plan):
    plan["variables"]["platform_state"]["value"]["key"] = "dev/modules/gitlab/terraform.tfstate"
    with pytest.raises(ValueError, match="platform discovery"):
        check(plan)
    plan["variables"]["platform_state"]["value"]["key"] = "dev/platform/terraform.tfstate"
    plan["variables"]["groups"]["value"]["42"]["token_secret_arn"] = "arn:aws:secretsmanager:us-east-1:999999999999:secret:adp/dev/gitlab-runner/42-Ab12Cd"
    with pytest.raises(ValueError, match="wrong account"):
        check(plan)


def test_wrong_group_or_unsafe_replacement_is_rejected(plan):
    plan["variables"]["groups"]["value"]["042"] = plan["variables"]["groups"]["value"].pop("42")
    with pytest.raises(ValueError, match="wrong account"):
        check(plan)
    plan["variables"]["groups"]["value"]["42"] = plan["variables"]["groups"]["value"].pop("042")
    plan["resource_changes"][0]["change"]["actions"] = ["delete", "create"]
    with pytest.raises(ValueError, match="apply cannot destroy"):
        check(plan)


def test_missing_runner_capacity_and_ambiguous_address_are_rejected(plan):
    plan["configuration"]["root_module"]["resources"] = [{"type": "terraform_data"}]
    with pytest.raises(ValueError, match="implementation not present"):
        check(plan)
    plan["configuration"]["root_module"]["resources"] = [{"type": "aws_autoscaling_group"}, {"type": "aws_launch_template"}, {"type": "helm_release"}]
    plan["resource_changes"][0]["address"] = "aws_autoscaling_group.another"
    with pytest.raises(ValueError, match="invalid resource address"):
        check(plan)


def test_preflight_rejects_missing_lock_and_wrong_host_checksum(tmp_path):
    with pytest.raises(preflight.BuildError, match="missing"):
        preflight.check(tmp_path, "us-east-1", "private-bucket")
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates/job-user-data.sh.tftpl").write_bytes(b"host")
    lock = {"host_ami": {"us-east-1": {"image_id": "ami-12345678", "owner_id": "123456789012", "architecture": "x86_64", "bootstrap_sha256": "a" * 64}},
            "fleeting_plugin": {"s3_key": "gitlab-runners/upstream/pinned-plugin", "sha256": "b" * 64}}
    (tmp_path / "versions.lock.json").write_text(json.dumps(lock))
    with patch.object(preflight, "bootstrap_base", return_value="python:3.12.8-slim@sha256:" + "c" * 64), pytest.raises(preflight.BuildError, match="checksum"):
        preflight.check(tmp_path, "us-east-1", "private-bucket")


def test_preflight_accepts_only_verified_local_inputs(tmp_path):
    (tmp_path / "templates").mkdir()
    (tmp_path / "templates/job-user-data.sh.tftpl").write_bytes(b"host")
    lock = {"host_ami": {"us-east-1": {"image_id": "ami-12345678", "owner_id": "123456789012", "architecture": "x86_64", "bootstrap_sha256": hashlib.sha256(b"host").hexdigest()}},
            "fleeting_plugin": {"s3_key": "gitlab-runners/upstream/pinned-plugin", "sha256": "b" * 64}}
    (tmp_path / "versions.lock.json").write_text(json.dumps(lock))
    with patch.object(preflight, "bootstrap_base", return_value="python:3.12.8-slim@sha256:" + "c" * 64):
        preflight.check(tmp_path, "us-east-1", "private-bucket")


def test_workflows_wire_private_preflight_and_same_saved_plan():
    workflows = Path(__file__).resolve().parents[5] / ".github/workflows"
    for operation in ("apply", "destroy"):
        text = (workflows / f"gitlab-runners-{operation}.yml").read_text()
        for required in ("runner-stack-preflight.py", "runner-stack-plan-guard.py " + operation,
                         '"$EXPECTED_ACCOUNT"', '"$EXPECTED_BUCKET"', '"$AWS_REGION"',
                         '"$RUNNER_TEMP/runners.tfplan"', "deployment_guard.py backend"):
            assert required in text
        assert "--auto-approve" not in text
        assert "upload-artifact" not in text
