"""Exercise Terraform's typed input conversion and the actual SSM value expression."""

import json
import shutil
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]


@pytest.mark.skipif(shutil.which("terraform") is None, reason="Terraform required")
@pytest.mark.parametrize(
    "operations",
    [
        None,
        {
            "issue": 6,
            "ref": "qualification/repair",
            "base_sha": "a" * 40,
            "paths": ["docs/check.txt"],
            "retry_job_ids": [],
            "acceptance_jobs": ["verify"],
            "allow_merge": True,
            "expires_at": "2099-01-01T00:00:00Z",
        },
    ],
)
def test_registered_scope_survives_terraform_serialization(tmp_path, operations):
    source = (ROOT / "chief-of-staff-flags.tf").read_text()
    declaration = source.split('variable "model_root_bindings" {', 1)[1].split('resource "aws_ssm_parameter" "model_root_bindings" {', 1)[0]
    expression = source.split('resource "aws_ssm_parameter" "model_root_bindings" {', 1)[1].split("  value = ", 1)[1].split("\n}\n", 1)[0]
    (tmp_path / "main.tf").write_text('variable "model_root_bindings" {' + declaration + '\noutput "bindings" {\nvalue = ' + expression + "\n}\n")
    binding = {
        "source": "gitlab",
        "producer_role": "arn:aws:iam::123456789012:role/webhook",
        "tenant_id": "example",
        "personas": ["agent-codex-developer"],
        "project_id": 5,
    }
    if operations is not None:
        binding.update(operations=operations, personas=["agent-codex-operations"])
    (tmp_path / "terraform.tfvars.json").write_text(json.dumps({"model_root_bindings": [binding]}))
    subprocess.run(["terraform", "init", "-backend=false", "-input=false"], cwd=tmp_path, check=True, capture_output=True)
    subprocess.run(["terraform", "plan", "-input=false", "-out=review.tfplan"], cwd=tmp_path, check=True, capture_output=True)
    plan = json.loads(subprocess.check_output(["terraform", "show", "-json", "review.tfplan"], cwd=tmp_path))
    actual = json.loads(plan["planned_values"]["outputs"]["bindings"]["value"])[0]
    assert actual["producer_role"] == binding["producer_role"]
    assert actual["personas"] == binding["personas"]
    if operations is None:
        assert "operations" not in actual
    else:
        assert actual["operations"] == operations
