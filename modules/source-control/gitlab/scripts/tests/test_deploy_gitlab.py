"""Offline contracts for the optional GitLab install boundary."""

import argparse
import base64
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import gzip
import json
import os
from pathlib import Path
import subprocess
import re
from unittest import mock

import pytest

SCRIPT = Path(__file__).resolve().parents[1] / "deploy-gitlab.py"
spec = importlib.util.spec_from_file_location("deploy_gitlab", SCRIPT)
deploy = importlib.util.module_from_spec(spec)
spec.loader.exec_module(deploy)


def resource(address, before, after, actions=("update",), kind="aws_cloudfront_distribution"):
    return {"address": address, "type": kind, "change": {"actions": list(actions), "before": before, "after": after}}


def distribution():
    return {"id": "existing", "enabled": True, "web_acl_id": "waf-protection", "etag": "old",
            "origin": [{"origin_id": "frontend", "domain_name": "frontend.s3.amazonaws.com"}, {"origin_id": "api", "domain_name": "api.internal"}],
            "ordered_cache_behavior": [{"path_pattern": "/api/*", "target_origin_id": "api", "cache_policy_id": "no-cache"}],
            "default_cache_behavior": [{"target_origin_id": "frontend"}], "aliases": ["demo.example.com"]}


def routed():
    value = distribution()
    value["etag"] = None
    value["origin"].append({"origin_id": "bedrockgw-dev-gitlab-origin", "domain_name": "gitlab.internal"})
    value["ordered_cache_behavior"].append({"path_pattern": "/gitlab/*", "target_origin_id": "bedrockgw-dev-gitlab-origin"})
    return value


def test_routing_only_adds_gitlab_and_preserves_protections():
    plan = {"resource_changes": [resource(deploy.ROUTE, distribution(), routed()), resource(deploy.ORIGIN, None, {}, ("create",), "aws_cloudfront_vpc_origin")]}
    deploy.guard_plan(plan, routing=True)


@pytest.mark.parametrize("field,value", [("web_acl_id", ""), ("aliases", []), ("enabled", False), ("default_cache_behavior", [{"target_origin_id": "gitlab"}])])
def test_routing_rejects_existing_configuration_changes(field, value):
    after = routed()
    after[field] = value
    with pytest.raises(deploy.InstallError, match="outside GitLab"):
        deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, distribution(), after)]}, routing=True)


def test_routing_rejects_deleted_or_unknown_existing_origin():
    after = routed()
    after["origin"] = [after["origin"][-1]]
    with pytest.raises(deploy.InstallError):
        deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, distribution(), after)]}, routing=True)


def test_routing_rejects_unrelated_resource_write():
    with pytest.raises(deploy.InstallError, match="unrelated"):
        deploy.guard_plan({"resource_changes": [resource("aws_ssm_parameter.worker_admission", {}, {}, kind="aws_ssm_parameter")]}, routing=True)


@pytest.mark.parametrize("before_id,after_id", [("", None), (None, ""), ("retained-oac", "retained-oac")])
def test_routing_preserves_known_vpc_oac_absence_or_exact_nonempty_id(before_id, after_id):
    before, after = distribution(), routed()
    before["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=before_id)
    after["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=after_id)
    deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, before, after)]}, routing=True)


@pytest.mark.parametrize("before_id,after_id", [("retained-oac", None), ("retained-oac", ""), ("retained-oac", "replacement-oac"), ("", "new-oac")])
def test_routing_never_normalizes_a_nonempty_oac_change(before_id, after_id):
    before, after = distribution(), routed()
    before["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=before_id)
    after["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=after_id)
    with pytest.raises(deploy.InstallError, match="outside GitLab"):
        deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, before, after)]}, routing=True)


@pytest.mark.parametrize("unknown", [
    {"origin": [{}, {"origin_access_control_id": True}, {}]},
    {"origin": [{}, {"vpc_origin_config": [{"owner_account_id": True}]}, {}]},
    {"ordered_cache_behavior": [{"grpc_config": True}, {}]},
    {"ordered_cache_behavior": [{"grpc_config": [{"enabled": True}]}, {}]},
    {"web_acl_id": True},
])
def test_routing_rejects_unknown_retained_values_even_when_nulls_compare_equal(unknown):
    before, after = distribution(), routed()
    before["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=None)
    after["origin"][1].update(vpc_origin_config=[{"vpc_origin_id": "vo-api"}], origin_access_control_id=None)
    change = resource(deploy.ROUTE, before, after)
    change["change"]["after_unknown"] = unknown
    with pytest.raises(deploy.InstallError, match="unknown"):
        deploy.guard_plan({"resource_changes": [change]}, routing=True)


def test_routing_allows_unknowns_only_in_the_new_gitlab_scope_and_existing_volatile_fields():
    change = resource(deploy.ROUTE, distribution(), routed())
    change["change"]["after_unknown"] = {
        "etag": True, "origin": [{}, {}, {"response_completion_timeout": True}],
    }
    deploy.guard_plan({"resource_changes": [change]}, routing=True)


@pytest.mark.parametrize("field,before_value,after_value", [
    ("default_ttl", 600, 0), ("max_ttl", 3600, 0), ("grpc_config", [{"enabled": True}], [{"enabled": False}]),
    ("trusted_signers", ["retained-signer"], []), ("trusted_key_groups", ["retained-group"], []),
    ("smooth_streaming", True, False), ("response_headers_policy_id", "retained-policy", ""),
    ("realtime_log_config_arn", "retained-log", ""), ("field_level_encryption_id", "retained-encryption", ""),
])
def test_routing_explicit_defaults_cannot_erase_nondefault_behavior(field, before_value, after_value):
    before, after = distribution(), routed()
    before["ordered_cache_behavior"][0][field] = before_value
    after["ordered_cache_behavior"][0][field] = after_value
    with pytest.raises(deploy.InstallError, match="outside GitLab"):
        deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, before, after)]}, routing=True)


@pytest.mark.parametrize("actions", [("delete",), ("delete", "create"), ("create", "delete")])
def test_any_data_delete_or_replacement_is_refused(actions):
    with pytest.raises(deploy.InstallError, match="deletion/replacement"):
        deploy.guard_plan({"resource_changes": [resource("aws_instance.gitlab", {}, {}, actions, "aws_instance")]})


@pytest.mark.parametrize("config", [
    {"account_id": "999999999999"}, {"gateway_role_name": "admin"},
    {"portal_operator_role_arns": ["*"]}, {"backup_enabled": "true"},
    {"root_volume_size": True}, {"gitlab_domain": "bad;touch-file"},
    {"gitlab_package_version": "19.*"}, {"root_volume_size": 20},
    {"backup_schedule": "$(command)"}, {"certificate_arn": "not-an-arn"},
    {"runner_ca_exporter_role_name": "arn:aws:iam::123456789012:role/exporter"},
    {"runner_ca_exporter_role_name": "path/exporter"}, {"runner_ca_exporter_role_name": "a" * 65},
    {"runner_ca_exporter_role_name": "exporter with spaces"}, {"runner_ca_exporter_role_name": None},
])
def test_config_cannot_override_account_bindings_or_inject_commands(config):
    with pytest.raises(deploy.InstallError):
        deploy.validate_config(config, "dev", "us-east-1")


def test_portable_config_is_valid():
    assert deploy.validate_config({"backup_enabled": True, "root_volume_size": 150, "gitlab_package_version": "19.5.1-ce.0"}, "dev", "us-east-1")


