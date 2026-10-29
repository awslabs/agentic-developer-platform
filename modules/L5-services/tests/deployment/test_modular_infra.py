"""Exercise grouped installation ordering, immutable input and destructive-plan refusal."""

import importlib.util
import json
from pathlib import Path
from types import SimpleNamespace

import pytest


ROOT = Path(__file__).resolve().parents[4]
SPEC = importlib.util.spec_from_file_location("deploy_infra", ROOT / "modules/L5-services/scripts/deploy-infra.py")
deploy = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(deploy)


@pytest.fixture
def campaign(tmp_path, monkeypatch):
    config = {"schema_version": 1, "environment": "test", "account_id": "000000000000",
              "region": "us-east-1", "role_arn": "arn:aws:iam::000000000000:role/deployer",
              "state_bucket": "example-state", "gateway_role_name": "example-gateway",
              "platform": dict.fromkeys(deploy.COMMON, "example"),
              "services": {service: {"worker_factory": "l5_services.runtime:factory", "worker_environment": {}}
                           for service in ["security", "finops"]}}
    path = tmp_path / "config.json"
    path.write_text(json.dumps(config))
    args = SimpleNamespace(action="apply", config=path, services="foundation,security,finops", bucket="example-artifacts",
                           source_sha="a" * 40, wheel_sha256="b" * 64, manifest_version="immutable-version",
                           receipt_dir=tmp_path / "private")
    calls = []
    monkeypatch.setattr(deploy.LIFECYCLE, "identity", lambda *args: calls.append(("identity", args)))
    monkeypatch.setattr(deploy.LIFECYCLE, "manifest_for", lambda *args: ("pinned/workers.zip", "version-1", "digest"))

    def terraform(service, arguments, directory, environment):
        calls.append((service, arguments))
        if arguments[0] == "show":
            return json.dumps({"resource_changes": [{"address": "module.runtime.aws_lambda_function.worker",
                                                    "change": {"actions": ["create"]}}]})
        if arguments[0] == "output":
            return json.dumps({"worker_function_name": {"value": f"{service}-worker"}})
        return ""

    monkeypatch.setattr(deploy, "terraform", terraform)
    return args, config, calls, terraform


def test_campaign_plans_all_selected_roots_before_any_apply(campaign):
    args, _, calls, _ = campaign
    assert deploy.deploy(args) == ["foundation", "security", "finops"]
    commands = [(service, command[0]) for service, command in calls if service != "identity"]
    first_apply = next(index for index, (_, cmd) in enumerate(commands) if cmd == "apply")
    assert [service for service, cmd in commands[:first_apply] if cmd == "plan"] == ["foundation", "security", "finops"]
    for service, command in calls:
        if service != "identity" and command[0] == "apply":
            assert command[-1].endswith(f"/{service}/install.tfplan")
    keys = set()
    for service in ["foundation", "security", "finops"]:
        receipt = json.loads((args.receipt_dir / service / "receipt.json").read_text())
        keys.add(receipt["state_key"])
        assert receipt["result"] == "applied" and receipt["qualification"] == "not_run"
    assert keys == {f"l5-services/test/us-east-1/{s}/terraform.tfstate" for s in ["foundation", "security", "finops"]}


def test_invalid_final_service_inputs_prevent_all_terraform(campaign):
    args, config, calls, _ = campaign
    config["services"]["finops"]["worker_environment"]["L5_WORK_QUEUE_URL"] = "foreign"
    args.config.write_text(json.dumps(config))
    with pytest.raises(ValueError, match="Terraform-owned"):
        deploy.deploy(args)
    assert [service for service, _ in calls] == ["identity"]


def test_destructive_last_plan_prevents_all_applies(campaign, monkeypatch):
    args, _, calls, normal = campaign

    def destructive(service, command, *others):
        if service == "finops" and command[0] == "show":
            return json.dumps({"resource_changes": [{"address": "queue", "change": {"actions": ["delete", "create"]}}]})
        return normal(service, command, *others)

    monkeypatch.setattr(deploy, "terraform", destructive)
    with pytest.raises(ValueError, match="deletes or replaces"):
        deploy.deploy(args)
    assert not any(command[0] == "apply" for _, command in calls)


def test_plan_never_applies(campaign):
    args, _, calls, _ = campaign
    args.action = "plan"
    deploy.deploy(args)
    assert not any(command[0] == "apply" for _, command in calls)


def test_missing_archive_proof_prevents_terraform(campaign, monkeypatch):
    args, _, calls, _ = campaign
    def reject(*_):
        raise ValueError("archive digest mismatch")
    monkeypatch.setattr(deploy.LIFECYCLE, "manifest_for", reject)
    with pytest.raises(ValueError, match="digest mismatch"):
        deploy.deploy(args)
    assert [service for service, _ in calls] == ["identity"]


def test_well_architected_alias_and_duplicate_selection():
    assert deploy.selection("well_architected,foundation,well-architected") == ["foundation", "well-architected"]
    with pytest.raises(ValueError):
        deploy.selection("../gateway")
