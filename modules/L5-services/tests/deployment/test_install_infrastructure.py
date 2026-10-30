"""Offline checks that the install step pins published bytes and removes nothing.

The installer turns one immutable publication readback into the Terraform
variables of the reviewed module. These checks prove that it refuses an
unpinned publication, keeps private installation values out of its messages,
hands Terraform the base64 code digest the module requires, installs against
the reviewed locked remote state and stops before any deletion.
"""

import importlib.util
import json
import re
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "modules/L5-services/scripts/deploy-infra.py"
SOURCE = "a" * 40
WHEEL_DIGEST = "b" * 64
ARCHIVE_DIGEST = "c" * 64
BASE64_DIGEST = re.compile(r"^[A-Za-z0-9+/]{43}=$")


def install_module():
    specification = importlib.util.spec_from_file_location("deploy_infra", SCRIPT)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


MODULE = install_module()


def published():
    prefix = f"l5/security/{SOURCE}/{WHEEL_DIGEST}"
    return {
        "source_revision": SOURCE,
        "bucket": "adp-l5-releases",
        "manifest": {"key": f"{prefix}/manifest.json", "version_id": "manifest-version"},
        "artifacts": {
            "wheel": {"key": f"{prefix}/wheel.whl", "version_id": "wheel-version",
                      "sha256": WHEEL_DIGEST},
            "archive": {"key": f"{prefix}/workers.zip", "version_id": "archive-version",
                        "sha256": ARCHIVE_DIGEST},
        },
    }


def private_configuration(**overrides):
    configuration = {
        "vpc_id": "vpc-private-example",
        "private_subnet_ids": ["subnet-private-example"],
        "db_security_group_id": "sg-db-example",
        "endpoint_security_group_id": "sg-endpoint-example",
        "db_port": 5432,
        "permissions_boundary_arn": "arn:aws:iam::123456789012:policy/boundary-example",
        "worker_factory": "l5_services.security.worker:factory",
    }
    configuration.update(overrides)
    return configuration


def test_worker_digest_is_handed_to_terraform_as_base64():
    encoded = MODULE.code_hash(ARCHIVE_DIGEST)
    assert BASE64_DIGEST.match(encoded), encoded
    assert encoded != ARCHIVE_DIGEST
    with pytest.raises(SystemExit):
        MODULE.code_hash("not-a-digest")


def test_install_variables_pin_the_published_archive():
    variables = MODULE.install_variables(
        "security", private_configuration(), published(), "dev")
    archive = published()["artifacts"]["archive"]
    assert variables["worker_artifact_bucket"] == "adp-l5-releases"
    assert variables["worker_artifact_key"] == archive["key"]
    assert variables["worker_artifact_version"] == archive["version_id"]
    assert variables["worker_artifact_sha256"] == MODULE.code_hash(archive["sha256"])
    assert variables["environment"] == "dev"
    for name in MODULE.PRIVATE_VARIABLES:
        assert name in variables


def test_missing_installation_values_report_names_without_values():
    configuration = private_configuration(vpc_id="", permissions_boundary_arn=None)
    with pytest.raises(SystemExit) as refusal:
        MODULE.install_variables("security", configuration, published(), "dev")
    message = str(refusal.value)
    assert "vpc_id" in message and "permissions_boundary_arn" in message
    assert "subnet-private-example" not in message
    assert "sg-db-example" not in message


def test_absent_installation_configuration_is_refused():
    with pytest.raises(SystemExit) as refusal:
        MODULE.install_variables("security", {}, published(), "dev")
    assert "L5_INFRA_CONFIG_JSON" in str(refusal.value)


def test_service_section_overrides_the_shared_installation_object():
    configuration = private_configuration(services={"security": {"vpc_id": "vpc-security"}})
    variables = MODULE.install_variables("security", configuration, published(), "dev")
    assert variables["vpc_id"] == "vpc-security"
    assert "services" not in variables


