"""The self-managed stage produces the same fail-closed manifest as the workflow."""

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path

import pytest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SPEC = importlib.util.spec_from_file_location("dev_box_self_managed_release", SCRIPTS / "self_managed_release.py")
MODULE = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(MODULE)

SOURCE = "a" * 40


def outputs(**context_overrides):
    context = {
        "account_id": "000000000000",
        "environment": "dev",
        "region": "us-east-1",
        "deployment_id": "example-deployment",
        "image_id": "ami-0123456789abcdef0",
        "image_revision": "base-20261017-aaaaaaaaaaaa",
        "template_revision": "r1",
        "instance_size": "m6i.xlarge",
        "workspace_disk_gb": 100,
        "allowed_sizes": ["m6i.xlarge"],
        "max_disk_gb": 100,
        "private_subnet_id": "subnet-0123456789abcdef0",
        "gateway_security_group_id": "sg-11111111111111111",
        "ssm_endpoint_security_group_id": "sg-22222222222222222",
        "controller_principal_arn": "arn:aws:iam::000000000000:role/adp-dev-dev-box-controller-runtime",
        "kms_key_arn": "arn:aws:kms:us-east-1:000000000000:key/00000000-0000-0000-0000-000000000000",
        "dashboard_enabled": False,
        "run_table_arn": "arn:aws:dynamodb:us-east-1:000000000000:table/adp-dev-webhook-events",
        "run_table_kms_key_arn": "",
        "gateway_execute_arn": "",
        "crew_profile_revision": "",
        "crew_model_id": "",
    }
    context.update(context_overrides)
    return {"release_context": {"sensitive": False, "type": "object", "value": context}}


def test_manifest_matches_the_workflow_shape_and_is_deterministic():
    manifest = MODULE.build_manifest(outputs(), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)
    again = MODULE.build_manifest(outputs(), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)
    assert manifest == again
    assert manifest["component"] == "dev-box" and manifest["controller_status"] == "absent"
    assert manifest["source_revision"] == manifest["definition_revision"] == SOURCE
    assert manifest["run_table_arn"].endswith("adp-dev-webhook-events")
    assert "run_table_kms_key_arn" not in manifest, "an AWS-owned key leaves no field (and no digest change)"
    assert "gateway_execute_arn" not in manifest and "crew_model_id" not in manifest
    assert "self-managed" not in json.dumps(manifest), "the connection label enters only as a digest"
    assert len(manifest["manifest_sha256"]) == 64
    assert manifest["correlation"] == MODULE.correlation(outputs()["release_context"]["value"], SOURCE)


def test_pinned_crew_profile_carries_the_gateway_route_and_dashboard():
    manifest = MODULE.build_manifest(
        outputs(gateway_execute_arn="arn:aws:execute-api:us-east-1:000000000000:abc123/dev", crew_profile_revision="crew-r1",
                crew_model_id="example-model", dashboard_enabled=True),
        source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64,
    )
    assert manifest["gateway_execute_arn"].endswith("abc123/dev") and manifest["crew_model_id"] == "example-model"
    assert manifest["crew_profile_revision"] == "crew-r1" and manifest["dashboard_enabled"] is True


def test_customer_kms_run_registry_records_the_key_the_foundation_granted():
    key = "arn:aws:kms:us-east-1:000000000000:key/11111111-2222-3333-4444-555555555555"
    manifest = MODULE.build_manifest(outputs(run_table_kms_key_arn=key), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)
    assert manifest["run_table_kms_key_arn"] == key
    plain = MODULE.build_manifest(outputs(), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)
    assert plain["manifest_sha256"] != manifest["manifest_sha256"]
    # The foundation output may predate the field (release_context without the key).
    legacy = outputs()
    del legacy["release_context"]["value"]["run_table_kms_key_arn"]
    assert MODULE.build_manifest(legacy, source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64) == plain


