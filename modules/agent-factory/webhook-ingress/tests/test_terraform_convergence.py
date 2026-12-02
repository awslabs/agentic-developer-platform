"""Plan real resources against synthetic provider readback, without cloud access.

Only neighbouring resource references are replaced with fixture values. The
production item expressions and collector lifecycle are evaluated by Terraform
and the real providers. A local state models DynamoDB's sorted StringSets and
CloudWatch admission annotations; no customer state or provider apply is used.
"""

import copy
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest


INFRA = Path(__file__).resolve().parents[1] / "infra"
RESOURCES = {
    "agent-authority-boundary.tf": ("aws_dynamodb_table_item", "agent_authority_worker"),
    "legacy-identity-lookups.tf": ("aws_dynamodb_table_item", "webhook_identity_lookup"),
    "otel-collector.tf": ("kubernetes_deployment", "otel_collector"),
}
ADMISSION_ANNOTATIONS = {
    prefix + language: "true"
    for prefix in (
        "cloudwatch.aws.amazon.com/auto-annotate-",
        "instrumentation.opentelemetry.io/inject-",
    )
    for language in ("python", "nodejs", "dotnet")
}
EXPECTED_SCOPES = {
    "agent_authority_worker": {
        "credential:list", "credential:proxy", "credential:assume-role",
        "credential:task-session", "credential:raw-read", "credential:materialize",
    },
    "webhook_identity_lookup": {
        "internal:identity:resolve", "internal:installation:resolve", "internal:cross-tenant",
    },
}


@pytest.fixture(scope="module")
def convergence_module(tmp_path_factory):
    directory = tmp_path_factory.mktemp("webhook-convergence")
    terraform = shutil.which("terraform")
    assert terraform, "Terraform is required for offline convergence tests"
    replacements = {
        "local.agent_authority_provisioned": "true",
        "local.legacy_lookup_gateway[0]": '"api123"',
        "data.aws_ssm_parameter.agent_authority_registry[0].value": '"test-registry"',
        "data.aws_ssm_parameter.legacy_lookup_registry[0].value": '"test-registry"',
        "aws_iam_role.agent_authority_worker[0].arn": '"arn:aws:iam::123456789012:role/worker"',
        "aws_iam_role.lambda_execution.arn": '"arn:aws:iam::123456789012:role/webhook"',
        "var.enable_agent_otel": "true",
        "var.aws_region": '"us-east-1"',
        "var.otel_collector_image": '"example.invalid/collector@sha256:' + "a" * 64 + '"',
        "kubernetes_namespace.adp_agents.metadata[0].name": '"adp-agents"',
        "kubernetes_service_account.otel_collector[0].metadata[0].name": '"adot-collector-sa"',
        "kubernetes_config_map.otel_collector_config[0].metadata[0].name": '"adot-config"',
    }
    for filename, (kind, name) in RESOURCES.items():
        # These resource blocks close at column zero; nested blocks do not.
        matches = re.findall(
            rf'^resource "{kind}" "{name}" \{{.*?^\}}',
            (INFRA / filename).read_text(), re.MULTILINE | re.DOTALL,
        )
        assert len(matches) == 1
        block = matches[0]
        for reference, value in replacements.items():
            block = block.replace(reference, value)
        (directory / filename).write_text(block + "\n")
    shutil.copyfile(
        Path(__file__).with_name("fixtures") / "convergence" / "providers.tf",
        directory / "providers.tf",
    )
    env = {
        key: value for key, value in os.environ.items()
        if not key.startswith(("TF_CLI_ARGS", "TF_VAR_", "AWS_", "KUBE_", "TF_LOG"))
        and key not in {"TF_DATA_DIR", "TF_WORKSPACE", "KUBECONFIG"}
    }
    env.update(TF_IN_AUTOMATION="1", AWS_EC2_METADATA_DISABLED="true")

    def run(*args):
        result = subprocess.run(
            [terraform, *args], cwd=directory, env=env, text=True,
            capture_output=True, timeout=240,
        )
        assert result.returncode == 0, result.stdout + result.stderr
        return result.stdout

    run("init", "-backend=false", "-input=false", "-no-color")
    run("plan", "-refresh=false", "-input=false", "-no-color", "-out=create.tfplan")
    initial = json.loads(run("show", "-json", "create.tfplan"))
    state = {
        "version": 4, "terraform_version": initial["terraform_version"], "serial": 1,
        "lineage": "c11f2825-4b0f-45fa-91f4-b9b07e5c7320", "outputs": {}, "resources": [],
    }
    for change in initial["resource_changes"]:
        values = copy.deepcopy(change["change"]["after"])
        kind, name = change["type"], change["name"]
        if kind == "aws_dynamodb_table_item":
            item = json.loads(values["item"])
            assert set(item["credential_scopes"]["SS"]) == EXPECTED_SCOPES[name]
            item["credential_scopes"]["SS"].sort()
            values["item"] = json.dumps(item, separators=(",", ":"), sort_keys=True)
            values["id"] = "test-registry|agent_id|" + item["agent_id"]["S"]
            version, provider = 0, "aws"
        else:
            assert kind == "kubernetes_deployment"
            values["id"] = "adp-agents/adot-collector"
            values["metadata"][0].update(generation=1, resource_version="1", uid="test-collector")
            values["spec"][0]["template"][0]["metadata"][0]["annotations"].update(
                ADMISSION_ANNOTATIONS
            )
            version, provider = 1, "kubernetes"
        state["resources"].append({
            "mode": "managed", "type": kind, "name": name,
            "provider": f'provider["registry.terraform.io/hashicorp/{provider}"]',
            "instances": [{"index_key": 0, "schema_version": version, "attributes": values}],
        })

    def plan_readback(mutate=None):
        current = copy.deepcopy(state)
        if mutate:
            mutate(current)
        path = directory / "readback.tfstate"
        path.write_text(json.dumps(current))
        run("plan", "-refresh=false", "-input=false", "-no-color",
            "-state=readback.tfstate", "-out=readback.tfplan")
        plan = json.loads(run("show", "-json", "readback.tfplan"))
        return {change["address"]: change["change"] for change in plan["resource_changes"]}

    return plan_readback