def test_unpinned_publication_is_refused_before_any_terraform():
    with pytest.raises(SystemExit) as refusal:
        MODULE.publication({})
    message = str(refusal.value)
    for name in ("RELEASE_BUCKET", "ADP_SOURCE_REVISION", "WHEEL_DIGEST", "MANIFEST_VERSION"):
        assert name in message
    with pytest.raises(SystemExit):
        MODULE.publication({
            "RELEASE_BUCKET": "adp-l5-releases", "ADP_SOURCE_REVISION": SOURCE,
            "WHEEL_DIGEST": "not-a-digest", "MANIFEST_VERSION": "manifest-version",
        })


def test_publication_readback_is_used_when_supplied(tmp_path):
    artifacts = tmp_path / "release-artifacts.json"
    artifacts.write_text(json.dumps(published()))
    assert MODULE.publication({}, str(artifacts)) == published()


def test_install_uses_the_reviewed_locked_remote_state():
    arguments = MODULE.backend_arguments("security", "dev", {}, "123456789012")
    rendered = " ".join(arguments)
    assert "-backend-config=bucket=adp-terraform-state-123456789012" in arguments
    assert "-backend-config=key=dev/modules/l5-security/terraform.tfstate" in arguments
    assert "-backend-config=dynamodb_table=adp-terraform-locks" in arguments
    assert "ACCOUNT_ID" not in rendered


def test_unregistered_environment_state_is_refused():
    with pytest.raises(SystemExit) as refusal:
        MODULE.reviewed_backend("security", "no-such-environment")
    assert "l5-security-backend.tfvars" in str(refusal.value)


def test_planned_deletions_are_detected():
    planned = {"resource_changes": [
        {"address": "aws_lambda_function.worker", "change": {"actions": ["update"]}},
        {"address": "aws_sqs_queue.work", "change": {"actions": ["delete", "create"]}},
        {"address": "aws_sqs_queue.dead_letter", "change": {"actions": ["delete"]}},
    ]}
    assert MODULE.removals(planned) == [
        "aws_sqs_queue.work", "aws_sqs_queue.dead_letter"]
    assert MODULE.removals({"resource_changes": []}) == []


def test_public_log_receives_sanitized_error_titles_only():
    output = (
        "│ Error: creating SQS Queue: AccessDenied\n"
        "│   with aws_sqs_queue.work,\n"
        "│   on queues.tf line 4\n"
        "│ Error: creating SQS Queue: AccessDenied\n"
    )
    titles = MODULE.error_titles(output)
    assert titles == ["creating SQS Queue: AccessDenied"]
    assert "queues.tf" not in " ".join(titles)
    assert MODULE.error_titles("terraform exited 1")[0].endswith("private deployment log")


def test_private_receipt_records_the_installed_provenance(monkeypatch):
    monkeypatch.setenv("L5_TARGET_REGION", "us-east-1")
    monkeypatch.setenv("ADP_DEFINITION_REVISION", "d" * 40)
    monkeypatch.setenv("ADP_CORRELATION", "orch:example")
    monkeypatch.setenv("GITHUB_RUN_ID", "4242")
    monkeypatch.setenv("GITHUB_RUN_ATTEMPT", "1")
    recorded = MODULE.receipt(
        "security", "dev", published(), "123456789012", True, {"plan_sha256": "e" * 64})
    assert recorded["service"] == "security"
    assert recorded["environment"] == "dev"
    assert recorded["source_revision"] == SOURCE
    assert recorded["definition_revision"] == "d" * 40
    assert recorded["correlation"] == "orch:example"
    assert recorded["run_id"] == "4242" and recorded["run_attempt"] == "1"
    assert recorded["manifest"] == published()["manifest"]
    assert recorded["artifacts"]["archive"]["version_id"] == "archive-version"
    assert recorded["installed"] is True
    assert recorded["plan_sha256"] == "e" * 64


def test_blocked_receipt_retains_the_resources_that_were_not_removed():
    recorded = MODULE.receipt(
        "security", "dev", published(), "123456789012", False,
        {"retained_resources": ["aws_sqs_queue.dead_letter"]})
    assert recorded["installed"] is False
    assert recorded["retained_resources"] == ["aws_sqs_queue.dead_letter"]


def test_only_reviewed_services_are_installable():
    assert MODULE.DIRECTORIES["security"] == "modules/L5-services/infra/security"
    assert (ROOT / MODULE.DIRECTORIES["security"]).is_dir()
    assert "gateway" not in MODULE.DIRECTORIES