CA_CERTIFICATE = "arn:aws:acm:us-east-1:123456789012:certificate/12345678-1234-1234-1234-123456789abc"
CA_IDENTITY = {"role_name": "example-exporter", "role_arn": "arn:aws:iam::123456789012:role/isolated/example-exporter", "role_id": "AROAEXAMPLEEXPORTER", "terraform_owned": False}


def retained_runner_configuration():
    return {"gitlab_package_version": deploy.PACKAGE_VERSION, "certificate_arn": CA_CERTIFICATE,
            "create_private_zone": False, "backup_enabled": True, "backup_retention_days": 120,
            "runner_group_ids": [42], "runner_registrar_role_name": "example-registrar",
            "runner_registrar_admin_role_arns": ["arn:aws:iam::123456789012:role/example-registrar"],
            "runner_manager_role_arns": {"42": "arn:aws:iam::123456789012:role/manager-42"},
            "portal_operator_role_arns": ["arn:aws:iam::123456789012:role/operator"]}


def ca_variables():
    value = deploy.module_configuration(retained_runner_configuration(), {"runner_ca_exporter_role_name": "example-exporter"}, "dev", "us-east-1", "123456789012")
    return {**value, "environment": "dev", "gateway_role_name": "gateway"}


def exporter_plan(*, known=True, actions=("create",)):
    policy = {"Version": "2012-10-17", "Statement": [{"Effect": "Allow", "Action": ["acm:GetCertificate"], "Resource": CA_CERTIFICATE}]}
    change = resource("aws_iam_role_policy.runner_ca_exporter[0]", None,
                      {"role": "example-exporter", "name": "adp-dev-gitlab-runner-ca-exporter", "policy": json.dumps(policy) if known else None}, actions, "aws_iam_role_policy")
    change["name"] = "runner_ca_exporter"
    change["change"]["after_unknown"] = {"policy": not known}
    return {"resource_changes": [change]}


def test_exporter_overlay_preserves_retained_certificate_and_every_runner_binding():
    previous = retained_runner_configuration()
    snapshot = copy.deepcopy(previous)
    merged = deploy.module_configuration(previous, {"runner_ca_exporter_role_name": "example-exporter"}, "dev", "us-east-1", "123456789012")
    assert all(merged[key] == value for key, value in previous.items())
    assert merged["runner_ca_exporter_role_name"] == "example-exporter"
    merged["runner_group_ids"].append(999)
    assert previous == snapshot


def test_exporter_and_certificate_can_be_selected_together_on_first_install():
    merged = deploy.module_configuration({}, {"runner_ca_exporter_role_name": "a" * 64, "certificate_arn": CA_CERTIFICATE}, "dev", "us-east-1", "123456789012")
    assert merged["runner_ca_exporter_role_name"] == "a" * 64
    assert deploy.module_configuration({}, {}, "dev", "us-east-1", "123456789012")["runner_ca_exporter_role_name"] == ""


@pytest.mark.parametrize("environment", ["dev", "test", "prod"])
def test_flow_engine_is_optional_and_only_explicitly_selected_on_first_install(environment):
    default = deploy.module_configuration({}, {}, environment, "us-east-1", "123456789012")
    assert default["flow_engine_role_name"] == ""
    role = f"adp-{environment}-orchestration-tick-role"
    selected = deploy.module_configuration({}, {"flow_engine_role_name": role}, environment, "us-east-1", "123456789012")
    assert selected == {**default, "flow_engine_role_name": role}


def test_flow_engine_selection_survives_repeated_upgrades_with_retained_runner_bindings():
    previous = retained_runner_configuration()
    original = copy.deepcopy(previous)
    selected = deploy.module_configuration(previous, {"flow_engine_role_name": "adp-dev-orchestration-tick-role"}, "dev", "us-east-1", "123456789012")
    assert all(selected[key] == value for key, value in original.items())
    assert previous == original
    for _ in range(3):
        selected = deploy.module_configuration(selected, {}, "dev", "us-east-1", "123456789012")
        assert selected["flow_engine_role_name"] == "adp-dev-orchestration-tick-role"
        assert all(selected[key] == value for key, value in original.items())


@pytest.mark.parametrize("role", [
    "admin", "shared-worker-role", "adp-test-orchestration-tick-role",
    "arn:aws:iam::123456789012:role/adp-dev-orchestration-tick-role",
    "path/adp-dev-orchestration-tick-role", "adp-dev-orchestration-tick-role ", None,
])
@pytest.mark.parametrize("retained", [False, True])
def test_flow_engine_rejects_arbitrary_or_other_environment_roles_in_new_and_retained_config(role, retained):
    selection = {"flow_engine_role_name": role}
    previous = {**retained_runner_configuration(), **selection} if retained else {}
    config = {} if retained else selection
    with pytest.raises(deploy.InstallError, match="flow_engine_role_name"):
        deploy.module_configuration(previous, config, "dev", "us-east-1", "123456789012")


@pytest.mark.parametrize("certificate", ["", CA_CERTIFICATE.replace("us-east-1", "eu-west-1"), CA_CERTIFICATE.replace("123456789012", "999999999999")])
def test_effective_exporter_requires_a_certificate_for_the_same_target(certificate):
    previous = {**retained_runner_configuration(), "certificate_arn": certificate}
    with pytest.raises(deploy.InstallError, match="[Cc]ertificate"):
        deploy.module_configuration(previous, {"runner_ca_exporter_role_name": "example-exporter"}, "dev", "us-east-1", "123456789012")


def test_exporter_selection_does_not_allow_a_package_upgrade():
    with pytest.raises(deploy.InstallError, match="supported upgrade path"):
        deploy.module_configuration(retained_runner_configuration(), {"runner_ca_exporter_role_name": "example-exporter", "gitlab_package_version": "19.6.0-ce.0"}, "dev", "us-east-1", "123456789012")


def test_exporter_discovery_preserves_the_existing_path_and_only_reads_identity():
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": {"RoleName": CA_IDENTITY["role_name"], "Arn": CA_IDENTITY["role_arn"], "RoleId": CA_IDENTITY["role_id"]}}
    assert deploy.discover_ca_exporter(iam, ca_variables(), "123456789012") == CA_IDENTITY
    assert iam.mock_calls == [mock.call.get_role(RoleName="example-exporter")]
    iam.reset_mock()
    assert deploy.discover_ca_exporter(iam, {"runner_ca_exporter_role_name": ""}, "123456789012") is None
    assert not iam.mock_calls


@pytest.mark.parametrize("code", ["NoSuchEntity", "AccessDenied"])
def test_exporter_absence_or_denied_read_never_creates_a_role(code):
    from botocore.exceptions import ClientError
    iam = mock.Mock()
    iam.get_role.side_effect = ClientError({"Error": {"Code": code, "Message": "unavailable"}}, "GetRole")
    with pytest.raises(ClientError):
        deploy.discover_ca_exporter(iam, ca_variables(), "123456789012")
    assert iam.mock_calls == [mock.call.get_role(RoleName="example-exporter")]


@pytest.mark.parametrize("role", [
    {"RoleName": "example-exporter", "Arn": CA_IDENTITY["role_arn"].replace("123456789012", "999999999999"), "RoleId": "identity"},
    {"RoleName": "other-role", "Arn": CA_IDENTITY["role_arn"], "RoleId": "identity"},
    {"RoleName": "example-exporter", "Arn": CA_IDENTITY["role_arn"]},
])
def test_exporter_requires_exact_existing_account_name_and_role_id(role):
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": role}
    with pytest.raises(deploy.InstallError, match="identity differs"):
        deploy.discover_ca_exporter(iam, ca_variables(), "123456789012")


