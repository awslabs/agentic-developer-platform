"""Run pin adoption and the real foundation apply wrapper with offline executables."""

import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest


MODULE = Path(__file__).resolve().parents[1]
HELPER = MODULE / "scripts/adopt-crew-model-pin.py"
ADDRESS = 'aws_ssm_parameter.stage["crew-model-id"]'
ACCOUNT = "111122223333"
PREFIX = "/adp/dev/dev-box/"
NAME = PREFIX + "crew-model-id"
ARN = f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter{NAME}"
SOURCE = "a" * 40
IMAGE = "ami-0123456789abcdef0"
PROFILE = "profile-r1"
REVISION = "base-crew-" + PROFILE


SHIM = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
tool, args = Path(sys.argv[0]).name, sys.argv[1:]
path = Path(os.environ['FIXTURE_STATE'])
state = json.loads(path.read_text())
with open(os.environ['FIXTURE_LOG'], 'a') as stream:
    stream.write(json.dumps([tool, *args]) + '\n')
operation = ':'.join(args[:2]) if tool == 'aws' else args[1]
if state.get('deny') == tool + ':' + operation:
    sys.exit('AccessDenied: fixture denies ' + operation)
def flag(key): return args[args.index(key) + 1]
def save(): path.write_text(json.dumps(state))
if tool == 'aws':
    if operation == 'sts:get-caller-identity': result = {'Account':state['account']}
    elif operation == 'ssm:get-parameters':
        names = args[args.index('--names')+1:]
        names = names[:next((i for i, value in enumerate(names) if value.startswith('--')), len(names))]
        result = {'Parameters':[state['parameters'][name] for name in names if name in state['parameters']],
                  'InvalidParameters':[name for name in names if name not in state['parameters']]}
    elif operation == 'ssm:describe-parameters': result = {'Parameters':state['metadata']}
    elif operation == 'ssm:list-tags-for-resource': result = {'TagList':state['tags']}
    elif operation == 'ec2:describe-images': result = {'Images':state['images']}
    else: sys.exit('Unexpected AWS operation: ' + operation)
    print(json.dumps(result))
elif tool == 'terraform':
    if operation == 'init': pass
    elif operation == 'show':
        if len(args) > 3: print(json.dumps({'resource_changes':[]}))
        else: print(json.dumps(state['foundation']))
    elif operation == 'import':
        assert args[-2:] == [os.environ['FIXTURE_ADDRESS'], os.environ['FIXTURE_NAME']]
        assert '-input=false' in args and '-var-file=' + os.environ['FIXTURE_TFVARS'] in args
        state['foundation'] = {'values':{'root_module':{'resources':[state['resource']]}}}
        if state.get('mutate_import'): state['parameters'][os.environ['FIXTURE_NAME']]['Version'] += 1
        save()
        print('Import successful!\n\nThe resources that were imported are shown above.')
    elif operation in ('plan', 'apply'):
        resources = ((state.get('foundation') or {}).get('values') or {}).get('root_module', {}).get('resources', [])
        managed = any(row['address'] == os.environ['FIXTURE_ADDRESS'] for row in resources)
        if os.environ['FIXTURE_NAME'] in state['parameters'] and not managed:
            sys.exit('ParameterAlreadyExists: creating SSM Parameter')
        if operation == 'plan':
            output = next(value.split('=', 1)[1] for value in args if value.startswith('-out='))
            Path(output).write_text('fresh fixture plan')
        elif any(value.endswith('.tfplan') for value in args):
            assert Path(args[-1]).read_text() == 'fresh fixture plan'
        print('Terraform ' + operation + ' succeeded')
    else: sys.exit('Unexpected Terraform operation: ' + operation)