@pytest.mark.parametrize("overrides,message", [
    ({"image_revision": ""}, "image_revision is empty"),
    ({"run_table_kms_key_arn": "arn:aws:kms:us-east-1:999999999999:key/11111111-2222-3333-4444-555555555555"}, "invalid run registry key"),
    ({"run_table_arn": "", "run_table_kms_key_arn": "arn:aws:kms:us-east-1:000000000000:key/11111111-2222-3333-4444-555555555555"},
     "run registry key requires the approved run table"),
    ({"image_id": "not-an-ami"}, "invalid image"),
    ({"controller_principal_arn": "someone"}, "invalid controller principal"),
    ({"workspace_disk_gb": 101}, "invalid workspace disk size"),
])
def test_refuses_incomplete_or_foreign_release_context(overrides, message):
    with pytest.raises(ValueError, match=message):
        MODULE.build_manifest(outputs(**overrides), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)


def test_missing_release_context_is_an_actionable_error(tmp_path, capsys):
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps({"launch_template_id": {"value": "lt-1"}}))
    code = MODULE.main(["--outputs", str(path), "--source-revision", SOURCE, "--infra-sha256", "d" * 64,
                        "--module-sha256", "e" * 64, "--output", str(tmp_path / "release.json")])
    assert code == 2
    assert "release_context" in capsys.readouterr().err


def test_cli_writes_the_manifest_and_prints_its_digest(tmp_path, capsys):
    path = tmp_path / "outputs.json"
    path.write_text(json.dumps(outputs()))
    target = tmp_path / "release.json"
    assert MODULE.main(["--outputs", str(path), "--source-revision", SOURCE, "--infra-sha256", "d" * 64,
                        "--module-sha256", "e" * 64, "--output", str(target)]) == 0
    manifest = json.loads(target.read_text())
    assert capsys.readouterr().out.strip() == manifest["manifest_sha256"]


def test_user_data_crew_bootstrap_context_pins_the_bundle_in_the_manifest():
    bundle_sha = "c" * 64
    uri = f"s3://adp-terraform-state-000000000000/dev-box/image-inputs/{bundle_sha}/crew.tar.gz"
    manifest = MODULE.build_manifest(
        outputs(crew_profile_revision="crew-r1", crew_bootstrap="user-data", crew_bundle_s3_uri=uri,
                crew_bundle_sha256=bundle_sha, crew_source_revision="f" * 40),
        source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64,
    )
    assert manifest["crew_bootstrap"] == "user-data" and manifest["crew_bundle_sha256"] == bundle_sha
    assert manifest["crew_bundle_s3_uri"] == uri and manifest["crew_source_revision"] == "f" * 40
    assert manifest["source_revision"] == SOURCE, "the release source (base AMI) and the bundle source are pinned separately"


def test_image_crew_bootstrap_context_leaves_the_manifest_unchanged():
    plain = MODULE.build_manifest(outputs(), source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)
    with_mode = MODULE.build_manifest(
        outputs(crew_bootstrap="image", crew_bundle_s3_uri="", crew_bundle_sha256="", crew_source_revision=""),
        source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64,
    )
    assert plain == with_mode and "crew_bootstrap" not in plain


def test_user_data_context_without_its_pins_is_refused():
    with pytest.raises(ValueError, match="Crew bundle digest"):
        MODULE.build_manifest(outputs(crew_profile_revision="crew-r1", crew_bootstrap="user-data"),
                              source_revision=SOURCE, infra_sha256="d" * 64, module_sha256="e" * 64)


def test_launch_plan_from_the_foundation_outputs_enters_the_manifest():
    plain = MODULE.build_manifest(outputs(), source_revision=SOURCE, infra_sha256="1" * 64, module_sha256="2" * 64)
    assert not {"fallback_sizes", "instance_hour_rates_usd", "private_subnets"} & set(plain)
    planned = MODULE.build_manifest(outputs(
        allowed_sizes=["m6a.xlarge", "m6i.xlarge"], instance_size="m6a.xlarge",
        fallback_sizes=["m6a.xlarge", "m6i.xlarge"],
        instance_hour_rates_usd={"m6a.xlarge": "0.1728", "m6i.xlarge": "0.192"},
        private_subnets=[{"subnet_id": "subnet-0123456789abcdef0", "availability_zone": "us-east-1a"},
                         {"subnet_id": "subnet-0fedcba9876543210", "availability_zone": "us-east-1b"}],
    ), source_revision=SOURCE, infra_sha256="1" * 64, module_sha256="2" * 64)
    assert planned["fallback_sizes"] == ["m6a.xlarge", "m6i.xlarge"]
    assert planned["instance_hour_rates_usd"] == {"m6a.xlarge": "0.1728", "m6i.xlarge": "0.192"}
    assert [item["availability_zone"] for item in planned["private_subnets"]] == ["us-east-1a", "us-east-1b"]