@pytest.mark.parametrize("alias", [
    {"gateway_role_name": "example-exporter"}, {"runner_registrar_role_name": "example-exporter"},
    {"portal_operator_role_arns": [CA_IDENTITY["role_arn"]]},
    {"runner_registrar_admin_role_arns": [CA_IDENTITY["role_arn"]]},
    {"runner_manager_role_arns": {"42": CA_IDENTITY["role_arn"]}},
])
def test_exporter_cannot_alias_a_retained_privileged_or_runner_identity(alias):
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": {"RoleName": CA_IDENTITY["role_name"], "Arn": CA_IDENTITY["role_arn"], "RoleId": CA_IDENTITY["role_id"]}}
    with pytest.raises(deploy.InstallError, match="must be separate"):
        deploy.discover_ca_exporter(iam, {**ca_variables(), **alias}, "123456789012")


@pytest.mark.parametrize("known", [True, False])
def test_exporter_handoff_binds_exact_policy_import_and_preserves_unknowns(known):
    plan = exporter_plan(known=known)
    handoff = deploy.ca_exporter_prerequisite(plan, CA_IDENTITY, "dev")
    assert handoff["existing_role"] == CA_IDENTITY
    assert handoff["import_id"] == "example-exporter:adp-dev-gitlab-runner-ca-exporter"
    assert handoff["policy_materialized"] is known
    assert handoff["after_unknown"]["policy"] is not known
    assert handoff["policy"] == (json.loads(plan["resource_changes"][0]["change"]["after"]["policy"]) if known else None)
    assert handoff["checks"] == [{"action": "iam:PutRolePolicy", "resource": CA_IDENTITY["role_arn"], "context": {}}]
    assert deploy.planned_iam_checks(plan, "123456789012", "dev", "gateway", role_arns={CA_IDENTITY["role_name"]: CA_IDENTITY["role_arn"]}) == handoff["checks"]


def test_exporter_imported_policy_noop_does_not_request_a_write():
    assert deploy.ca_exporter_prerequisite(exporter_plan(actions=("no-op",)), CA_IDENTITY, "dev")["checks"] == []


def test_exporter_policy_cannot_be_handed_off_for_a_different_role():
    plan = exporter_plan()
    plan["resource_changes"][0]["change"]["after"]["role"] = "operator"
    with pytest.raises(deploy.InstallError, match="policy identity differs"):
        deploy.ca_exporter_prerequisite(plan, CA_IDENTITY, "dev")


