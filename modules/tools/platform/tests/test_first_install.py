"""Offline tests of the owner install boundary; no AWS or providers are called."""

from copy import deepcopy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from unittest.mock import patch

import pytest

ROOT = Path(__file__).resolve().parents[4]
sys.path.insert(0, str(ROOT / "modules/tools/platform/scripts"))
from install_plan import GATEWAY, POLICY, TARGETS, invocation_policy, validate
from release_plan import Refused
from prepared_runtime import gateway_patch, gateway_readback, mutation, validate as runtime_validate

spec = importlib.util.spec_from_file_location("tools_owner_installer", ROOT / "modules/tools/installer.py")
installer = importlib.util.module_from_spec(spec)
spec.loader.exec_module(installer)
ACCOUNT = "000000000000"
REGION = "us-east-1"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/"
KEY = f"arn:aws:kms:{REGION}:{ACCOUNT}:key/"
SOURCE = "a" * 40
IDENTITY = {"gateway_id": "adp-tools-abc123", "gateway_arn": f"arn:aws:bedrock-agentcore:{REGION}:{ACCOUNT}:gateway/adp-tools-abc123",
            "gateway_url": f"https://adp-tools-abc123.gateway.bedrock-agentcore.{REGION}.amazonaws.com/mcp"}
VARIABLES = {"aws_account_id": ACCOUNT, "aws_region": REGION, "environment": "dev",
             "gateway_role_arn": ROLE + "adp-tools-dev-gateway", "gateway_kms_key_arn": KEY + "0000-1111",
             "tools_facade_role_arn": ROLE + "adp-dev-role-tools-facade",
             "interceptor_lambda_arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:adp-tools-dev-interceptor:live",
             "shared_tools_function_name": "adp-dev-shared-tools-shared"}


def config():
    return {"version": 1, "aws_profile": "example", "account": ACCOUNT, "region": REGION,
            "environment": "dev", "source_revision": SOURCE,
            "deployment_verifier_role_arn": ROLE + "example-operator",
            "backends": {name: {"bucket": "example-tools-state", "key": f"tools/{'agentcore/shared' if name == 'shared' else name}/dev.tfstate",
                                "region": REGION, "encrypt": True, "use_lockfile": True}
                         for name in ("bootstrap", "shared", "platform")},
            "core": {"cluster": "example-cluster", "oidc_provider_arn": f"arn:aws:iam::{ACCOUNT}:oidc-provider/oidc.eks.{REGION}.amazonaws.com/id/EXAMPLE",
                     "rest_api_id": "example123", "api_stage": "dev", "browser_namespace": "adp-tools"},
            "repositories": {"lambda": "example-shared-tools", "browser": "example-tools-browser", "create": True},
            "runtime": {"browser_session_seconds": 600, "browser_admission": True, "search_admission": True}}


def resource(address, actions=None, after=None):
    return {"address": address, "mode": "managed", "type": address.split(".")[0],
            "change": {"actions": actions or ["create"], "before": None, "after": after or {}, "after_unknown": {}}}


def gateway(creating=True):
    after = {"name": "adp-tools", "role_arn": VARIABLES["gateway_role_arn"], "kms_key_arn": VARIABLES["gateway_kms_key_arn"],
             "authorizer_type": "AWS_IAM", "protocol_type": "MCP",
             "protocol_configuration": [{"mcp": [{"search_type": "SEMANTIC", "streaming_configuration": [{"enable_response_streaming": True}]}]}],
             "interceptor_configuration": [{"interception_points": ["REQUEST", "RESPONSE"],
                 "interceptor": [{"lambda": [{"arn": VARIABLES["interceptor_lambda_arn"]}]}],
                 "input_configuration": [{"pass_request_headers": True}]}]}
    value = resource(GATEWAY, ["create"] if creating else ["no-op"], after)
    if creating:
        value["change"]["after_unknown"] = {"gateway_id": True, "gateway_arn": True, "gateway_url": True, "workload_identity_details": True}
    else:
        after.update(IDENTITY)
        value["change"]["before"] = deepcopy(after)
    return value


