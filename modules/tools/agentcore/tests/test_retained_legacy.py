"""Offline state-ownership and retired-route safety checks; never load live state."""

import copy
import json
import subprocess
import sys
from pathlib import Path

import pytest

from modules.tools.agentcore.agentcore_tools import legacy_retired
from modules.tools.agentcore.infra.retained_plan import verify


ROOT = Path(__file__).resolve().parents[4]
INFRA = ROOT / "modules/tools/agentcore/infra"
ROLE = "arn:aws:iam::123456789012:role/fictional-existing-worker"
COUNTED = (
    "aws_api_gateway_resource.browser", "aws_api_gateway_method.browser",
    "aws_api_gateway_integration.browser", "aws_lambda_permission.browser",
    "aws_cloudwatch_log_group.browser", "aws_iam_role.browser_gateway",
    "aws_iam_role_policy.browser_gateway", "aws_lambda_function.browser",
    "aws_api_gateway_resource.code_interpreter", "aws_api_gateway_method.code_interpreter",
    "aws_api_gateway_integration.code_interpreter", "aws_lambda_permission.code_interpreter",
    "aws_api_gateway_resource.websearch", "aws_api_gateway_method.websearch",
    "aws_api_gateway_integration.websearch", "aws_lambda_permission.websearch",
)
WORKER = ("browser_worker", "code_interpreter_worker", "websearch_worker")
ADDRESSES = [f"{name}[0]" for name in COUNTED] + [
    f'aws_iam_role_policy.{name}[{json.dumps(ROLE)}]' for name in WORKER]


def snapshot():
    return {"variables": {"retain_legacy_routes": {"value": True},
                          "rest_api_id": {"value": "fictional-api"},
                          "tools_parent_resource_id": {"value": "fictional-parent"},
                          "api_execution_arn": {"value": "arn:aws:execute-api:us-east-1:123456789012:fictional-api"},
                          "stage_name": {"value": "dev"},
                          "worker_role_arns": {"value": [ROLE]}},
            "prior_state": {"values": {"root_module": {"resources": [
                {"address": address, "values": {
                    "id": "fictional-existing", "rest_api_id": "fictional-api",
                    "parent_id": "fictional-parent",
                    "source_arn": "arn:aws:execute-api:us-east-1:123456789012:fictional-api/dev/POST/tools/" +
                                  address.split(".", 1)[1].split("[", 1)[0].replace("_", "-")}}
                for address in ADDRESSES]}}},
            "resource_changes": [{"address": address, "change": {"actions": ["no-op"]}}
                                 for address in ADDRESSES]}


def test_all_nineteen_existing_state_addresses_are_owned_without_mutation():
    assert len(ADDRESSES) == 19
    resources = (INFRA / "retained-legacy.tf").read_text()
    for address in COUNTED:
        resource_type, resource_name = address.split(".")
        assert f'resource "{resource_type}" "{resource_name}"' in resources
    for name in WORKER:
        assert f'resource "aws_iam_role_policy" "{name}"' in resources
    assert resources.count("prevent_destroy = true") == len(ADDRESSES)
    assert 'default     = false' in (INFRA / "retained-legacy-variables.tf").read_text()
    verify(snapshot())


@pytest.mark.parametrize("corruption", [
    lambda data: data["prior_state"]["values"]["root_module"]["resources"].pop(),
    lambda data: data["variables"]["worker_role_arns"].update(value=["arn:aws:iam::123456789012:role/other"]),
    lambda data: data["resource_changes"][0]["change"].update(actions=["create"]),
    lambda data: data["resource_changes"][0]["change"].update(actions=["delete", "create"]),
    lambda data: data["resource_changes"][0]["change"].update(actions=["update"]),
    lambda data: data["variables"]["retain_legacy_routes"].update(value=False),
    lambda data: data["prior_state"]["values"]["root_module"]["resources"][0]["values"].update(id=""),
    lambda data: data["variables"]["tools_parent_resource_id"].update(value="other-parent"),
    lambda data: data["variables"]["api_execution_arn"].update(value="arn:aws:execute-api:us-east-1:123456789012:other"),
])
def test_retention_refuses_missing_identity_new_resource_or_switch_off(corruption):
    fixture = copy.deepcopy(snapshot())
    corruption(fixture)
    with pytest.raises(ValueError, match="Coordinator"):
        verify(fixture)