def test_plan_publishes_exporter_policy_with_saved_plan_inputs_and_original_backend(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    installer.args = argparse.Namespace(env="dev", region="us-east-1")
    installer.variables = ca_variables()
    installer.ca_exporter_role = CA_IDENTITY
    installer.role_arns = {CA_IDENTITY["role_name"]: CA_IDENTITY["role_arn"]}
    installer.account, installer.principal, installer.source = "123456789012", "arn:aws:iam::123456789012:role/operator", "a" * 40
    backend = {"bucket": "adp-terraform-state-123456789012", "key": "dev/modules/gitlab/terraform.tfstate", "region": "us-east-1"}
    deploy.private_json(tmp_path / "backend.json", backend)
    deploy.private_json(tmp_path / "gitlab.tfvars.json", installer.variables)
    def terraform(root, args, label):
        if args[0] == "plan":
            (tmp_path / "gitlab.tfplan").write_text("saved plan")
        return json.dumps(exporter_plan()) if args[0] == "show" else ""
    installer.terraform = mock.Mock(side_effect=terraform)
    installer.client = mock.Mock()
    installer.record = mock.Mock()
    plan = installer.plan_module()
    handoff = json.loads((tmp_path / "ca-exporter-prerequisites.json").read_text())
    assert handoff["backend"] == backend
    assert handoff["source_sha"] == installer.source
    assert handoff["plan_sha256"] == deploy.digest(plan)
    assert handoff["inputs_sha256"] == deploy.digest(tmp_path / "gitlab.tfvars.json")
    assert handoff["existing_role"] == CA_IDENTITY
    assert installer.iam_checks == handoff["checks"]
    assert not any(call.args[1][0] == "apply" for call in installer.terraform.call_args_list)


def test_exporter_recreation_at_same_arn_stops_before_terraform_apply(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work, installer.account, installer.variables = tmp_path, "123456789012", ca_variables()
    installer.ca_exporter_role = CA_IDENTITY
    plan = tmp_path / "plan"
    plan.write_text("approved")
    installer.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": deploy.digest(plan)}}}
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": {"RoleName": CA_IDENTITY["role_name"], "Arn": CA_IDENTITY["role_arn"], "RoleId": "AROAOTHERIDENTITY"}}
    installer.client = mock.Mock(return_value=iam)
    installer.terraform = mock.Mock()
    with pytest.raises(deploy.InstallError, match="changed since planning"):
        installer.apply_module(plan)
    installer.terraform.assert_not_called()
    iam.simulate_principal_policy.assert_not_called()


def test_iam_manifest_keeps_unknown_values_explicit():
    plan = {"resource_changes": [{"address": "aws_iam_role_policy.home_reconciler[0]", "type": "aws_iam_role_policy", "change": {"actions": ["create"], "after": {"policy": None}, "after_unknown": {"policy": True}}}]}
    value = deploy.iam_manifest(plan, "123456789012", "us-east-1", "dev", "arn:aws:iam::123456789012:role/operator")
    assert value["resources"][0]["after_unknown"]["policy"] is True
    assert value["pass_role"] == [{"role_arn": "arn:aws:iam::123456789012:role/adp-dev-gitlab-instance", "service": "ec2.amazonaws.com"}]


def test_plan_only_never_applies_or_seeds_credentials(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    installer.args = argparse.Namespace(dry_run=False, plan_only=True)
    installer.receipt = {}
    installer.discover = mock.Mock()
    installer.plan_module = mock.Mock(return_value=tmp_path / "plan")
    installer.apply_module = mock.Mock()
    installer.bootstrap_host = mock.Mock()
    installer.run()
    installer.discover.assert_called_once()
    installer.plan_module.assert_called_once()
    installer.apply_module.assert_not_called()
    installer.bootstrap_host.assert_not_called()
    assert json.loads((tmp_path / "gitlab-install.json").read_text())["status"] == "planned"


def test_dry_run_does_not_initialize_terraform(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    installer.args = argparse.Namespace(dry_run=True, plan_only=False)
    installer.receipt = {}
    installer.discover = mock.Mock()
    installer.plan_module = mock.Mock()
    installer.run()
    installer.plan_module.assert_not_called()


def test_apply_stops_on_changed_plan(tmp_path):
    installer = object.__new__(deploy.Installer)
    plan = tmp_path / "plan"
    plan.write_text("approved")
    installer.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": deploy.digest(plan)}}}
    plan.write_text("replaced")
    installer.terraform = mock.Mock()
    with pytest.raises(deploy.InstallError, match="Saved module plan changed"):
        installer.apply_module(plan)
    installer.terraform.assert_not_called()


def test_private_receipt_permissions(tmp_path):
    target = tmp_path / "receipt.json"
    deploy.private_json(target, {"status": "planned"})
    assert target.stat().st_mode & 0o777 == 0o600


def test_one_shot_order_activates_only_after_real_checks(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    installer.args = argparse.Namespace(dry_run=False, plan_only=False)
    installer.receipt = {}
    called = []
    for name in ("discover", "plan_module", "apply_module", "bootstrap_host", "route_gateway", "probe_public", "reconcile", "activate"):
        setattr(installer, name, lambda *a, _name=name: called.append(_name))
    installer.run()
    assert called == ["discover", "plan_module", "apply_module", "bootstrap_host", "route_gateway", "probe_public", "reconcile", "activate"]


def test_failed_host_never_routes_or_activates(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    installer.args = argparse.Namespace(dry_run=False, plan_only=False)
    installer.receipt = {}
    for name in ("discover", "plan_module", "apply_module", "route_gateway", "activate"):
        setattr(installer, name, mock.Mock())
    installer.bootstrap_host = mock.Mock(side_effect=deploy.InstallError("host unhealthy"))
    with pytest.raises(deploy.InstallError):
        installer.run()
    installer.route_gateway.assert_not_called()
    installer.activate.assert_not_called()


def test_iam_checks_preserve_policy_and_service_conditions():
    role = resource("aws_iam_role_policy_attachment.ssm", None, {"role": "adp-dev-gitlab-instance", "policy_arn": "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"}, ("create",), "aws_iam_role_policy_attachment")
    role["name"] = "ssm"
    instance = resource("aws_instance.gitlab", None, {}, ("create",), "aws_instance")
    checks = deploy.planned_iam_checks({"resource_changes": [role, instance]}, "123456789012", "dev", "gateway")
    assert checks == [
        {"action": "iam:AttachRolePolicy", "resource": "arn:aws:iam::123456789012:role/adp-dev-gitlab-instance", "context": {"iam:PolicyARN": "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"}},
        {"action": "iam:PassRole", "resource": "arn:aws:iam::123456789012:role/adp-dev-gitlab-instance", "context": {"iam:PassedToService": "ec2.amazonaws.com"}},
    ]


def test_imported_unchanged_iam_needs_no_write_grant():
    unchanged = resource("aws_iam_role.gitlab", {"name": "role"}, {"name": "role"}, ("no-op",), "aws_iam_role")
    assert not deploy.planned_iam_checks({"resource_changes": [unchanged]}, "123456789012", "dev", "gateway")


def backup_registration_plan(service_role_arn=None, actions=("create",)):
    return {"resource_changes": [resource("aws_ssm_maintenance_window_task.gitlab_backup[0]", None,
                                         {"task_type": "RUN_COMMAND", "service_role_arn": service_role_arn},
                                         actions, "aws_ssm_maintenance_window_task")]}


def test_backup_registration_exposes_exact_implicit_ssm_role():
    requirements = deploy.service_linked_requirements(backup_registration_plan(), "123456789012")
    assert requirements == [{"service": "ssm.amazonaws.com", "role_name": "AWSServiceRoleForAmazonSSM",
                             "role_arn": "arn:aws:iam::123456789012:role/aws-service-role/ssm.amazonaws.com/AWSServiceRoleForAmazonSSM",
                             "required_by": ["aws_ssm_maintenance_window_task.gitlab_backup[0]"]}]


@pytest.mark.parametrize("plan", [{"resource_changes": []}, backup_registration_plan(actions=("no-op",)), backup_registration_plan("arn:aws:iam::123456789012:role/existing-task-role")])
def test_no_implicit_role_check_without_default_role_registration(plan):
    assert deploy.service_linked_requirements(plan, "123456789012") == []


def test_absent_service_linked_role_is_a_scoped_creation_prerequisite():
    from botocore.exceptions import ClientError
    requirements = deploy.service_linked_requirements(backup_registration_plan(), "123456789012")
    iam = mock.Mock()
    iam.get_role.side_effect = ClientError({"Error": {"Code": "NoSuchEntity", "Message": "missing"}}, "GetRole")
    proof = deploy.discover_service_linked_roles(iam, requirements)
    assert proof["roles"][0]["exists"] is False
    assert proof["roles"][0]["terraform_owned"] is False
    assert proof["checks"] == [{"action": "iam:CreateServiceLinkedRole", "resource": requirements[0]["role_arn"], "context": {"iam:AWSServiceName": "ssm.amazonaws.com"}}]
    iam.create_service_linked_role.assert_not_called()


def test_present_service_linked_role_still_requires_registration_permission():
    requirements = deploy.service_linked_requirements(backup_registration_plan(), "123456789012")
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": {"Arn": requirements[0]["role_arn"]}}
    proof = deploy.discover_service_linked_roles(iam, requirements)
    assert proof["roles"][0]["exists"] is True
    assert proof["checks"] == [{"action": "iam:CreateServiceLinkedRole", "resource": requirements[0]["role_arn"], "context": {"iam:AWSServiceName": "ssm.amazonaws.com"}}]
    iam.create_service_linked_role.assert_not_called()


def test_denied_service_linked_role_read_is_not_treated_as_absence():
    from botocore.exceptions import ClientError
    iam = mock.Mock()
    iam.get_role.side_effect = ClientError({"Error": {"Code": "AccessDenied", "Message": "denied"}}, "GetRole")
    with pytest.raises(ClientError):
        deploy.discover_service_linked_roles(iam, deploy.service_linked_requirements(backup_registration_plan(), "123456789012"))
    iam.simulate_principal_policy.assert_not_called()
    iam.create_service_linked_role.assert_not_called()


def test_same_name_outside_service_linked_path_is_rejected():
    iam = mock.Mock()
    iam.get_role.return_value = {"Role": {"Arn": "arn:aws:iam::123456789012:role/AWSServiceRoleForAmazonSSM"}}
    with pytest.raises(deploy.InstallError, match="unexpected ARN"):
        deploy.discover_service_linked_roles(iam, deploy.service_linked_requirements(backup_registration_plan(), "123456789012"))


@pytest.mark.parametrize("present,decision,applies", [(False, "allowed", True), (False, "explicitDeny", False), (True, "allowed", True), (True, "implicitDeny", False), (True, "explicitDeny", False)])
def test_service_linked_prerequisite_is_rechecked_before_any_apply(tmp_path, present, decision, applies):
    from botocore.exceptions import ClientError
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    plan = tmp_path / "plan"
    plan.write_text("approved")
    installer.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": deploy.digest(plan)}}}
    installer.principal = "arn:aws:iam::123456789012:role/operator"
    installer.base_iam_checks = []
    installer.required_service_linked_roles = deploy.service_linked_requirements(backup_registration_plan(), "123456789012")
    role_arn = installer.required_service_linked_roles[0]["role_arn"]
    # Planning previously found a missing role. A subsequently supplied role
    # changes inventory but does not bypass SSM registration authorization.
    installer.iam_checks = [{"action": "iam:CreateServiceLinkedRole", "resource": role_arn, "context": {"iam:AWSServiceName": "ssm.amazonaws.com"}}]
    iam = mock.Mock()
    if present:
        iam.get_role.return_value = {"Role": {"Arn": role_arn}}
    else:
        iam.get_role.side_effect = ClientError({"Error": {"Code": "NoSuchEntity", "Message": "missing"}}, "GetRole")
    iam.simulate_principal_policy.return_value = {"EvaluationResults": [{"EvalDecision": decision}]}
    installer.client = mock.Mock(return_value=iam)
    outputs = {"instance_id": {"value": "i-gitlab"}, "backup_bucket_name": {"value": "gitlab-backups"}}
    installer.terraform = mock.Mock(side_effect=["", json.dumps(outputs)])
    installer.record = mock.Mock()
    if applies:
        installer.apply_module(plan)
        assert installer.terraform.call_args_list[0].args[1][0] == "apply"
    else:
        with pytest.raises(deploy.InstallError, match="no infrastructure applied"):
            installer.apply_module(plan)
        installer.terraform.assert_not_called()
    iam.create_service_linked_role.assert_not_called()
    request = iam.simulate_principal_policy.call_args.kwargs
    assert request["ActionNames"] == ["iam:CreateServiceLinkedRole"]
    assert request["ResourceArns"] == [role_arn]
    context = {entry["ContextKeyName"]: entry for entry in request["ContextEntries"]}
    assert context["iam:AWSServiceName"] == {"ContextKeyName": "iam:AWSServiceName", "ContextKeyValues": ["ssm.amazonaws.com"], "ContextKeyType": "string"}
    assert context["aws:CurrentTime"]["ContextKeyType"] == "date"
    inventory = json.loads((tmp_path / "service-linked-prerequisites-before-apply.json").read_text())
    assert inventory["roles"][0]["exists"] is present


def test_unresolved_distribution_set_fails_closed():
    after = routed()
    after["origin"] = None
    with pytest.raises(deploy.InstallError, match="unknown"):
        deploy.guard_plan({"resource_changes": [resource(deploy.ROUTE, distribution(), after)]}, routing=True)


def test_denied_iam_stops_before_any_infrastructure_apply(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    plan = tmp_path / "plan"
    plan.write_text("approved")
    installer.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": deploy.digest(plan)}}}
    installer.principal = "arn:aws:iam::123456789012:role/operator"
    installer.iam_checks = [{"action": "iam:CreateRole", "resource": "arn:aws:iam::123456789012:role/gitlab", "context": {}}]
    iam = mock.Mock()
    iam.simulate_principal_policy.return_value = {"EvaluationResults": [{"EvalDecision": "explicitDeny"}]}
    installer.client = mock.Mock(return_value=iam)
    installer.terraform = mock.Mock()
    with pytest.raises(deploy.InstallError, match="no infrastructure applied"):
        installer.apply_module(plan)
    installer.terraform.assert_not_called()
    assert json.loads((tmp_path / "iam-access-check.json").read_text())["checks"][0]["allowed"] is False


@pytest.mark.parametrize("expired", [False, True])
def test_temporary_iam_window_uses_actual_utc_and_keeps_action_contexts(tmp_path, expired):
    installer = object.__new__(deploy.Installer)
    installer.work = tmp_path
    plan = tmp_path / "plan"
    plan.write_text("approved")
    installer.receipt = {"stages": {"infrastructure-plan": {"plan_sha256": deploy.digest(plan)}}}
    installer.principal = "arn:aws:iam::123456789012:role/operator"
    installer.iam_checks = [
        {"action": "iam:AttachRolePolicy", "resource": "arn:aws:iam::123456789012:role/gitlab", "context": {"iam:PolicyARN": "arn:aws:iam::aws:policy/AmazonSSMManagedInstanceCore"}},
        {"action": "iam:PassRole", "resource": "arn:aws:iam::123456789012:role/gitlab", "context": {"iam:PassedToService": "ec2.amazonaws.com"}},
    ]
    started = datetime.now(timezone.utc)
    deadline = started + timedelta(minutes=-1 if expired else 1)
    observed = []
    def simulate(**kwargs):
        context = {entry["ContextKeyName"]: entry for entry in kwargs["ContextEntries"]}
        assert context["aws:CurrentTime"]["ContextKeyType"] == "date"
        instant = datetime.fromisoformat(context["aws:CurrentTime"]["ContextKeyValues"][0].replace("Z", "+00:00"))
        assert instant.tzinfo == timezone.utc
        assert started <= instant <= datetime.now(timezone.utc)
        for key, value in installer.iam_checks[len(observed)]["context"].items():
            assert context[key] == {"ContextKeyName": key, "ContextKeyValues": [value], "ContextKeyType": "string"}
        observed.append(instant)
        # Model the reviewed DateLessThan condition against the provided request
        # time. Missing or fabricated time cannot make this fixture pass.
        return {"EvaluationResults": [{"EvalDecision": "allowed" if instant < deadline else "implicitDeny"}]}
    iam = mock.Mock()
    iam.simulate_principal_policy.side_effect = simulate
    installer.client = mock.Mock(return_value=iam)
    outputs = {"instance_id": {"value": "i-gitlab"}, "backup_bucket_name": {"value": "gitlab-backups"}}
    installer.terraform = mock.Mock(side_effect=["", json.dumps(outputs)])
    installer.record = mock.Mock()
    if expired:
        with pytest.raises(deploy.InstallError, match="no infrastructure applied"):
            installer.apply_module(plan)
        installer.terraform.assert_not_called()
    else:
        installer.apply_module(plan)
        assert installer.terraform.call_args_list[0].args[1][0] == "apply"
    assert len(observed) == 2
    proof = json.loads((tmp_path / "iam-access-check.json").read_text())
    assert all(row["allowed"] is not expired for row in proof["checks"])
    assert [row["simulated_at"] for row in proof["checks"]] == [instant.isoformat().replace("+00:00", "Z") for instant in observed]


def test_host_command_binding_survives_poll_timeout_and_is_reused(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work, installer.instance, installer.source = tmp_path, "i-123", "a" * 40
    ssm = mock.Mock()
    ssm.list_commands.return_value = {"Commands": []}
    ssm.send_command.return_value = {"Command": {"CommandId": "command-1"}}
    installer.client = mock.Mock(return_value=ssm)
    def interrupted(*args, **kwargs):
        saved = json.loads((tmp_path / "host-bootstrap.json").read_text())
        assert saved["command_id"] == "command-1"
        assert saved["script_sha256"]
        raise deploy.InstallError("timeout")
    installer.wait_for = interrupted
    with pytest.raises(deploy.InstallError, match="timeout"):
        installer.host_command("safe bootstrap", "bootstrap")
    with pytest.raises(deploy.InstallError, match="timeout"):
        installer.host_command("safe bootstrap", "bootstrap")
    ssm.send_command.assert_called_once()


def test_failed_activation_restores_absent_runtime(tmp_path):
    installer = object.__new__(deploy.Installer)
    installer.work, installer.portal_url = tmp_path, "https://portal.example.com"
    installer.args = argparse.Namespace(env="dev")
    installer.probe_public = mock.Mock()
    installer.record = mock.Mock()
    calls = []
    def command(args, **kwargs):
        calls.append(args)
        if kwargs.get("label") == "runtime-readback":
            raise deploy.InstallError("runtime mismatch")
        return ""
    installer.kubectl = command
    ssm = mock.Mock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "false"}}
    installer.client = mock.Mock(return_value=ssm)
    with pytest.raises(deploy.InstallError, match="runtime mismatch"):
        installer.activate()
    assert ["delete", "configmap", "adp-gitlab-runtime", "--ignore-not-found"] in calls
    ssm.put_parameter.assert_not_called()
    installer.record.assert_called_once_with("activation-restoration", {"status": "passed"})


def test_failed_marker_write_restores_runtime_and_previous_selection(tmp_path):
    import io
    installer = object.__new__(deploy.Installer)
    installer.work, installer.portal_url = tmp_path, "https://portal.example.com"
    installer.args = argparse.Namespace(env="dev")
    installer.probe_public = mock.Mock()
    installer.record = mock.Mock()
    calls = []
    installer.kubectl = lambda args, **kw: calls.append(args) or ""
    ssm = mock.Mock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "false"}}
    ssm.put_parameter.side_effect = RuntimeError("marker write failed")
    installer.client = mock.Mock(return_value=ssm)
    with mock.patch.object(deploy.urllib.request, "urlopen", return_value=io.BytesIO(b'{"status":"healthy"}')):
        with pytest.raises(RuntimeError, match="marker write failed"):
            installer.activate()
    assert ["delete", "configmap", "adp-gitlab-runtime", "--ignore-not-found"] in calls
    ssm.delete_parameter.assert_not_called()
    installer.record.assert_called_once_with("activation-restoration", {"status": "passed"})


def test_activation_preserves_existing_optional_runtime_settings(tmp_path):
    import io
    previous = {
        "apiVersion": "v1", "kind": "ConfigMap",
        "metadata": {"name": "adp-gitlab-runtime", "namespace": "adp-gateway", "resourceVersion": "17", "annotations": {"owner.example/setting": "keep", "kubectl.kubernetes.io/last-applied-configuration": "old"}},
        "data": {"FEATURE_GITLAB_ENABLED": "false", "ADP_GITLAB_AUTOMATION_TABLE": "existing-reviewed-table", "ADP_GITLAB_FLOW_ENABLED": "false"},
    }
    installer = object.__new__(deploy.Installer)
    installer.work, installer.portal_url = tmp_path, "https://portal.example.com"
    installer.args = argparse.Namespace(env="dev")
    installer.probe_public = mock.Mock()
    installer.record = mock.Mock()
    applied = []
    def command(args, **kwargs):
        if kwargs.get("label") == "runtime-before":
            return json.dumps(previous)
        if kwargs.get("label") == "runtime-enable":
            applied.append(json.loads(kwargs["input_text"]))
        return ""
    installer.kubectl = command
    ssm = mock.Mock()
    ssm.get_parameter.return_value = {"Parameter": {"Value": "true"}}
    installer.client = mock.Mock(return_value=ssm)
    with mock.patch.object(deploy.urllib.request, "urlopen", return_value=io.BytesIO(b'{"status":"healthy"}')):
        installer.activate()
    assert applied[0]["data"] == {**previous["data"], "FEATURE_GITLAB_ENABLED": "true"}
    assert applied[0]["metadata"]["annotations"] == {"owner.example/setting": "keep"}
    assert previous["data"]["FEATURE_GITLAB_ENABLED"] == "false"


@pytest.mark.parametrize("recovery,reconfigure_fails", [(False, False), (True, False), (True, True)])
def test_package_actions_require_safe_config_and_recovery_convergence(tmp_path, recovery, reconfigure_fails):
    """Exercise ACME configuration and the vendor's pre-apt attributes gate."""
    source = (deploy.MODULE / "infra/user_data.sh").read_text().split("# OIDC Configuration", 1)[0]
    source = source.replace("${gitlab_external_url}", "https://demo.cloudfront.net/gitlab")
    source = source.replace("${gitlab_package_version}", "19.5.1-ce.0")
    source = source.replace("${vpc_cidr_block}", "10.0.0.0/16")
    source = re.sub(r'%\{ if registry_configuration != "" ~\}.*?%\{ endif ~\}', "", source, flags=re.S)
    # Render the CloudFront nonempty conditional while keeping the
    # selected branch while keeping the production shell commands unchanged.
    source = source.replace('%{ if cloudfront_domain != "" ~}', "").replace("%{ endif ~}", "")
    config_dir = tmp_path / "etc/gitlab"
    source = source.replace("/etc/gitlab", str(config_dir))
    source = source.replace("/tmp/gitlab-repo-setup", str(tmp_path / "gitlab-repo-setup"))
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    package_observation = tmp_path / "package-observation.json"
    action_log = tmp_path / "actions.jsonl"
    package_hook = """#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
config_path = Path(os.environ['TEST_GITLAB_CONFIG'])
config = config_path.read_text() if config_path.exists() else ''
required = [\"external_url 'https://demo.cloudfront.net/gitlab'\", \"nginx['listen_port'] = 80\", \"nginx['listen_https'] = false\", \"letsencrypt['enable'] = false\", \"gitlab_rails['relative_url_root'] = \\\"/gitlab\\\"\"]
if os.environ.get('EXTERNAL_URL') or not all(value in config for value in required):
    raise SystemExit('Package hook would reconfigure before safe CloudFront serving settings')
if config_path.stat().st_mode & 0o777 != 0o600:
    raise SystemExit('GitLab configuration must be private before credentials are appended')
action_log = Path(os.environ['TEST_ACTION_LOG'])
action = Path(sys.argv[0]).name
earlier = action_log.read_text().splitlines() if action_log.exists() else []
with action_log.open('a') as output:
    output.write(json.dumps(action) + '\\n')
if action == 'gitlab-ctl':
    assert sys.argv[1:] == ['reconfigure']
    raise SystemExit(int(os.environ['TEST_RECONFIGURE_FAILS']))
# Any apt action may retry dpkg's postinst. Its public-attributes check runs
# before skip-auto-reconfigure and fails until the initial converge completes.
if os.environ['TEST_RECOVERY'] == '1' and json.dumps('gitlab-ctl') not in earlier:
    raise SystemExit('Package hook rejected incomplete public attributes')
if any(arg.startswith('gitlab-ce=') for arg in sys.argv):
    Path(os.environ['TEST_PACKAGE_OBSERVATION']).write_text(json.dumps({'external_url_env': os.environ.get('EXTERNAL_URL')}))
"""
    for name in ["apt-get", "gitlab-ctl"]:
        command = bin_dir / name
        command.write_text(package_hook)
        command.chmod(0o755)
    curl = bin_dir / "curl"
    curl.write_text("#!/usr/bin/env python3\nimport sys\nfrom pathlib import Path\nPath(sys.argv[sys.argv.index('-o')+1]).write_text('#!/bin/bash\\nexit 0\\n')\n")
    curl.chmod(0o755)
    checksum = bin_dir / "sha256sum"
    checksum.write_text("#!/bin/bash\ncat >/dev/null\nexit 0\n")
    checksum.chmod(0o755)
    arguments = ["--", "--complete-initial-package"] if recovery else []
    result = subprocess.run(["bash", "-s", *arguments], input=source, capture_output=True, text=True,
                            env={**os.environ, "PATH": str(bin_dir) + os.pathsep + os.environ["PATH"],
                                 "EXTERNAL_URL": "https://inherited.example.com", "TEST_GITLAB_CONFIG": str(config_dir / "gitlab.rb"),
                                 "TEST_PACKAGE_OBSERVATION": str(package_observation), "TEST_ACTION_LOG": str(action_log),
                                 "TEST_RECOVERY": str(int(recovery)), "TEST_RECONFIGURE_FAILS": str(int(reconfigure_fails))})
    actions = [json.loads(line) for line in action_log.read_text().splitlines()]
    if reconfigure_fails:
        assert result.returncode != 0
        assert actions == ["gitlab-ctl"]  # A failed converge must never enter apt/dpkg.
        assert not package_observation.exists()
        return
    assert result.returncode == 0, result.stderr
    assert json.loads(package_observation.read_text())["external_url_env"] is None
    assert actions.count("gitlab-ctl") == int(recovery)
    assert actions[0] == ("gitlab-ctl" if recovery else "apt-get")


@pytest.fixture
def first_boot(tmp_path):
    script = deploy.MODULE / "scripts/complete-first-boot.py"
    spec = importlib.util.spec_from_file_location("complete_first_boot", script)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    version, portal = "19.5.1-ce.0", "https://demo.cloudfront.net"
    selected = tmp_path / "selected.sh"
    selected.write_text("#!/bin/bash\n# selected canonical bootstrap\n")
    source = f'EXTERNAL_URL="{portal}/gitlab" apt-get install -y gitlab-ce=\'{version}\'\nletsencrypt[\'enable\'] = false\n'
    files = {
        "var/lib/cloud/instance/user-data.txt": source,
        "var/log/cloud-init-output.log": "FATAL: letsencrypt_certificate[demo.cloudfront.net] RuntimeError: acme_certificate[production] Validation failed: unauthorized\n",
        "etc/gitlab/gitlab.rb": "# pre-recovery configuration\n",
        "etc/gitlab/gitlab-secrets.json": json.dumps({"gitlab_rails": {"secret_key_base": "synthetic-retained-value"}}),
    }
    for name, content in files.items():
        path = tmp_path / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    failure = "('scripts_user', RuntimeError('Runparts: 1 failures (part-001) in 1 attempted commands'))"
    serving_config = f"""external_url '{portal}/gitlab'
gitlab_rails['relative_url_root'] = "/gitlab"
nginx['relative_url_root'] = "/gitlab"
nginx['listen_port'] = 80
nginx['listen_https'] = false
letsencrypt['enable'] = false
"""
    context = {"module": helper, "root": tmp_path, "selected": selected, "sha": helper.sha256(selected.read_bytes()),
               "version": version, "portal": portal, "status": {"status": "error", "errors": [], "schemas": {"1": {"modules-final": {"errors": [failure]}}}},
               "cloud_init_returncode": 1, "package_status": "iF", "package_version": version, "executions": 0, "bootstrap_returncode": 0, "alter_secret": False,
               "serving_config": serving_config}
    def run(args, **kwargs):
        if args[0] == "cloud-init":
            return subprocess.CompletedProcess(args, context["cloud_init_returncode"], json.dumps(context["status"]), "")
        if args[0] == "dpkg-query":
            return subprocess.CompletedProcess(args, 0, context["package_status"] + " \t" + context["package_version"], "")
        assert args == ["bash", str(selected), "--complete-initial-package"]
        context["executions"] += 1
        context["package_status"] = "ii"
        if context["bootstrap_returncode"] == 0:
            (tmp_path / "var/log/gitlab-install.log").write_text("GitLab CE " + version + " installed with OIDC\n")
            (tmp_path / "etc/gitlab/gitlab.rb").write_text(serving_config)
        if context["alter_secret"]:
            (tmp_path / "etc/gitlab/gitlab-secrets.json").write_text(json.dumps({"gitlab_rails": {"secret_key_base": "changed"}}))
        return subprocess.CompletedProcess(args, context["bootstrap_returncode"])
    context["run"] = run
    def complete():
        return helper.complete(selected, context["sha"], version, portal, "i-owned", root=tmp_path, run=run)
    context["complete"] = complete
    return context


def test_known_package_hook_failure_completes_selected_source_and_preserves_history(first_boot):
    original_status = copy.deepcopy(first_boot["status"])
    root = first_boot["root"]
    original_source = (root / "var/lib/cloud/instance/user-data.txt").read_bytes()
    original_secrets = (root / "etc/gitlab/gitlab-secrets.json").read_bytes()
    first_boot["complete"]()
    receipt = json.loads((root / "var/lib/adp-gitlab/first-boot.json").read_text())
    assert receipt["status"] == "complete"
    assert receipt["bootstrap_sha256"] == first_boot["sha"]
    assert receipt["original_bootstrap_sha256"] == first_boot["module"].sha256(original_source)
    assert receipt["retained_secret_values_preserved"] is True
    assert first_boot["status"] == original_status
    assert (root / "var/lib/cloud/instance/user-data.txt").read_bytes() == original_source
    assert (root / "etc/gitlab/gitlab-secrets.json").read_bytes() == original_secrets
    first_boot["complete"]()
    assert first_boot["executions"] == 1  # Historical cloud-init error never triggers replay after completion.


@pytest.mark.parametrize("change", ["unknown_error", "different_package", "successful_marker", "unexpected_marker", "different_acme_host", "different_original_source", "wrong_selected_hash"])
def test_first_boot_recovery_rejects_unproven_or_successful_installation(first_boot, change):
    root = first_boot["root"]
    if change == "unknown_error":
        first_boot["status"]["errors"] = ["disk initialization failed"]
    elif change == "different_package":
        first_boot["package_version"] = "19.4.0-ce.0"
    elif change == "successful_marker":
        (root / "var/log/gitlab-install.log").write_text("GitLab CE 19.5.1-ce.0 installed")
    elif change == "unexpected_marker":
        (root / "var/log/gitlab-install.log").write_text("GitLab CE 19.4.0-ce.0 installed")
    elif change == "different_acme_host":
        p = root / "var/log/cloud-init-output.log"
        p.write_text(p.read_text().replace("demo.cloudfront.net", "another.example.com"))
    elif change == "different_original_source":
        (root / "var/lib/cloud/instance/user-data.txt").write_text("#!/bin/bash\nexit 1\n")
    elif change == "wrong_selected_hash":
        first_boot["sha"] = "0" * 64
    with pytest.raises(first_boot["module"].RecoveryError):
        first_boot["complete"]()
    assert first_boot["executions"] == 0


def test_failed_canonical_recovery_stays_failed_then_resumes_same_owned_source(first_boot):
    first_boot["bootstrap_returncode"] = 1
    with pytest.raises(first_boot["module"].RecoveryError, match="did not complete"):
        first_boot["complete"]()
    receipt_path = first_boot["root"] / "var/lib/adp-gitlab/first-boot.json"
    assert json.loads(receipt_path.read_text())["status"] == "failed"
    first_boot["bootstrap_returncode"] = 0
    first_boot["complete"]()
    assert first_boot["executions"] == 2
    assert json.loads(receipt_path.read_text())["status"] == "complete"
    assert list(receipt_path.parent.glob("first-boot-*.json"))


def test_recovery_never_continues_after_existing_secret_changes(first_boot):
    first_boot["alter_secret"] = True
    with pytest.raises(first_boot["module"].RecoveryError, match="changed an existing secret"):
        first_boot["complete"]()
    with pytest.raises(first_boot["module"].RecoveryError):
        first_boot["complete"]()
    assert first_boot["executions"] == 1


def test_completed_recovery_is_bound_to_original_cached_script(first_boot):
    first_boot["complete"]()
    p = first_boot["root"] / "var/lib/cloud/instance/user-data.txt"
    p.write_text(p.read_text() + "# changed birth evidence\n")
    with pytest.raises(first_boot["module"].RecoveryError, match="original failure"):
        first_boot["complete"]()
    assert first_boot["executions"] == 1


def test_completed_recovery_survives_done_after_reboot_without_replay(first_boot):
    first_boot["complete"]()
    receipt_path = first_boot["root"] / "var/lib/adp-gitlab/first-boot.json"
    receipt = receipt_path.read_bytes()
    first_boot["status"] = {"status": "done", "errors": []}
    first_boot["cloud_init_returncode"] = 0
    first_boot["complete"]()
    assert first_boot["executions"] == 1
    assert receipt_path.read_bytes() == receipt


@pytest.mark.parametrize("change", ["new_error", "changed_birth_source", "unconfigured_package", "missing_marker"])
def test_completed_recovery_after_reboot_still_requires_its_bindings_and_health(first_boot, change):
    first_boot["complete"]()
    root = first_boot["root"]
    first_boot["status"] = {"status": "done", "errors": []}
    first_boot["cloud_init_returncode"] = 0
    if change == "new_error":
        first_boot["status"]["errors"] = ["disk initialization failed"]
    elif change == "changed_birth_source":
        (root / "var/lib/cloud/instance/user-data.txt").write_text("# changed birth source\n")
    elif change == "unconfigured_package":
        first_boot["package_status"] = "iF"
    elif change == "missing_marker":
        (root / "var/log/gitlab-install.log").unlink()
    with pytest.raises(first_boot["module"].RecoveryError):
        first_boot["complete"]()
    assert first_boot["executions"] == 1


@pytest.mark.parametrize("rebooted", [False, True])
def test_completed_recovery_accepts_new_release_without_replaying_or_rewriting_history(first_boot, rebooted):
    first_boot["complete"]()
    root = first_boot["root"]
    first_boot["selected"].write_text("#!/bin/bash\n# newer release changes first-boot artifacts\nexit 99\n")
    first_boot["sha"] = first_boot["module"].sha256(first_boot["selected"].read_bytes())
    if rebooted:
        first_boot["status"] = {"status": "done", "errors": []}
        first_boot["cloud_init_returncode"] = 0
    before = {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()}
    first_boot["complete"]()
    assert first_boot["executions"] == 1
    assert {p.relative_to(root): p.read_bytes() for p in root.rglob("*") if p.is_file()} == before
    receipt = json.loads((root / "var/lib/adp-gitlab/first-boot.json").read_text())
    assert receipt["bootstrap_sha256"] != first_boot["sha"]  # Never claim the new first-boot script ran.


def test_retained_recovery_preserves_identical_settings_appended_by_older_bootstrap(first_boot):
    first_boot["complete"]()
    config = first_boot["root"] / "etc/gitlab/gitlab.rb"
    # The recovered live host has one external_url and two identical copies of
    # each HTTP/relative-path setting. This is historical data, not drift.
    source = config.read_text() + "\n".join(first_boot["serving_config"].splitlines()[1:]) + "\n"
    config.write_text(source)
    first_boot["complete"]()
    assert config.read_text() == source
    assert first_boot["executions"] == 1


@pytest.mark.parametrize("change", ["instance", "version", "historical_hash", "secret_changed", "secret_missing", "baseline_missing",
                                    "portal", "relative_root", "port", "tls", "acme", "duplicate_url"])
def test_retained_recovery_rejects_binding_secret_or_serving_configuration_drift(first_boot, change):
    first_boot["complete"]()
    root = first_boot["root"]
    receipt_path = root / "var/lib/adp-gitlab/first-boot.json"
    receipt = json.loads(receipt_path.read_text())
    config_path = root / "etc/gitlab/gitlab.rb"
    config = config_path.read_text()
    if change in {"instance", "version", "historical_hash"}:
        key = {"instance": "instance_id", "version": "package_version", "historical_hash": "bootstrap_sha256"}[change]
        receipt[key] = "invalid"
        receipt_path.write_text(json.dumps(receipt))
    elif change == "secret_changed":
        (root / "etc/gitlab/gitlab-secrets.json").write_text('{"gitlab_rails":{"secret_key_base":"changed"}}')
    elif change == "secret_missing":
        (root / "etc/gitlab/gitlab-secrets.json").unlink()
    elif change == "baseline_missing":
        (root / "var/lib/adp-gitlab/gitlab-secrets.before-package-recovery.json").unlink()
    else:
        before, after = {
            "portal": (first_boot["portal"], "https://another.example.com"),
            "relative_root": ('= "/gitlab"', '= "/other"'),
            "port": ("= 80", "= 8080"),
            "tls": ("nginx['listen_https'] = false", "nginx['listen_https'] = true"),
            "acme": ("letsencrypt['enable'] = false", "letsencrypt['enable'] = true"),
            "duplicate_url": ("external_url", "external_url 'https://another.example.com/gitlab'\nexternal_url"),
        }[change]
        config_path.write_text(config.replace(before, after))
    with pytest.raises(first_boot["module"].RecoveryError):
        first_boot["complete"]()
    assert first_boot["executions"] == 1


def test_fresh_completed_cloud_init_verifies_without_recovery(first_boot):
    root = first_boot["root"]
    (root / "var/lib/cloud/instance/user-data.txt").write_bytes(first_boot["selected"].read_bytes())
    (root / "var/log/gitlab-install.log").write_text("GitLab CE " + first_boot["version"] + " installed with OIDC")
    first_boot["status"] = {"status": "done", "errors": []}
    first_boot["cloud_init_returncode"] = 0
    first_boot["package_status"] = "ii"
    (root / "etc/gitlab/gitlab.rb").write_text(first_boot["serving_config"])
    first_boot["complete"]()
    assert first_boot["executions"] == 0
    assert json.loads((root / "var/lib/adp-gitlab/first-boot.json").read_text())["method"] == "cloud-init"


def test_completed_cloud_init_accepts_new_release_and_preserves_birth_receipt(first_boot):
    test_fresh_completed_cloud_init_verifies_without_recovery(first_boot)
    root = first_boot["root"]
    receipt_path = root / "var/lib/adp-gitlab/first-boot.json"
    receipt = receipt_path.read_bytes()
    first_boot["selected"].write_text("#!/bin/bash\n# a newer first-boot template\nexit 99\n")
    first_boot["sha"] = first_boot["module"].sha256(first_boot["selected"].read_bytes())
    first_boot["complete"]()
    assert first_boot["executions"] == 0
    assert receipt_path.read_bytes() == receipt
    (root / "var/lib/cloud/instance/user-data.txt").write_text("# changed original birth evidence\n")
    with pytest.raises(first_boot["module"].RecoveryError, match="original cloud-init history"):
        first_boot["complete"]()


def test_host_bootstrap_bundle_is_deterministic_and_bound_to_selected_output():
    installer = object.__new__(deploy.Installer)
    installer.args = argparse.Namespace(env="dev", region="us-east-1")
    installer.instance, installer.portal_url = "i-owned", "https://demo.cloudfront.net"
    installer.variables = {"gitlab_package_version": "19.5.1-ce.0"}
    script = "#!/bin/bash\n# selected source\n"
    installer.outputs = {"bootstrap_script": script, "bootstrap_sha256": deploy.hashlib.sha256(script.encode()).hexdigest()}
    ssm = mock.Mock()
    ssm.describe_instance_information.return_value = {"InstanceInformationList": [{"PingStatus": "Online"}]}
    installer.client = mock.Mock(return_value=ssm)
    installer.wait_for = lambda label, predicate, **kwargs: predicate()
    installer.command = mock.Mock()
    installer.host_command = mock.Mock()
    installer.record = mock.Mock()
    installer.bootstrap_host()
    installer.bootstrap_host()
    first = installer.host_command.call_args_list[0].args[0]
    assert first == installer.host_command.call_args_list[1].args[0]
    encoded = re.search(r"gzip.decompress\(base64.b64decode\('([^']+)'\)\)", first).group(1)
    compressed = base64.b64decode(encoded)
    assert compressed[4:8] == b"\x00" * 4  # No wall-clock timestamp in the active-command script binding.
    files = json.loads(gzip.decompress(compressed))
    assert base64.b64decode(files["selected-first-boot.sh"]).decode() == script
    assert len(first.encode()) < 65536
    installer.outputs["bootstrap_sha256"] = "0" * 64
    with pytest.raises(deploy.InstallError, match="Terraform source hash"):
        installer.bootstrap_host()
    assert installer.host_command.call_count == 2
