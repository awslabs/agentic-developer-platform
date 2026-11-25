"""Render actual GitLab opt-in expressions without providers or live state."""

import importlib.util
import json
import re
import shutil
import subprocess
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location(
    "gitlab_policy_renderer", Path(__file__).with_name("render_engine_command_policies.py")
)
renderer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(renderer)

INFRA = Path(__file__).resolve().parents[1] / "infra"


@pytest.mark.parametrize("enabled,legacy", [(False, False), (False, True), (True, False), (True, True)])
def test_native_ingress_has_no_legacy_secret_container_or_read_permission(tmp_path, enabled, legacy):
    terraform = shutil.which("terraform")
    if terraform is None:
        pytest.skip("Terraform is required to render the actual ingress expressions")
    count = re.search(r'resource "aws_secretsmanager_secret" "gitlab_webhook_secret"\s*\{\s*count\s*=([^\n]+)',
                      (INFRA / "secrets.tf").read_text()).group(1).strip()
    arn = re.search(r'GITLAB_WEBHOOK_SECRET_ARN\s*=([^\n]+)', (INFRA / "gitlab_lambda.tf").read_text()).group(1).strip()
    arn = arn.replace('aws_secretsmanager_secret.gitlab_webhook_secret[0].arn', '"retained-legacy-secret"')
    permission = re.search(r'([A-Za-z0-9_.]+)\s*\?\s*\[\s*\{\s*Sid\s*=\s*"ReadGitLabWebhookSecret"',
                           (INFRA / "iam.tf").read_text()).group(1)
    (tmp_path / "main.tf").write_text(
        (INFRA / "gitlab-automation.tf").read_text()
        + '\nvariable "gitlab_webhook_enabled" {\n type=bool\n default=false\n}\n'
        + f'locals {{\n secret_count={count}\n secret_arn={arn}\n legacy_permission={permission}\n}}\n')
    result = subprocess.run([terraform, "console", "-no-color", f"-var=gitlab_webhook_enabled={str(enabled).lower()}",
                             f"-var=gitlab_legacy_webhook_secret_enabled={str(legacy).lower()}"],
                            input='jsonencode({count=local.secret_count,arn=local.secret_arn,permission=local.legacy_permission})\n',
                            cwd=tmp_path, check=True, capture_output=True, text=True)
    value = json.loads(json.loads(result.stdout))
    assert value == {"count": int(enabled and legacy), "arn": "retained-legacy-secret" if enabled and legacy else "",
                     "permission": enabled and legacy}


@pytest.mark.parametrize(
    "global_policy,project_registry", [(False, False), (True, False), (False, True), (True, True)]
)
@pytest.mark.parametrize("automatic", [False, True])
def test_explicit_registry_only_enables_existing_scoped_producer_policy(
    tmp_path, global_policy, project_registry, automatic
):
    terraform = shutil.which("terraform")
    if terraform is None:
        pytest.skip("Terraform is required to render the actual opt-in expressions")
    source = re.sub(r"^\s*#.*$", "", (INFRA / "pmm-gitlab.tf").read_text(), flags=re.M)
    lambda_source = (INFRA / "gitlab_lambda.tf").read_text()
    declarations, resource = source.split(
        'resource "aws_iam_role_policy" "lambda_gitlab_model_root"', 1
    )
    count = re.search(r"count\s*=\s*([^\n]+)", resource).group(1)
    role = re.search(r"role\s*=\s*([^\n]+)", resource).group(1).strip()
    assert role == "aws_iam_role.lambda_execution.id"
    policy = renderer._policy_expression(
        source, 'resource "aws_iam_role_policy" "lambda_gitlab_model_root"'
    )
    policy = policy.replace(
        "local.work_claim_admission_arn",
        '"arn:aws:execute-api:us-east-1:123456789012:fixture/dev/POST/internal/v1/agent/work/admit"',
    )
    fields = {
        name: re.search(name + r"\s*=\s*([^\n]+)", lambda_source).group(1).strip()
        for name in ("ADP_GITLAB_MODEL_POLICY_ENABLED", "ADP_GITLAB_PROJECT_REGISTRY_ENABLED")
    }
    (tmp_path / "main.tf").write_text(
        declarations
        + '\nvariable "gitlab_automation_table" {\n type = string\n default = ""\n}\n'
        + "\nlocals {\n"
        + f"count = {count}\npolicy = {policy}\n"
        + "\n".join(f"{key} = {value}" for key, value in fields.items())
        + "\n}\n"
    )
    subprocess.run(
        [terraform, "validate", "-no-color"],
        cwd=tmp_path,
        check=True,
        capture_output=True,
        text=True,
    )
    query = "jsonencode({count=local.count,policy=local.policy,global=local.ADP_GITLAB_MODEL_POLICY_ENABLED,registry=local.ADP_GITLAB_PROJECT_REGISTRY_ENABLED})\n"

    def render(flags):
        result = subprocess.run(
            [terraform, "console", "-no-color", *flags],
            input=query,
            cwd=tmp_path,
            check=True,
            capture_output=True,
            text=True,
        )
        return json.loads(json.loads(result.stdout))

    assert render([])["count"] == 0
    value = render(
        [
            f"-var=gitlab_model_policy_enabled={str(global_policy).lower()}",
            f"-var=gitlab_project_registry_enabled={str(project_registry).lower()}",
            f"-var=gitlab_automation_table={'adp-test-gitlab-automation' if automatic else ''}",
        ]
    )
    assert value["count"] == int(global_policy or project_registry or automatic)
    assert value["global"] == str(global_policy).lower()
    assert value["registry"] == str(project_registry).lower()
    assert value["policy"] == {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Action": ["execute-api:Invoke"],
                "Resource": [
                    "arn:aws:execute-api:us-east-1:123456789012:fixture/dev/POST/internal/v1/agent/roots/admit"
                ],
            }
        ],
    }