def test_policy_migration_requires_separate_scoped_owner():
    fixture = snapshot()
    for change in fixture["resource_changes"]:
        if change["address"].startswith("aws_iam_role_policy."):
            change["change"]["actions"] = ["update"]
            with pytest.raises(ValueError, match="scoped worker and legacy-role policy migration"):
                verify(fixture)
            change["change"]["actions"] = ["no-op"]
    fixture["resource_changes"][7]["change"]["actions"] = ["update"]
    verify(fixture)
    source = (INFRA / "retained-legacy.tf").read_text()
    for route in ("browser", "code-interpreter", "websearch"):
        assert f'POST/tools/{route}' in source
    for policy in WORKER:
        policy_source = source.split(f'resource "aws_iam_role_policy" "{policy}"', 1)[1].split("resource ", 1)[0]
        assert 'Effect = "Deny", Action = "execute-api:Invoke"' in policy_source
        assert 'Effect = "Allow"' not in policy_source
    assert 'POST/agent/tools/call' not in source
    assert "ADP_TOOLS_WORKER_ROLES" not in source


@pytest.mark.parametrize("event", [{"resource": "/tools/browser", "httpMethod": "POST"},
                                    {"resource": "/tools/browser", "body": "malformed"},
                                    {}, None])
def test_retained_browser_refuses_without_provider_or_queue_calls(monkeypatch, event):
    monkeypatch.setattr("boto3.client", lambda *args, **kwargs: pytest.fail("called provider"))
    assert legacy_retired.lambda_handler(event, None) == {"statusCode": 404, "body": "Not Found"}


def test_retention_plan_subprocess_refuses_missing_state():
    script = INFRA / "retained_plan.py"

    def check(plan):
        return subprocess.run([sys.executable, str(script), "/dev/stdin"], input=json.dumps(plan),
                              capture_output=True, text=True)

    accepted = check(snapshot())
    assert accepted.returncode == 0, accepted.stderr
    incomplete = snapshot()
    incomplete["prior_state"]["values"]["root_module"]["resources"].pop()
    refused = check(incomplete)
    assert refused.returncode != 0 and "retained routes require all existing" in refused.stderr


@pytest.mark.parametrize("address,attribute,unsafe", [
    ("aws_api_gateway_method.browser[0]", "authorization", "NONE"),
    ("aws_api_gateway_integration.websearch[0]", "uri", "https://foreign.example.invalid/invoke"),
    ("aws_iam_role.browser_gateway[0]", "assume_role_policy", json.dumps({"Statement": [{
        "Effect": "Allow", "Action": "sts:AssumeRole",
        "Principal": {"Service": "ecs-tasks.amazonaws.com"}}]})),
    ("aws_lambda_permission.code_interpreter[0]", "principal", "*"),
])
def test_refreshed_retained_security_drift_blocks_noop_apply(address, attribute, unsafe):
    fixture = snapshot()
    previous = next(entry["values"] for entry in fixture["prior_state"]["values"]["root_module"]["resources"]
                    if entry["address"] == address)
    before = {**previous, attribute: {
        "authorization": "AWS_IAM",
        "uri": "arn:aws:apigateway:us-east-1:lambda:path/2015-03-31/functions/"
               "arn:aws:lambda:us-east-1:123456789012:function:fictional-tools-shared/invocations",
        "assume_role_policy": json.dumps({"Statement": [{"Effect": "Allow", "Action": "sts:AssumeRole",
                                                     "Principal": {"Service": "lambda.amazonaws.com"}}]}),
        "principal": "apigateway.amazonaws.com"}[attribute]}
    after = {**before, attribute: unsafe}
    fixture["resource_drift"] = [{"address": address, "change": {
        "actions": ["update"], "before": before, "after": after}}]
    assert next(entry for entry in fixture["resource_changes"] if entry["address"] == address)["change"]["actions"] == ["no-op"]
    with pytest.raises(ValueError, match="retained .* drift"):
        verify(fixture)


def test_retained_drift_fails_subprocess_while_unrelated_drift_does_not():
    script = INFRA / "retained_plan.py"
    fixture = snapshot()
    drift = {"address": "aws_api_gateway_method.browser[0]", "change": {
        "actions": ["update"], "before": {"authorization": "AWS_IAM"},
        "after": {"authorization": "NONE"}}}
    fixture["resource_drift"] = [drift]
    result = subprocess.run([sys.executable, str(script), "/dev/stdin"], input=json.dumps(fixture),
                            capture_output=True, text=True)
    assert result.returncode != 0 and "retained resource drift" in result.stderr
    drift["address"] = "aws_dynamodb_table.operations[0]"
    result = subprocess.run([sys.executable, str(script), "/dev/stdin"], input=json.dumps(fixture),
                            capture_output=True, text=True)
    assert result.returncode == 0, result.stderr