@pytest.mark.parametrize("model_id, valid", [
    ("x", True), ("global.anthropic.example-model:1", True),
    ("a" * 256, True), ("a" * 257, False),
    ("", False), ("bad/model", False), ("bad model", False),
    ("model\n", False),
])
def test_model_id_validation_is_portable_and_bounded(model_id, valid):
    script = (SCRIPTS / "deploy-dev-box.sh").read_text()
    patterns = re.findall(r'\[\[ "\$CREW_MODEL_ID" =~ (\S+) \]\]', script)
    assert len(patterns) == 2  # Flag and persisted SSM model pin.
    for pattern in patterns:
        result = subprocess.run(
            ["bash", "-c", '[[ "$1" =~ $2 ]]', "validate-model", model_id, pattern],
            capture_output=True, text=True,
        )
        assert result.returncode == (0 if valid else 1), result.stderr


STAGE_RUNTIME_SHIM = r'''#!/usr/bin/env python3
import json, os, sys
from pathlib import Path
import yaml
args = sys.argv[1:]
state_path = Path(os.environ['STAGE_STATE'])
state = json.loads(state_path.read_text())
if Path(sys.argv[0]).name == 'aws':
    assert args[:2] == ['ssm', 'get-parameter'], args
    print(state['parameters'][args[args.index('--name') + 1].rsplit('/', 1)[1]])
elif args[:2] == ['get', 'configmap']:
    if '-o' in args:
        print(json.dumps({'data': state['config']}))
elif args[:3] == ['get', 'deploy', 'bedrockgateway']:
    print('111122223333.dkr.ecr.us-east-1.amazonaws.com/gateway@sha256:' + 'b' * 64)
elif args[:2] == ['get', 'namespace']:
    pass
elif args[:2] == ['patch', 'configmap']:
    state['config'].update(json.loads(args[args.index('--patch') + 1])['data'])
    state_path.write_text(json.dumps(state))
elif args[:2] == ['create', 'configmap']:
    print(json.dumps({'apiVersion': 'v1', 'kind': 'ConfigMap'}))
elif args[0] == 'apply':
    for document in yaml.safe_load_all(sys.stdin):
        if document['kind'] == 'Deployment':
            Path(os.environ['STAGE_DEPLOYMENT']).write_text(json.dumps(document))
elif args[:2] == ['rollout', 'restart']:
    assert args[2] == 'deploy/bedrockgateway', args
elif args[:2] == ['rollout', 'status']:
    pass
else:
    raise AssertionError('unexpected operation: ' + str(args))
'''


