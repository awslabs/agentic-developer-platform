"""Full installs expose signed controls while retaining opt-outs and ownership."""
import copy
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
ROOT = SCRIPTS.parents[1]
sys.path.insert(0, str(SCRIPTS))
import agent_control_inputs as control  # noqa: E402

ACCOUNT, REGION, ENV = "123456789012", "us-east-1", "test"
NAME = f"/adp/{ENV}/gateway/feature-agent-control"


def response(value="true"):
    return {"Parameters": [{"Name": NAME, "Type": "String", "Value": value,
                             "ARN": f"arn:aws:ssm:{REGION}:{ACCOUNT}:parameter{NAME}"}], "InvalidParameters": []}


@pytest.mark.parametrize("saved,explicit,maintenance,expected", [
    (None, None, False, True), (None, True, False, True),
    (False, True, False, False), (True, False, False, False),
    (None, False, False, False), (True, None, False, True),
    (None, None, True, False), (None, True, True, False),
    (True, None, True, True), (False, None, True, False),
])
def test_full_install_defaults_and_retained_independent_disables(saved, explicit, maintenance, expected):
    assert control.choose(saved, explicit, maintenance=maintenance) is expected


@pytest.mark.parametrize("value", ["true", "false", 1, 0, {}, []])
def test_non_boolean_intent_is_not_enablement(value):
    with pytest.raises(ValueError):
        control.choose(value)
    with pytest.raises(ValueError):
        control.choose(None, value)


@pytest.mark.parametrize("value", ["true", "false"])
def test_exact_legacy_parameter_keeps_value_before_canonical_import(monkeypatch, value):
    calls = []
    def read(region, *args):
        calls.append((region, *args))
        return response(value) if args[1] == "get-parameters" else {"TagList": []}
    monkeypatch.setattr(control, "aws", read)
    assert control.live_setting(ACCOUNT, REGION, ENV) is (value == "true")
    assert calls == [(REGION, "ssm", "get-parameters", "--names", NAME),
                     (REGION, "ssm", "list-tags-for-resource", "--resource-type", "Parameter", "--resource-id", NAME)]


def test_only_exact_missing_parameter_allows_new_default(monkeypatch):
    monkeypatch.setattr(control, "aws", lambda *args: {"Parameters": [], "InvalidParameters": [NAME]})
    assert control.live_setting(ACCOUNT, REGION, ENV) is None
    for document in ({}, {"Parameters": [], "InvalidParameters": []},
                     {"Parameters": [], "InvalidParameters": [NAME + "other"]}):
        monkeypatch.setattr(control, "aws", lambda *args: document)
        with pytest.raises(ValueError):
            control.live_setting(ACCOUNT, REGION, ENV)


@pytest.mark.parametrize("key,value", [("Type", "SecureString"), ("Value", "TRUE"), ("Value", ""),
                                      ("Name", NAME + "other"), ("ARN", "arn:aws:ssm:us-east-1:999999999999:parameter" + NAME)])
def test_foreign_or_malformed_legacy_parameter_refuses_adoption(monkeypatch, key, value):
    document = response()
    document["Parameters"][0][key] = value
    monkeypatch.setattr(control, "aws", lambda *args: document)
    with pytest.raises(ValueError):
        control.live_setting(ACCOUNT, REGION, ENV)


@pytest.mark.parametrize("key,value", [("Project", "other"), ("Module", "foreign"), ("Environment", "prod")])
def test_conflicting_ownership_tags_refuse_adoption(monkeypatch, key, value):
    monkeypatch.setattr(control, "aws", lambda region, *args: response() if args[1] == "get-parameters"
                        else {"TagList": [{"Key": key, "Value": value}]})
    with pytest.raises(ValueError, match="ownership"):
        control.live_setting(ACCOUNT, REGION, ENV)


def test_denied_reads_do_not_become_an_enabled_default(monkeypatch):
    monkeypatch.setattr(control.subprocess, "run", lambda *args, **kwargs:
                        subprocess.CompletedProcess([], 254, "", "AccessDenied"))
    with pytest.raises(ValueError, match="Cannot read"):
        control.live_setting(ACCOUNT, REGION, ENV)


def owner(value="false"):
    return {"format_version": "1.0", "values": {"root_module": {"resources": [{
        "address": control.ADDRESS, "mode": "managed", "type": "aws_ssm_parameter",
        "values": {"name": NAME, "value": value},
    }]}}}


