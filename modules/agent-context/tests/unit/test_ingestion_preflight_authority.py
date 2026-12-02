"""The release refuses an unavailable Gateway before spending an activation."""

import os
import runpy
import subprocess
from pathlib import Path

import pytest
import yaml


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "modules/agent-context/scripts/verify-ingestion-preflight.py"
validate = runpy.run_path(str(SCRIPT))["validate"]


def proof():
    return {
        "ADP_INGESTION_PREFLIGHT_SOURCE": "a" * 40,
        "ADP_INGESTION_PREFLIGHT_AT": "1000",
        "ADP_INGESTION_PREFLIGHT_RUN": "123/2",
        "GITHUB_RUN_ID": "123",
        "GITHUB_RUN_ATTEMPT": "2",
    }


@pytest.mark.parametrize("age", [0, 1, 900])
def test_current_attempt_can_consume_fresh_gateway_result(age):
    validate("a" * 40, proof(), 1000 + age)


@pytest.mark.parametrize(
    "change,now",
    [
        ({"ADP_INGESTION_PREFLIGHT_SOURCE": "b" * 40}, 1000),
        ({"ADP_INGESTION_PREFLIGHT_AT": ""}, 1000),
        ({"ADP_INGESTION_PREFLIGHT_AT": "nan"}, 1000),
        ({"ADP_INGESTION_PREFLIGHT_AT": "1001"}, 1000),
        ({}, 1901),
        ({"ADP_INGESTION_PREFLIGHT_RUN": "124/2"}, 1000),
        ({"ADP_INGESTION_PREFLIGHT_RUN": "123/1"}, 1000),
        ({"GITHUB_RUN_ID": ""}, 1000),
        ({"GITHUB_RUN_ATTEMPT": "0"}, 1000),
    ],
)
def test_missing_stale_and_replayed_results_refuse_cutover(change, now):
    with pytest.raises(ValueError, match="hold activation"):
        validate("a" * 40, proof() | change, now)


def workflow():
    return yaml.safe_load((ROOT / ".github/workflows/agent-context-deploy.yml").read_text())["jobs"]


def test_gateway_probe_owns_correct_identity_and_precedes_all_context_mutations():
    jobs = workflow()
    gate = jobs["verify-ingestion-gateway"]
    deploy = jobs["deploy"]
    assert gate["needs"] == "select-deployment"
    assert "needs.select-deployment.outputs.full_deployment == 'true'" in gate["if"]
    assert gate["environment"].startswith("adp-gateway-deploy-")
    assert deploy["environment"].startswith("adp-context-deploy-")
    assert "verify-ingestion-gateway" in deploy["needs"]
    assert "always()" not in deploy["if"] and "continue-on-error" not in gate
    steps = deploy["steps"]
    names = [step.get("name") for step in steps]
    check = names.index("Verify fresh Gateway ingestion prerequisite before activation")
    for mutation in (
        "Reserve grouped activation before migrations or writers",
        "Deploy ConfigMap",
        "Run DB migrations (in-cluster Job)",
    ):
        assert check < names.index(mutation)
    ingestion = steps[names.index("Deploy Ingestion CronJob + KEDA ScaledJob")]["run"]
    assert ingestion.index("verify-ingestion-preflight.py") < ingestion.index(
        "template_file manifests/ingestion-serviceaccounts.yaml"
    )
    assert "verify_ingestion_control_ready" not in ingestion
    assert all("kubectl -n adp-gateway" not in step.get("run", "") for step in steps)
    trust = next(
        step for step in gate["steps"] if step.get("uses") == "./.github/actions/trusted-deployment"
    )
    assert trust["with"]["role_arn"] == "${{ vars.ADP_DEPLOY_ROLE_ARN }}"
    # Keep the Context namespace boundary intact instead of adding Gateway rights.
    terraform = (ROOT / "platform/automation-infra/context-deployment.tf").read_text()
    assert 'namespaces = ["agent-context"]' in terraform
    assert '"adp-gateway"' not in terraform


@pytest.mark.parametrize("allowed", [False, True])
def test_actual_probe_denial_cannot_publish_success(tmp_path, allowed):
    # Execute the real workflow probe with the actual shell helper. Only AWS and
    # kubectl are replaced: Context authority denies, Gateway authority succeeds.
    binaries = tmp_path / "bin"
    binaries.mkdir()
    log = tmp_path / "kubectl.log"
    aws = binaries / "aws"
    aws.write_text('#!/bin/sh\nif [ "$1" = sts ]; then echo 123456789012; fi\n')
    kubectl = binaries / "kubectl"
    kubectl.write_text(
        '#!/bin/sh\necho "$*" >> "$PROBE_LOG"\nif [ "$PROBE_ALLOWED" != true ]; then echo "Forbidden: Context identity cannot read Gateway" >&2; exit 1; fi\n'
    )
    for path in (aws, kubectl):
        path.chmod(0o755)
    output = tmp_path / "output"
    step = next(
        step
        for step in workflow()["verify-ingestion-gateway"]["steps"]
        if step.get("id") == "readiness"
    )
    result = subprocess.run(
        ["bash", "-c", step["run"]],
        cwd=ROOT,
        text=True,
        capture_output=True,
        env=os.environ
        | {
            "PATH": str(binaries) + os.pathsep + os.environ["PATH"],
            "PROBE_LOG": str(log),
            "PROBE_ALLOWED": str(allowed).lower(),
            "ACCOUNT_ID": "123456789012",
            "ENVIRONMENT": "test",
            "AWS_REGION": "us-east-1",
            "GITHUB_OUTPUT": str(output),
            "GITHUB_RUN_ID": "123",
            "GITHUB_RUN_ATTEMPT": "2",
        },
    )
    calls = log.read_text()
    assert "rollout status deployment/bedrockgateway" in calls
    if allowed:
        assert result.returncode == 0, result.stderr
        assert "exec deployment/bedrockgateway" in calls
        assert "run=123/2" in output.read_text()
    else:
        assert result.returncode != 0 and "Forbidden" in result.stderr
        assert "exec" not in calls and not output.exists()