def target(address, name):
    return resource(address, after={"name": name, "gateway_identifier": IDENTITY["gateway_id"],
        "credential_provider_configuration": [{"gateway_iam_role": [{}]}],
        "target_configuration": [{"mcp": [{"lambda": [{
            "lambda_arn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:adp-dev-shared-tools-shared",
            "tool_schema": [{"inline_payload": [{"name": "search", "input_schema": [{"type": "object"}]}]}],
        }]}]}]})


def plan(*resources, variables=VARIABLES):
    return {"variables": {key: {"value": value} for key, value in variables.items()}, "resource_changes": list(resources), "complete": True}


def target_plan():
    return plan(gateway(False), *[target(address, name) for address, name in TARGETS.items()],
                resource(POLICY, after={"resource_arn": IDENTITY["gateway_arn"], "policy": json.dumps(invocation_policy(VARIABLES, IDENTITY["gateway_arn"]))}))


def binding():
    return {"version": 1, "status": "prepared", "qualification_status": "not_run", "account": ACCOUNT,
            "region": REGION, "environment": "dev", "source_revision": SOURCE, "cluster": "example-cluster", "owner": "b" * 64,
            **IDENTITY, "gateway_role_arn": VARIABLES["gateway_role_arn"], "gateway_kms_key_arn": VARIABLES["gateway_kms_key_arn"],
            "interceptor_lambda_arn": VARIABLES["interceptor_lambda_arn"], "assertion_key_arn": KEY + "0000-2222",
            "reconciler_key_arn": KEY + "0000-3333", "facade_role_arn": VARIABLES["tools_facade_role_arn"],
            "execution_table": "adp-tools-dev-executions", "auth_base": f"https://example123.execute-api.{REGION}.amazonaws.com/dev",
            "facade_image": f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/adp-tools-facade@sha256:" + "c" * 64}


def test_separate_gateway_create_and_full_targets():
    assert validate(plan(gateway()), stage="gateway", variables=VARIABLES)["changed_addresses"] == [GATEWAY]
    assert len(validate(target_plan(), stage="targets", variables=VARIABLES, gateway=IDENTITY)["changed_addresses"]) == 4


@pytest.mark.parametrize("stage", ["foundation", "shared", "gateway", "targets"])
def test_wrong_account_rejected(stage):
    value = plan(gateway())
    value["variables"]["aws_account_id"]["value"] = "123456789012"
    with pytest.raises(Refused, match="inputs differ"):
        validate(value, stage=stage, variables=VARIABLES)


@pytest.mark.parametrize("address", ["aws_iam_role.admin", "aws_iam_role.facade[0]", "aws_iam_service_linked_role.gateway_network[0]",
                                    'aws_bedrockagentcore_gateway_target.user_connections["github"]', "aws_secretsmanager_secret.credentials",
                                    "aws_api_gateway_method.browser[0]", "aws_iam_role_policy.code_interpreter_provider[0]"])
def test_unrelated_mutations_rejected(address):
    for stage in ("foundation", "shared", "gateway", "targets"):
        with pytest.raises(Refused, match="unrelated"):
            validate(plan(resource(address)), stage=stage, variables=VARIABLES)


@pytest.mark.parametrize("actions", [["delete"], ["delete", "create"], ["create", "delete"], ["forget"]])
def test_destructive_plans_rejected(actions):
    with pytest.raises(Refused, match="deletion or replacement"):
        validate(plan(resource("aws_kms_key.gateway", actions)), stage="foundation", variables=VARIABLES)


@pytest.mark.parametrize("modification", ["previous_address", "importing", "replace_paths"])
def test_ownership_rewrites_rejected(modification):
    value = gateway()
    if modification == "previous_address":
        value[modification] = "aws_bedrockagentcore_gateway.old"
    else:
        value["change"][modification] = {"id": "old"} if modification == "importing" else [["name"]]
    with pytest.raises(Refused, match="imports, moves"):
        validate(plan(value), stage="gateway", variables=VARIABLES)


@pytest.mark.parametrize("field", ["role_arn", "kms_key_arn", "name", "interceptor_configuration", "protocol_configuration", "authorizer_type", "tags_all"])
def test_unknown_gateway_authority_refused(field):
    value = gateway()
    value["change"]["after_unknown"][field] = True
    with pytest.raises(Refused, match="unknown"):
        validate(plan(value), stage="gateway", variables=VARIABLES)


def test_cannot_supply_a_gateway_identifier_or_create_a_second_one():
    value = gateway()
    value["change"]["after"].update(IDENTITY)
    with pytest.raises(Refused, match="caller-supplied"):
        validate(plan(value), stage="gateway", variables=VARIABLES)
    with pytest.raises(Refused, match="state ownership"):
        validate(plan(gateway()), stage="gateway", variables=VARIABLES, gateway=IDENTITY)
    with pytest.raises(Refused):
        validate(plan(gateway(False)), stage="gateway", variables=VARIABLES)


def test_targets_need_complete_real_gateway_policy_and_lambda():
    for mutate in (
        lambda p: p["resource_changes"].pop(),
        lambda p: p["resource_changes"][1]["change"]["after"].update(gateway_identifier="made-up"),
        lambda p: p["resource_changes"][-1]["change"]["after"].update(policy=json.dumps({"Statement": [{"Principal": "*"}]})),
        lambda p: p["resource_changes"][1]["change"]["after"]["target_configuration"][0]["mcp"][0]["lambda"][0].update(lambda_arn="arn:aws:lambda:us-east-1:123456789012:function:other"),
    ):
        value = target_plan()
        mutate(value)
        with pytest.raises(Refused):
            validate(value, stage="targets", variables=VARIABLES, gateway=IDENTITY)


def test_targeted_exception_never_allows_unrelated_changes_or_incomplete_full_plan():
    value = plan(gateway())
    value["complete"] = False
    validate(value, stage="gateway", variables=VARIABLES)
    value["resource_changes"].append(resource("aws_iam_role.admin"))
    with pytest.raises(Refused):
        validate(value, stage="gateway", variables=VARIABLES)
    with pytest.raises(Refused, match="full plan"):
        validate(value, stage="targets", variables=VARIABLES)


@pytest.mark.parametrize("address,actions", [("aws_iam_role.retained_operator", ["update"]), ("aws_kms_key.gateway", ["delete"])])
def test_refresh_cannot_hide_retained_resource_loss(address, actions):
    value = plan(resource("aws_kms_key.gateway"))
    value["resource_drift"] = [resource(address, actions)]
    with pytest.raises(Refused, match="state drift"):
        validate(value, stage="foundation", variables=VARIABLES)


@pytest.mark.parametrize("key,value", [("gateway_id", "supplied"), ("qualified", True), ("status", "succeeded"), ("overrides", {})])
def test_config_rejects_gateway_ids_qualification_claims_and_overrides(key, value):
    selected = config()
    selected[key] = value
    with pytest.raises(Refused, match="fields"):
        installer.configuration(selected)


def test_config_refuses_foreign_oidc_and_alternate_bootstrap_state():
    for mutate in (
        lambda c: c["core"].update(oidc_provider_arn=c["core"]["oidc_provider_arn"].replace(ACCOUNT, "123456789012")),
        lambda c: c["backends"]["bootstrap"].update(key="tools/bootstrap/fresh/dev.tfstate"),
        lambda c: c["backends"]["shared"].update(key="other/dev.tfstate"),
        lambda c: c["backends"]["platform"].update(encrypt=False),
        lambda c: c["runtime"].update(browser_session_seconds=1801),
        lambda c: c.update(region="us-west-2"),
    ):
        selected = config()
        mutate(selected)
        with pytest.raises(Refused):
            installer.configuration(selected)


def test_prepared_bindings_cannot_claim_qualification_or_foreign_authority():
    runtime_validate(binding())
    for field, value in (("status", "qualified"), ("qualification_status", "passed"), ("qualified", True),
                         ("gateway_arn", IDENTITY["gateway_arn"].replace(ACCOUNT, "123456789012")),
                         ("gateway_id", "invented"), ("facade_image", "image:latest")):
        selected = binding()
        selected[field] = value
        with pytest.raises(Refused):
            runtime_validate(selected)


def test_runtime_gateway_must_match_real_control_plane():
    selected = binding()
    with pytest.raises(Refused):
        gateway_readback(selected, {"status": "READY", "gatewayId": "fabricated"})


def test_facade_create_is_bounded_and_update_requires_owner_uid_and_version():
    obj = {"kind": "Deployment", "metadata": {"name": "tools-facade", "namespace": "adp-gateway"}, "spec": {"replicas": 2}}
    assert mutation(None, obj, "owner")[0] == "create"
    existing = deepcopy(obj)
    with pytest.raises(Refused, match="ownership"):
        mutation(existing, obj, "owner")
    existing["metadata"].update(uid="original", resourceVersion="123", annotations={"adp.io/tools-install-owner": "owner"})
    action, operations = mutation(existing, obj, "owner")
    assert action == "patch" and operations[:2] == [
        {"op": "test", "path": "/metadata/uid", "value": "original"},
        {"op": "test", "path": "/metadata/resourceVersion", "value": "123"}]
    obj["metadata"]["name"] = "bedrockgateway"
    with pytest.raises(Refused, match="unrelated"):
        mutation(None, obj, "owner")


def test_core_patch_preserves_every_unrelated_value_and_rejects_existing_foreign_binding():
    selected = binding()
    obj = {"kind": "ConfigMap", "metadata": {"name": "bedrockgateway-config", "namespace": "adp-gateway", "uid": "core", "resourceVersion": "456"},
           "data": {"ADP_TOOLS_GATEWAY_ROLE_ARN": "", "ADP_TOOLS_FACADE_ROLE_ARN": "", "ADP_TOOLS_ASSERTION_KEY_ARN": "", "RETAINED": "unchanged"}}
    operations, expected = gateway_patch(obj, selected)
    assert len(operations) == 6 and expected["RETAINED"] == "unchanged"
    assert all(item["path"].startswith("/data/ADP_TOOLS_") for item in operations[2:])
    assert operations[-1] == {"op": "add", "path": "/data/ADP_TOOLS_RECONCILER_ROLE_ARN",
                              "value": ROLE + "adp-dev-role-tools-reconciler"}
    obj["data"]["ADP_TOOLS_GATEWAY_ROLE_ARN"] = ROLE + "another-role"
    with pytest.raises(Refused, match="another tools installation"):
        gateway_patch(obj, selected)


@pytest.mark.parametrize("existing,operation", [(None, "add"), ("", "replace"), (ROLE + "adp-dev-role-tools-reconciler", None)])
def test_core_cleanup_binding_fills_only_the_missing_or_blank_slot(existing, operation):
    selected = binding()
    data = {"ADP_TOOLS_GATEWAY_ROLE_ARN": selected["gateway_role_arn"], "ADP_TOOLS_FACADE_ROLE_ARN": selected["facade_role_arn"],
            "ADP_TOOLS_ASSERTION_KEY_ARN": selected["assertion_key_arn"], "RETAINED": "unchanged"}
    if existing is not None:
        data["ADP_TOOLS_RECONCILER_ROLE_ARN"] = existing
    obj = {"kind": "ConfigMap", "metadata": {"name": "bedrockgateway-config", "namespace": "adp-gateway", "uid": "core", "resourceVersion": "456"},
           "data": data}
    original = deepcopy(obj)
    operations, expected = gateway_patch(obj, selected)
    assert obj == original and expected["RETAINED"] == "unchanged"
    assert operations[:2] == [{"op": "test", "path": "/metadata/uid", "value": "core"},
                              {"op": "test", "path": "/metadata/resourceVersion", "value": "456"}]
    assert operations[2:] == ([] if operation is None else [{"op": operation, "path": "/data/ADP_TOOLS_RECONCILER_ROLE_ARN",
                                                           "value": ROLE + "adp-dev-role-tools-reconciler"}])
    assert expected["ADP_TOOLS_RECONCILER_ROLE_ARN"] == ROLE + "adp-dev-role-tools-reconciler"
    obj["data"]["ADP_TOOLS_RECONCILER_ROLE_ARN"] = ROLE + "foreign-cleanup-role"
    with pytest.raises(Refused, match="another tools installation"):
        gateway_patch(obj, selected)


def test_profile_is_explicit_and_ambient_credentials_and_tf_overrides_are_removed(tmp_path):
    with patch.dict(os.environ, {"AWS_ACCESS_KEY_ID": "never-use", "AWS_SECRET_ACCESS_KEY": "never-use", "AWS_ROLE_ARN": "other",
                                 "AWS_ENDPOINT_URL": "http://wrong", "TF_CLI_ARGS_apply": "-auto-approve", "TF_VAR_aws_account_id": "other",
                                 "GITHUB_RUN_ID": "not-real"}):
        owner = installer.Installer(config(), tmp_path / "operation")
    assert owner.env["AWS_PROFILE"] == "example"
    assert not {"AWS_ACCESS_KEY_ID", "AWS_SECRET_ACCESS_KEY", "AWS_ROLE_ARN", "AWS_ENDPOINT_URL", "TF_CLI_ARGS_apply",
                "TF_VAR_aws_account_id", "GITHUB_RUN_ID"} & owner.env.keys()
    owner.lock.close()


def test_missing_state_requires_successful_exact_key_inventory(tmp_path):
    owner = installer.Installer(config(), tmp_path / "operation")
    with patch.object(owner, "aws", return_value={"Contents": [{"Key": "tools/bootstrap/dev.tfstate.backup"}]}), patch.object(owner, "tf") as tf:
        assert owner.state("foundation", {}) is None
        tf.assert_not_called()
    with patch.object(owner, "aws", side_effect=Refused("denied")), pytest.raises(Refused, match="denied"):
        owner.state("foundation", {})
    with patch.object(owner, "aws", return_value={"Contents": [{"Key": "tools/bootstrap/dev.tfstate"}]}), patch.object(owner, "tf", side_effect=Refused("state unreadable")), pytest.raises(Refused):
        owner.state("foundation", {})
    owner.lock.close()


def test_no_saved_apply_interface():
    result = subprocess.run([sys.executable, str(ROOT / "modules/tools/installer.py"), "apply", "--config", "unused"], capture_output=True)
    assert result.returncode == 2 and b"invalid choice" in result.stderr


def test_build_lost_response_never_restarts_on_empty_inventory(tmp_path):
    owner = installer.Installer(config(), tmp_path / "operation")
    installer.write(owner.work / "shared-build.json", {"project": "example", "source": "bucket/unique.zip", "token": "original", "status": "starting", "build_id": None})
    with patch.object(owner, "output", return_value="example"), patch.object(owner, "aws", return_value={"ids": []}) as aws:
        with pytest.raises(Refused, match="uncertain original build"):
            owner.build("shared")
        assert not any("start-build" in call.args for call in aws.call_args_list)
    owner.lock.close()


def test_build_lost_response_recovers_only_original_unique_source(tmp_path):
    owner = installer.Installer(config(), tmp_path / "operation")
    installer.write(owner.work / "shared-build.json", {"project": "example", "source": "bucket/unique.zip", "token": "original", "status": "starting", "build_id": None})
    build = {"id": "example:original", "projectName": "example", "source": {"location": "bucket/unique.zip"}, "buildStatus": "SUCCEEDED"}
    with patch.object(owner, "output", return_value="example"), patch.object(owner, "aws", side_effect=[{"ids": ["example:original"]}, {"builds": [build]}, {"builds": [build]}]) as aws:
        owner.build("shared")
        assert not any("start-build" in call.args for call in aws.call_args_list)
        assert installer.read(owner.work / "shared-build.json")["build_id"] == "example:original"
    owner.lock.close()


def test_resume_never_clears_gateway_or_provider_grants(tmp_path):
    owner = installer.Installer(config(), tmp_path / "operation")
    owner.gateway = IDENTITY
    owner.states["shared"] = {"resources": [
        {"mode": "managed", "type": "aws_lambda_function", "name": "service", "instances": [{"index_key": 0, "attributes": {"arn": "shared"}}]},
        {"mode": "managed", "type": "aws_iam_role", "name": "browser_service", "instances": [{"index_key": 0, "attributes": {"arn": ROLE + "adp-dev-shared-tools-browser-service"}}]},
    ]}
    variables = owner.foundation_vars()
    assert variables["gateway_arn"] == IDENTITY["gateway_arn"]
    assert variables["interceptor_lambda_arn"].endswith(":live")
    assert variables["tools_browser_consumer_role_arn"].endswith("-browser-service")
    owner.lock.close()


def test_each_retry_generates_a_new_plan_and_reconciles_partial_apply(tmp_path):
    owner = installer.Installer(config(), tmp_path / "operation")
    calls = []
    states = iter([None, None, {"lineage": "original", "serial": 1}, {"lineage": "original", "serial": 1},
                   {"lineage": "original", "serial": 1}, {"lineage": "original", "serial": 2}])

    def initialize(stage, directory):
        directory.mkdir()
        return {}

    def tf(stage, env, *args):
        calls.append(args)
        if args[0] == "plan":
            Path(next(arg.removeprefix("-out=") for arg in args if arg.startswith("-out="))).write_bytes(b"fresh-plan")
        if args[0] == "show":
            return json.dumps(plan(resource("aws_kms_key.gateway"))).encode()
        if args[0] == "apply" and len([call for call in calls if call[0] == "apply"]) == 1:
            raise Refused("partial apply")
        return b""

    with patch.object(owner, "source"), patch.object(owner, "aws", return_value={"Account": ACCOUNT}), \
         patch.object(owner, "initialize", side_effect=initialize), patch.object(owner, "state", side_effect=lambda *args: next(states)), \
         patch.object(owner, "tf", side_effect=tf):
        with pytest.raises(Refused, match="partial apply"):
            owner.stage("foundation", VARIABLES, apply=True)
        assert owner.states["bootstrap"] == {"lineage": "original", "serial": 1}
        owner.stage("foundation", VARIABLES, apply=True)
    applies = [call[-1] for call in calls if call[0] == "apply"]
    assert len(applies) == 2 and applies[0] != applies[1]
    assert len([call for call in calls if call[0] == "plan"]) == 2
    assert owner.states["bootstrap"] == {"lineage": "original", "serial": 2}
    owner.lock.close()


@pytest.mark.parametrize("change", ["check_order", "object_order", "serial", "lineage", "check_status", "object_status",
                                  "check_address", "check_removed", "check_duplicate", "object_removed", "object_duplicate",
                                  "object_null", "resource", "output", "resource_order"])
def test_state_comparison_ignores_only_check_order_before_apply(tmp_path, change):
    owner = installer.Installer(config(), tmp_path / "operation")
    calls = []
    before = {"lineage": "original", "serial": 1, "outputs": {"value": "original"},
              "resources": [{"id": "first"}, {"id": "second"}], "check_results": [
                  {"object_kind": "resource", "config_addr": "aws_kms_key.gateway", "status": "pass", "objects": [
                      {"object_addr": "aws_kms_key.gateway[0]", "status": "pass"},
                      {"object_addr": "aws_kms_key.gateway[1]", "status": "pass"}]},
                  {"object_kind": "check", "config_addr": "check.target", "status": "pass", "objects": None}]}
    current = deepcopy(before)
    if change == "check_order":
        current["check_results"].reverse()
    elif change == "object_order":
        current["check_results"][0]["objects"].reverse()
    elif change in {"serial", "lineage"}:
        current[change] = 2 if change == "serial" else "foreign"
    elif change == "check_status":
        current["check_results"][0]["status"] = "fail"
    elif change == "object_status":
        current["check_results"][0]["objects"][0]["status"] = "fail"
    elif change == "check_address":
        current["check_results"][0]["config_addr"] = "aws_kms_key.other"
    elif change in {"check_removed", "check_duplicate", "object_removed", "object_duplicate"}:
        items = current["check_results"] if change.startswith("check_") else current["check_results"][0]["objects"]
        items.pop() if change.endswith("removed") else items.append(deepcopy(items[0]))
    elif change == "object_null":
        current["check_results"][1]["objects"] = []
    elif change == "resource":
        current["resources"][0]["id"] = "changed"
    elif change == "output":
        current["outputs"]["value"] = "changed"
    elif change == "resource_order":
        current["resources"].reverse()
    order_only = change in {"check_order", "object_order"}

    def initialize(stage, directory):
        directory.mkdir()
        return {}

    def tf(stage, env, *args):
        calls.append(args)
        if args[0] == "plan":
            Path(next(arg.removeprefix("-out=") for arg in args if arg.startswith("-out="))).write_bytes(b"fresh-plan")
        if args[0] == "show":
            return json.dumps(plan(resource("aws_kms_key.gateway"))).encode()
        return b""

    with patch.object(owner, "source"), patch.object(owner, "aws", return_value={"Account": ACCOUNT}), \
         patch.object(owner, "initialize", side_effect=initialize), \
         patch.object(owner, "state", side_effect=[before, current, current]), patch.object(owner, "tf", side_effect=tf):
        if order_only:
            assert owner.stage("foundation", VARIABLES, apply=True)["status"] == "applied"
        else:
            with pytest.raises(Refused, match="state changed"):
                owner.stage("foundation", VARIABLES, apply=True)
    assert any(call[0] == "apply" for call in calls) == order_only
    assert json.loads(next(owner.attempt.glob("foundation-*/before.private.json")).read_text()) == before
    owner.lock.close()


@pytest.mark.parametrize("outcome", ["exists", "denied"])
def test_partial_shared_image_build_reuses_tag_and_never_builds_after_denied_read(tmp_path, outcome):
    # Run the real leaf script from a source archive (no Git required). Fake AWS
    # handles only the expected source digest query; Docker must never execute.
    source = tmp_path / "source"
    script = source / "modules/tools/agentcore/infra/build-image.sh"
    script.parent.mkdir(parents=True)
    script.write_text((ROOT / "modules/tools/agentcore/infra/build-image.sh").read_text())
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    aws = bin_dir / "aws"
    aws.write_text("#!/usr/bin/env python3\nimport sys\na=sys.argv[1:]\n"
                   f"if a[:2] == ['sts','get-caller-identity']: print('{ACCOUNT}')\n"
                   "elif a[:2] == ['ecr','describe-images']:\n"
                   + (" print('sha256:' + 'c'*64)\n" if outcome == "exists" else " print('AccessDeniedException', file=sys.stderr); sys.exit(1)\n")
                   + "else: sys.exit(97)\n")
    aws.chmod(0o700)
    docker = bin_dir / "docker"
    marker = tmp_path / "docker-called"
    docker.write_text(f"#!/bin/sh\ntouch '{marker}'\nexit 99\n")
    docker.chmod(0o700)
    result = subprocess.run(["bash", str(script), f"{ACCOUNT}.dkr.ecr.{REGION}.amazonaws.com/example-shared-tools", "--push"],
                            env={**os.environ, "PATH": str(bin_dir) + ":" + os.environ["PATH"], "ADP_SOURCE_SHA": SOURCE}, capture_output=True)
    assert not marker.exists()
    assert result.returncode == (0 if outcome == "exists" else 1)
    if outcome == "exists":
        assert result.stdout.decode().strip().endswith("@sha256:" + "c" * 64)


def operator_identity():
    return {"Account": ACCOUNT, "Arn": f"arn:aws:sts::{ACCOUNT}:assumed-role/example-operator/original-session",
            "UserId": "AROAEXAMPLE:original-session"}


def operator_role():
    return {"Arn": ROLE + "example-operator", "RoleName": "example-operator", "RoleId": "AROAEXAMPLE"}


def test_current_sts_session_must_be_the_explicit_iam_verifier():
    assert installer.deployment_verifier(config(), operator_identity(), operator_role())["role_id"] == "AROAEXAMPLE"


@pytest.mark.parametrize("field,value", [
    ("Account", "123456789012"), ("Arn", f"arn:aws:sts::{ACCOUNT}:assumed-role/other-operator/original-session"),
    ("Arn", f"arn:aws:sts::{ACCOUNT}:assumed-role/example-operator/other-session"),
    ("Arn", f"arn:aws:sts::{ACCOUNT}:assumed-role/example-operator/original-session/extra"),
    ("UserId", "AROAOTHER:original-session"), ("UserId", "AROAEXAMPLE:other-session"),
])
def test_operator_account_role_and_session_mismatch_refused(field, value):
    identity = operator_identity()
    identity[field] = value
    with pytest.raises(Refused):
        installer.deployment_verifier(config(), identity, operator_role())


@pytest.mark.parametrize("field,value", [("Arn", ROLE + "other-operator"), ("RoleId", "AROACHANGED"), ("RoleName", "other-operator")])
def test_iam_readback_must_match_current_session(field, value):
    role = operator_role()
    role[field] = value
    with pytest.raises(Refused):
        installer.deployment_verifier(config(), operator_identity(), role)


def test_explicit_verifier_preserves_default_maintenance_policy_without_native_authority():
    original = invocation_policy(VARIABLES, IDENTITY["gateway_arn"])
    assert invocation_policy({**VARIABLES, "gateway_primary_verifier_role_arn": ""}, IDENTITY["gateway_arn"]) == original
    selected = invocation_policy({**VARIABLES, "gateway_primary_verifier_role_arn": ROLE + "example-operator"}, IDENTITY["gateway_arn"])
    assert selected["Statement"][0] == original["Statement"][0]
    assert selected["Statement"][1]["Principal"] == {"AWS": [ROLE + "example-operator"]}
    assert selected["Statement"][2]["Condition"]["ArnNotEquals"]["aws:PrincipalArn"] == [VARIABLES["tools_facade_role_arn"], ROLE + "example-operator"]
    assert "ADP-Agent-dev-platform" not in json.dumps(selected) and "kms:" not in json.dumps(selected)
    with pytest.raises(Refused):
        invocation_policy({**VARIABLES, "gateway_primary_verifier_role_arn": "arn:aws:iam::123456789012:role/foreign"}, IDENTITY["gateway_arn"])


def test_accepted_customer_cluster_and_stage_reach_facade_image_validation(tmp_path):
    selected = config()
    selected["core"].update(cluster="1customer-cluster", api_stage="Customer_Stage-1")
    installer.configuration(selected)
    runtime = binding()
    runtime["cluster"] = selected["core"]["cluster"]
    runtime["auth_base"] = runtime["auth_base"].removesuffix("dev") + selected["core"]["api_stage"]
    runtime_validate(runtime)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    calls = tmp_path / "calls.jsonl"
    aws = bin_dir / "aws"
    parameters = {"gateway-url": IDENTITY["gateway_url"], "assertion-signing-key-arn": runtime["assertion_key_arn"],
                  "execution-table-name": runtime["execution_table"], "caller-role-arn": runtime["facade_role_arn"],
                  "reconciler-signing-key-arn": runtime["reconciler_key_arn"], "apigw-invoke-url": runtime["auth_base"]}
    provider = {"FunctionArn": f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:adp-dev-shared-tools-shared",
                "Role": ROLE + "adp-dev-shared-tools-shared-lambda", "State": "Active", "LastUpdateStatus": "Successful",
                "Environment": {"Variables": {"ADP_TOOLS_RECONCILER_KEY_ARN": runtime["reconciler_key_arn"],
                                              "ADP_TOOLS_RECONCILER_ROLE_ARN": ROLE + "adp-dev-role-tools-reconciler"}}}
    aws.write_text("#!/usr/bin/env python3\nimport sys,json,pathlib\na=sys.argv[1:]\n"
                   f"with pathlib.Path({str(calls)!r}).open('a') as f: f.write(json.dumps(a)+'\\n')\n"
                   f"params={parameters!r}\nprovider={provider!r}\n"
                   "if a[:2]==['ssm','get-parameter']: print(params[a[a.index('--name')+1].rsplit('/',1)[1]])\n"
                   "elif a[:2]==['lambda','get-function-configuration']: print(json.dumps(provider))\n"
                   "elif a[:2]==['eks','update-kubeconfig']: pass\n"
                   "else: sys.exit(97)\n")
    aws.chmod(0o700)
    kubectl = bin_dir / "kubectl"
    kubectl.write_text("#!/bin/sh\nexit 0\n")
    kubectl.chmod(0o700)
    revision = subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT, text=True).strip()
    env = {key: value for key, value in os.environ.items() if not key.startswith("ADP_")}
    env.update(PATH=str(bin_dir) + ":" + os.environ["PATH"], ADP_TOOLS_ENVIRONMENT="dev", ADP_TOOLS_AWS_REGION=REGION,
               ADP_TOOLS_ACCOUNT_ID=ACCOUNT, ADP_TOOLS_EKS_CLUSTER_NAME=selected["core"]["cluster"],
               ADP_TOOLS_STATE_BUCKET="example-tools-state", ADP_SOURCE_REVISION=revision,
               ADP_TOOLS_FACADE_ROLLBACK_IMAGE="stop-after-input-validation")
    result = subprocess.run(["bash", str(ROOT / "modules/tools/facade/deploy.sh")], env=env, capture_output=True)
    assert result.returncode == 2
    assert any(json.loads(line)[:2] == ["ecr", "describe-images"] for line in calls.read_text().splitlines())
    assert b"Unexpected gateway invoke URL" not in result.stderr