def test_root_owner_and_old_resource_value_survive_missing_output():
    assert control.retained_settings(control.from_show(owner(), ENV)) == {control.GATEWAY: False}
    assert control.from_show({"format_version": "1.0"}, ENV) == {}
    assert control.retained_settings({}) == {}


@pytest.mark.parametrize("change", ["address", "module", "name", "duplicate"])
def test_different_or_ambiguous_state_owner_refused(change):
    document = owner()
    module = document["values"]["root_module"]
    row = module["resources"][0]
    if change == "address":
        row["address"] = "aws_ssm_parameter.other"
    if change == "module":
        row["address"] = "module.other." + control.ADDRESS
        document["values"]["root_module"] = {"child_modules": [module]}
    if change == "name":
        row["values"]["name"] = NAME + "other"
    if change == "duplicate":
        module["resources"].append(copy.deepcopy(row))
    with pytest.raises(ValueError):
        control.retained_settings(control.from_show(document, ENV))


def test_both_upgrade_paths_retain_worker_and_gateway_opt_out(monkeypatch):
    spec = importlib.util.spec_from_file_location("control_upgrade_state", SCRIPTS / "upgrade-state.py")
    upgrade = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(upgrade)
    for portable in ("true", "false"):
        monkeypatch.setenv("ADP_PORTABLE_RELEASE_CONFIG", portable)
        for module, key in (("gateway", control.GATEWAY), ("webhook-ingress", control.WORKER)):
            state = {"outputs": {"release_configuration": {"value": {key: False}}}}
            assert upgrade.release_settings(state, module)[key] is False


@pytest.mark.parametrize("live,explicit,maintenance,expected", [
    (None, None, False, True), (False, True, False, False), (True, False, False, False),
    (None, False, False, False), (None, None, True, False), (True, None, True, True),
])
def test_real_input_cli_and_installer_binding(tmp_path, live, explicit, maintenance, expected):
    fake = tmp_path / "aws"
    fake.write_text('''#!/usr/bin/env python3
import json, os, sys
if sys.argv[2] == 'get-parameters': print(os.environ['TEST_PARAMETER'])
else: print('{"TagList": []}')
''')
    fake.chmod(0o700)
    selections = tmp_path / "gateway.tfvars"
    selections.write_text("" if explicit is None else f"feature_agent_control_enabled = {str(explicit).lower()}\n")
    (tmp_path / "worker-installation.json").write_text(json.dumps({
        "account": ACCOUNT, "region": REGION, "environment": ENV,
        "initial_mode": "maintenance" if maintenance else "fresh"}))
    document = response(str(live).lower()) if live is not None else {"Parameters": [], "InvalidParameters": [NAME]}
    result = subprocess.run([sys.executable, str(SCRIPTS / "agent_control_inputs.py"), "--account", ACCOUNT,
                             "--region", REGION, "--environment", ENV, "--var-file", str(selections),
                             "--worker-installation-directory", str(tmp_path)],
                            input=json.dumps({"format_version": "1.0"}), text=True, capture_output=True,
                            env={**os.environ, "PATH": str(tmp_path) + os.pathsep + os.environ["PATH"],
                                 "TEST_PARAMETER": json.dumps(document)})
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout) == {control.GATEWAY: expected}


def test_infra_workflows_and_local_updates_use_same_selected_input():
    # A retained false must reach both the initial and convergence plans. This
    # catches wiring regressions that unit-testing the selector alone misses.
    for filename in ("gateway-infra-plan.yml", "gateway-infra-apply.yml"):
        source = (ROOT / ".github/workflows" / filename).read_text()
        assert "platform/scripts/agent_control_inputs.py" in source
        statements = []
        lines = iter(source.splitlines())
        for line in lines:
            if line.lstrip().startswith("terraform plan "):
                command = [line]
                while command[-1].rstrip().endswith("\\"):
                    command.append(next(lines))
                statements.append("\n".join(command))
        assert statements and all('ADP_GATEWAY_CONTROL_INPUTS' in statement for statement in statements)
    source = (SCRIPTS / "deploy-all.sh").read_text()
    assert source.index('agent_control_inputs.py') < source.index('"aws_ssm_parameter.feature_agent_control=')
    assert 'CONTEXT_ARGS+=(-var-file="$ADP_GATEWAY_CONTROL_INPUTS")' in (SCRIPTS / "terraform-update.sh").read_text()