def test_provider_normalization_and_admission_do_not_rewrite_resources(convergence_module):
    changes = convergence_module()
    assert len(changes) == 3
    assert {address: change["actions"] for address, change in changes.items()} == {
        f"{kind}.{name}[0]": ["no-op"] for kind, name in RESOURCES.values()
    }


@pytest.mark.parametrize("name", EXPECTED_SCOPES)
def test_real_credential_scope_drift_is_repaired(convergence_module, name):
    def remove_scope(state):
        resource = next(r for r in state["resources"] if r["name"] == name)
        values = resource["instances"][0]["attributes"]
        item = json.loads(values["item"])
        item["credential_scopes"]["SS"].pop()
        values["item"] = json.dumps(item)

    change = convergence_module(remove_scope)[f"aws_dynamodb_table_item.{name}[0]"]
    assert change["actions"] == ["update"]
    assert set(json.loads(change["after"]["item"])["credential_scopes"]["SS"]) == EXPECTED_SCOPES[name]


@pytest.mark.parametrize("field", ["image", "resources", "java_opt_out", "other_annotation"])
def test_real_collector_drift_remains_visible(convergence_module, field):
    def change_collector(state):
        resource = next(r for r in state["resources"] if r["name"] == "otel_collector")
        template = resource["instances"][0]["attributes"]["spec"][0]["template"][0]
        if field == "image":
            template["spec"][0]["container"][0]["image"] = "example.invalid/unreviewed:latest"
        elif field == "resources":
            template["spec"][0]["container"][0]["resources"][0]["limits"]["memory"] = "4Gi"
        elif field == "java_opt_out":
            for prefix in ("cloudwatch.aws.amazon.com/auto-annotate-", "instrumentation.opentelemetry.io/inject-"):
                template["metadata"][0]["annotations"][prefix + "java"] = "true"
        else:
            template["metadata"][0]["annotations"]["unexpected.example/setting"] = "true"

    change = convergence_module(change_collector)["kubernetes_deployment.otel_collector[0]"]
    assert change["actions"] == ["update"]
    template = change["after"]["spec"][0]["template"][0]
    annotations = template["metadata"][0]["annotations"]
    assert annotations["cloudwatch.aws.amazon.com/auto-annotate-java"] == "false"
    assert annotations["instrumentation.opentelemetry.io/inject-java"] == "false"
    assert "unexpected.example/setting" not in annotations
    assert template["spec"][0]["container"][0]["resources"][0]["limits"]["memory"] == "512Mi"
    assert template["spec"][0]["container"][0]["image"].endswith("a" * 64)