else: sys.exit('Unexpected executable: ' + tool)
'''


@pytest.fixture
def pin(tmp_path):
    def parameter(key, value):
        name = PREFIX + key
        return {"Name": name, "Value": value, "ARN": f"arn:aws:ssm:us-east-1:{ACCOUNT}:parameter{name}",
                "Type": "String", "DataType": "text", "Version": 2, "LastModifiedDate": "2026-01-01T00:00:00Z"}

    values = {"crew-model-id": "approved-model", "image-id": IMAGE, "image-revision": REVISION,
              "image-source-revision": SOURCE, "profile-revision": PROFILE}
    state = {"account": ACCOUNT, "foundation": {"format_version": "1.0"},
             "parameters": {PREFIX + key: parameter(key, value) for key, value in values.items()},
             "metadata": [{"Name": NAME, "Type": "String", "Tier": "Standard", "DataType": "text",
                           "Version": 2, "LastModifiedUser": f"arn:aws:iam::{ACCOUNT}:role/image-builder",
                           "LastModifiedDate": "2026-01-01T00:00:00Z", "Policies": []}],
             "tags": [], "images": [{"ImageId": IMAGE, "OwnerId": ACCOUNT, "Tags": [
                 {"Key": key, "Value": value} for key, value in {
                     "adp:component": "dev-box", "adp:image-revision": REVISION,
                     "adp:source-revision": SOURCE, "adp:profile-revision": PROFILE}.items()]}],
             "resource": {"address": ADDRESS, "mode": "managed", "type": "aws_ssm_parameter",
                          "values": {"name": NAME, "arn": ARN, "type": "String", "value": "approved-model"}}}
    binaries = tmp_path / "bin"
    binaries.mkdir()
    for name in ("aws", "terraform"):
        binary = binaries / name
        binary.write_text(SHIM)
        binary.chmod(0o755)
    state_path, log = tmp_path / "state.json", tmp_path / "calls.jsonl"
    receipt = tmp_path / "release/crew-model-pin-adoption.json"
    tfvars = tmp_path / "private foundation.tfvars"
    tfvars.write_text('account_id = "111122223333"\n')
    foundation = tmp_path / "foundation"
    foundation.mkdir()
    env = dict(os.environ, PATH=f"{binaries}:{os.environ['PATH']}", FIXTURE_STATE=str(state_path),
               FIXTURE_LOG=str(log), FIXTURE_ADDRESS=ADDRESS, FIXTURE_NAME=NAME, FIXTURE_TFVARS=str(tfvars),
               FIXTURE_TF_DIR=str(foundation), FIXTURE_BACKEND=str(tmp_path / "original-backend.hcl"),
               ACCOUNT_ID=ACCOUNT, ENVIRONMENT="dev", AWS_REGION="us-east-1", DEPLOYMENT_ID="customer-box",
               CREW_MODEL_ID="approved-model", IMAGE_ID=IMAGE, IMAGE_REVISION=REVISION,
               RELEASE_SOURCE_REVISION=SOURCE, SOURCE_SHA="b" * 40, PROFILE_REVISION=PROFILE,
               SCRIPT_DIR=str(MODULE / "scripts"), RELEASE_DIR=str(receipt.parent), WORK_DIR=str(tmp_path),
               DRY_RUN="false", UPDATE_MODE="true", CONFIRM_DESTRUCTIVE="false")

    class Pin:
        def run(self, wrapper=False):
            state_path.write_text(json.dumps(state))
            if wrapper:
                # Execute the actual stage wrapper, not a reproduction. The fake
                # provider rejects the RC42 collision unless adoption precedes planning.
                source = (MODULE / "scripts/deploy-dev-box.sh").read_text()
                function = "tf_apply() {" + source.split("tf_apply() {", 1)[1].split("\n}\n", 1)[0] + "\n}\n"
                script = 'set -euo pipefail\nfail() { echo "$*" >&2; exit 1; }\n' + function
                script += 'tf_apply dev-box "$FIXTURE_TF_DIR" "$FIXTURE_BACKEND" -var-file="$FIXTURE_TFVARS" -var "crew_model_id=$CREW_MODEL_ID"\n'
                argv = ["bash", "-c", script]
            else:
                argv = [sys.executable, str(HELPER)]
                for name, value in {"account": ACCOUNT, "environment": "dev", "region": "us-east-1",
                                    "deployment-id": "customer-box", "model": env["CREW_MODEL_ID"],
                                    "image-id": IMAGE, "image-revision": REVISION, "source-revision": SOURCE,
                                    "profile-revision": PROFILE, "terraform-dir": str(foundation),
                                    "receipt": str(receipt)}.items():
                    argv += ["--" + name, value]
                argv += ["--", "-var-file=" + str(tfvars), "-var", "crew_model_id=" + env["CREW_MODEL_ID"]]
            return subprocess.run(argv, env=env, capture_output=True, text=True)

        def manage(self):
            state["foundation"] = {"values": {"root_module": {"resources": [copy.deepcopy(state["resource"])]}}}

        @property
        def calls(self):
            return [json.loads(row) for row in log.read_text().splitlines()]

        @property
        def result(self):
            return json.loads(receipt.read_text())

        @property
        def live(self):
            return json.loads(state_path.read_text())

    fixture = Pin()
    fixture.state, fixture.env, fixture.receipt = state, env, receipt
    return fixture


@pytest.mark.parametrize("empty_state", [{"format_version": "1.0"}, {}, None, {"values": None}])
def test_pre_pinned_first_install_preserves_bootstrap_and_imports_only_model(pin, empty_state):
    pin.state["foundation"] = empty_state
    before = copy.deepcopy(pin.state)
    result = pin.run()
    assert result.returncode == 0, result.stderr
    assert pin.result["status"] == "imported"
    assert pin.result["live_value_metadata_tags_unchanged"] is True
    assert pin.result["image_release"]["image-source-revision"] == SOURCE
    assert pin.result["parameter_version"] == 2
    assert pin.receipt.stat().st_mode & 0o777 == 0o600
    for field in ("parameters", "metadata", "tags", "images"):
        assert pin.live[field] == before[field]
    imports = [call for call in pin.calls if call[0] == "terraform" and call[2] == "import"]
    assert len(imports) == 1 and imports[0][-2:] == [ADDRESS, NAME]
    assert not any(call[0] == "aws" and call[2].startswith(("put", "delete", "add", "remove")) for call in pin.calls)


@pytest.mark.parametrize("update", [False, True])
def test_real_stage_adopts_before_fresh_foundation_plan_and_apply(pin, update):
    pin.env["UPDATE_MODE"] = str(update).lower()
    result = pin.run(wrapper=True)
    assert result.returncode == 0, result.stderr
    operations = [call[2] for call in pin.calls if call[0] == "terraform"]
    assert operations == (["init", "show", "import", "plan", "show", "apply"] if update
                          else ["init", "show", "import", "apply"])
    assert pin.result["status"] == "imported"
    # The installer has a newer HEAD, while the retained image keeps its own source.
    assert pin.env["SOURCE_SHA"] != pin.result["image_release"]["image-source-revision"]


def test_existing_foundation_allows_explicit_model_update_without_adoption(pin):
    pin.manage()
    pin.env["CREW_MODEL_ID"] = "new-approved-model"
    pin.state["images"] = []  # Tracked pins no longer depend on bootstrap image validation.
    result = pin.run(wrapper=True)
    assert result.returncode == 0, result.stderr
    assert pin.result["status"] == "already_managed"
    assert [call[2] for call in pin.calls if call[0] == "terraform"] == ["init", "show", "plan", "show", "apply"]
    plan = next(call for call in pin.calls if call[0] == "terraform" and call[2] == "plan")
    assert "crew_model_id=new-approved-model" in plan
    assert not any(call[0] == "aws" and call[1] == "ssm" for call in pin.calls)


def test_absent_pin_uses_ordinary_create(pin):
    del pin.state["parameters"][NAME]
    result = pin.run(wrapper=True)
    assert result.returncode == 0, result.stderr
    assert pin.result["status"] == "absent"
    assert not any(call[0] == "terraform" and call[2] == "import" for call in pin.calls)


@pytest.mark.parametrize("conflict", ["identity", "parameter-account", "parameter-model", "parameter-type",
                                     "image-account", "image-tag", "image-id", "image-revision", "image-source-revision",
                                     "profile-revision", "missing-release-pin", "tags", "tier", "description", "policy"])
def test_incompatible_existing_pin_stops_before_import_and_plan(pin, conflict):
    state = pin.state
    if conflict == "identity":
        state["account"] = "999900001111"
    elif conflict == "parameter-account":
        state["parameters"][NAME]["ARN"] = ARN.replace(ACCOUNT, "999900001111")
    elif conflict == "parameter-model":
        state["parameters"][NAME]["Value"] = "other-model"
    elif conflict == "parameter-type":
        state["parameters"][NAME]["Type"] = "SecureString"
    elif conflict == "image-account":
        state["images"][0]["OwnerId"] = "999900001111"
    elif conflict == "image-tag":
        state["images"][0]["Tags"][0]["Value"] = "another-component"
    elif conflict == "missing-release-pin":
        del state["parameters"][PREFIX + "image-source-revision"]
    elif conflict == "tags":
        state["tags"] = [{"Key": "adp:deployment-id", "Value": "another-installation"}]
    elif conflict == "tier":
        state["metadata"][0]["Tier"] = "Advanced"
    elif conflict == "description":
        state["metadata"][0]["Description"] = "Retained separately owned metadata"
    elif conflict == "policy":
        state["metadata"][0]["Policies"] = [{"PolicyText": "retained-policy"}]
    else:
        state["parameters"][PREFIX + conflict]["Value"] = "different-release"
    result = pin.run(wrapper=True)
    assert result.returncode != 0 and "adoption refused" in result.stderr, result.stdout
    assert not pin.receipt.exists()
    assert not any(call[0] == "terraform" and call[2] in ("import", "plan", "apply") for call in pin.calls)


@pytest.mark.parametrize("denied", ["aws:ssm:get-parameters", "aws:ssm:describe-parameters", "terraform:show", "terraform:import"])
def test_denied_read_or_import_is_not_absence_or_success(pin, denied):
    pin.state["deny"] = denied
    result = pin.run(wrapper=True)
    assert result.returncode != 0 and "AccessDenied" in result.stderr
    assert not pin.receipt.exists()
    assert not any(call[0] == "terraform" and call[2] in ("plan", "apply") for call in pin.calls)


def test_duplicate_state_ownership_is_refused_even_after_canonical_address(pin):
    pin.manage()
    duplicate = copy.deepcopy(pin.state["resource"])
    duplicate["address"] = 'module.other.aws_ssm_parameter.pin'
    pin.state["foundation"]["values"]["root_module"]["child_modules"] = [{"resources": [duplicate]}]
    result = pin.run()
    assert result.returncode != 0 and "Another address already owns" in result.stderr
    assert not any(call[0] == "terraform" and call[2] == "import" for call in pin.calls)


def test_incompatible_tracked_address_is_refused(pin):
    pin.manage()
    pin.state["foundation"]["values"]["root_module"]["resources"][0]["values"]["arn"] = ARN.replace(ACCOUNT, "999900001111")
    result = pin.run()
    assert result.returncode != 0 and "incompatible parameter" in result.stderr


def test_live_change_during_import_stops_before_plan_preserving_imported_state(pin):
    pin.state["mutate_import"] = True
    result = pin.run(wrapper=True)
    assert result.returncode != 0 and "changed during state adoption" in result.stderr
    assert pin.live["foundation"]["values"]["root_module"]["resources"][0]["address"] == ADDRESS
    assert not pin.receipt.exists()
    assert not any(call[0] == "terraform" and call[2] in ("plan", "apply") for call in pin.calls)


def test_compatible_foundation_tags_are_preserved_during_adoption(pin):
    pin.state["tags"] = [{"Key": key, "Value": value} for key, value in {
        "adp:source-revision": SOURCE, "adp:deployment-id": "customer-box", "adp:component": "dev-box"}.items()]
    result = pin.run()
    assert result.returncode == 0, result.stderr
    assert pin.live["tags"] == pin.state["tags"]


def test_dry_run_does_not_inspect_or_import_state(pin):
    pin.env["DRY_RUN"] = "true"
    result = pin.run(wrapper=True)
    assert result.returncode == 0, result.stderr
    assert len(pin.calls) == 1 and pin.calls[0][2] == "init"
    assert not pin.receipt.exists()