@pytest.mark.parametrize('limit,new_value', [
    ('live-boxes', '100'), ('running-boxes', '2'), ('storage-gb', '600'),
    ('running-hours', '20'), ('budget-usd', '50'),
])
@pytest.mark.parametrize('config_already_updated', [False, True])
def test_capacity_only_update_rolls_controller_with_unchanged_release(tmp_path, limit, new_value, config_already_updated):
    """Execute actual Step 5 and compare pod templates, including a retry after the CM update.

    Kubernetes loads envFrom only when a pod starts. A changed policy output does not change
    the release manifest, so it must independently change the applied controller pod template.
    """
    state = {
        'parameters': {
            'deployment-id': 'example-deployment', 'max-deployment-live-boxes': '1',
            'max-deployment-running-boxes': '1', 'max-deployment-storage-gb': '150',
            'max-deployment-running-hours': '3', 'max-deployment-budget-usd': '10',
            'ssh-grant-role-arn': 'arn:aws:iam::111122223333:role/ssh-grant', 'crew-bootstrap': 'image',
        },
        'config': {'UNRELATED_SETTING': 'retained'},
    }
    state_path = tmp_path / 'state.json'
    deployment_path = tmp_path / 'deployment.json'
    outputs_path = tmp_path / 'outputs.json'
    binaries = tmp_path / 'bin'
    binaries.mkdir()
    for command in ('aws', 'kubectl'):
        executable = binaries / command
        executable.write_text(STAGE_RUNTIME_SHIM)
        executable.chmod(0o755)
    script = (SCRIPTS / 'deploy-dev-box.sh').read_text()
    block = script.split('step "[5/7] Gateway configuration and controller"', 1)[1]
    block = block.split('step "[6/7] Seed admission policy and template through the gateway"', 1)[0]
    prologue = 'set -euo pipefail\nok() { :; }; warn() { :; }; fail() { echo "$1" >&2; exit 1; }; inputs_missing() { fail "$1"; }\n'
    env = {
        **os.environ, 'PATH': f'{binaries}:{os.environ["PATH"]}',
        'STAGE_STATE': str(state_path), 'STAGE_DEPLOYMENT': str(deployment_path),
        'ENVIRONMENT': 'dev', 'AWS_REGION': 'us-east-1', 'GATEWAY_NAMESPACE': 'adp-gateway',
        'MODULE_ROOT': str(SCRIPTS.parent), 'OUTPUTS_JSON': str(outputs_path),
        'MANIFEST_JSON': str(tmp_path / 'release.json'), 'SOURCE_SHA': SOURCE,
        'DEPLOYMENT_ID': 'example-deployment', 'CONTROLLER_NAMESPACE': 'adp-gateway',
        'CONTROLLER_SA': 'dev-box-controller', 'SKIP_CONTROLLER': 'false',
    }

    def run_stage():
        state_path.write_text(json.dumps(state))
        values = outputs()
        # These are separate outputs in the real foundation, not part of release_context.
        values['policy_spec'] = {'value': {
            'max_live_boxes': int(state['parameters']['max-deployment-live-boxes']),
            'max_running_boxes': int(state['parameters']['max-deployment-running-boxes']),
            'max_storage_gb': int(state['parameters']['max-deployment-storage-gb']),
            'max_running_hours': int(state['parameters']['max-deployment-running-hours']),
            'budget_usd': state['parameters']['max-deployment-budget-usd'],
        }}
        values['controller_runtime_role_arn'] = {'value': values['release_context']['value']['controller_principal_arn']}
        outputs_path.write_text(json.dumps(values))
        manifest = MODULE.build_manifest(values, source_revision=SOURCE, infra_sha256='d' * 64, module_sha256='e' * 64)
        Path(env['MANIFEST_JSON']).write_text(json.dumps(manifest))
        result = subprocess.run(['bash', '-c', prologue + block],
                                env={**env, 'RELEASE_SHA': manifest['manifest_sha256']}, capture_output=True, text=True)
        assert result.returncode == 0, result.stderr + result.stdout
        state.update(json.loads(state_path.read_text()))
        assert state['config']['UNRELATED_SETTING'] == 'retained'
        return manifest, json.loads(deployment_path.read_text())['spec']['template']

    original_manifest, original_template = run_stage()
    state['parameters']['max-deployment-' + limit] = new_value
    if config_already_updated:
        # A prior attempt may have patched the ConfigMap before controller apply failed.
        state['config']['BG_DEV_BOX_MAX_DEPLOYMENT_' + limit.upper().replace('-', '_')] = new_value
    updated_manifest, updated_template = run_stage()
    assert original_manifest == updated_manifest
    assert updated_template != original_template, 'capacity changed, but existing controller pods keep their old envFrom values'
    repeated_manifest, repeated_template = run_stage()
    assert (repeated_manifest, repeated_template) == (updated_manifest, updated_template), 'unchanged capacity must not force another rollout'
