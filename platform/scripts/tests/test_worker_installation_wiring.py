"""Exercise the real installer shell boundaries without cloud commands."""

import importlib.util
import json
from pathlib import Path
import subprocess

import pytest

SCRIPTS = Path(__file__).resolve().parents[1]
ACCOUNT = "123456789012"
SOURCE = "a" * 40


def shell(script, tmp_path, **values):
    # No inherited deployment/profile variables or user shell configuration.
    env = {"PATH": "/usr/bin:/bin", "HOME": str(tmp_path), **values}
    return subprocess.run(
        ["/bin/bash", "-euo", "pipefail", "-c", script],
        env=env,
        cwd=tmp_path,
        capture_output=True,
        text=True,
        timeout=10,
    )


@pytest.mark.parametrize(
    "changes,selected,fresh",
    [
        ({}, True, True),
        ({"UPDATE_MODE": "true"}, True, False),
        ({"LOCAL_MODE": "true"}, True, True),
        ({"DEPLOY_WEBHOOK": "false"}, False, False),
        ({"DEPLOY_GATEWAY": "false"}, False, False),
        ({"CI_MODE": "true"}, False, False),
        ({"DESTROY": "true"}, False, False),
        ({"WORKER_MIGRATION": "true"}, False, False),
    ],
)
def test_actual_launcher_selects_complete_startup_for_full_installs(
    tmp_path, changes, selected, fresh
):
    source = (SCRIPTS / "deploy-all.sh").read_text()
    start = source.index("# Agent selection includes its complete startup.")
    end = source.index('\nGATEWAY_IMAGE=', start)
    block = source[start:end]
    checkpoint = tmp_path / ".adp-deploy-checkpoints"
    checkpoint.mkdir()
    values = dict(
        WORKER_MIGRATION="false", DEPLOY_GATEWAY="true", DEPLOY_WEBHOOK="true",
        CI_MODE="false", DESTROY="false", LOCAL_MODE="false", UPDATE_MODE="false",
        RESUME="false", ACCOUNT_ID=ACCOUNT, AWS_REGION="us-east-1", ENVIRONMENT="dev",
        ROOT_DIR=str(tmp_path), DEPLOY_CHECKPOINT_FILE=str(checkpoint / "target.json"),
        UPGRADE_RUN_DIR=str(tmp_path / "original-upgrade"),
    )
    values.update(changes)
    result = shell('worker_installation() { printf "%s\\n" "$*"; }\n' + block,
                   tmp_path, **values)
    assert result.returncode == 0, result.stderr
    assert bool(result.stdout.strip()) is selected
    if selected:
        assert result.stdout.startswith(f"prepare --account {ACCOUNT} --region us-east-1 --environment dev")
        assert ("--fresh" in result.stdout) is fresh
        if fresh:
            retained = Path((checkpoint / "target.json.worker-path").read_text().strip())
            assert retained.is_dir() and retained.parent == checkpoint


def test_fresh_resume_uses_original_worker_journal(tmp_path):
    source = (SCRIPTS / "deploy-all.sh").read_text()
    start = source.index("# Agent selection includes its complete startup.")
    block = source[start:source.index('\nGATEWAY_IMAGE=', start)]
    checkpoint = tmp_path / "checkpoint.json"
    retained = tmp_path / "retained-installation"
    retained.mkdir()
    Path(str(checkpoint) + ".worker-path").write_text(str(retained) + "\n")
    result = shell(
        'worker_installation() { printf "%s\\n" "$ADP_WORKER_INSTALLATION_DIR"; }\n' + block,
        tmp_path, WORKER_MIGRATION="false", DEPLOY_GATEWAY="true", DEPLOY_WEBHOOK="true",
        CI_MODE="false", DESTROY="false", LOCAL_MODE="false", UPDATE_MODE="false",
        RESUME="true", ACCOUNT_ID=ACCOUNT, AWS_REGION="us-east-1", ENVIRONMENT="dev",
        ROOT_DIR=str(tmp_path), DEPLOY_CHECKPOINT_FILE=str(checkpoint),
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == str(retained)


@pytest.mark.parametrize("selected", [True, False])
@pytest.mark.parametrize("recovery", [True, False])
def test_actual_fresh_gateway_and_alb_passes_hold_engine_until_worker_checks(tmp_path, selected, recovery):
    source = (SCRIPTS / "deploy-all.sh").read_text()
    start = source.index("GATEWAY_WORKER_HOLD_ARGS=()")
    hold_setup = source[start:source.index("\nGATEWAY_IMAGE=", start)]
    commands = []
    lines = iter(source.splitlines())
    for line in lines:
        if not line.lstrip().startswith("terraform apply "):
            continue
        statement = [line]
        while statement[-1].rstrip().endswith("\\"):
            statement.append(next(lines))
        command = "\n".join(statement)
        if "GATEWAY_WORKER_HOLD_ARGS" in command:
            commands.append(command)
    assert len(commands) == 2, "Both fresh gateway and ALB Terraform passes must retain the worker hold"
    retained = tmp_path / "retained installation"
    retained.mkdir()
    overlay = retained / "worker-installation-gateway.tfvars.json"
    if recovery:
        overlay.write_text(json.dumps({"orchestration_agent_authority_enabled": True,
                                       "orchestration_tick_upgrade_hold": False}))
    calls = tmp_path / "calls"
    result = shell(
        '''terraform() { printf '%s\\0' __CALL__ "$@" >> "$CALLS"; }
GATEWAY_PRODUCT_ARGS=()
GATEWAY_ALB_ARGS=()
INTERNAL_PLANE_ARGS=()
''' + hold_setup + "\n" + "\n".join(commands),
        tmp_path, CALLS=str(calls), ADP_WORKER_INSTALLATION_DIR=str(retained) if selected else "",
        ENVIRONMENT="dev", IMAGE_TAG=SOURCE, GATEWAY_INITIAL_ENGINE_DIGEST="sha256:" + "b" * 64,
        GATEWAY_IMAGE="registry/gateway@sha256:" + "b" * 64,
        ALB_ARN="arn:example:alb", ALB_DNS="example.invalid", ALB_SG_IDS='["sg-example"]',
    )
    assert result.returncode == 0, result.stderr
    arguments = calls.read_bytes().decode().split("\0")
    assert arguments.count("__CALL__") == 2
    assert arguments.count("orchestration_tick_upgrade_hold=true") == (2 if selected else 0)
    assert arguments.count(f"-var-file={overlay}") == (2 if selected and recovery else 0)
    if selected and recovery:
        for call in calls.read_bytes().decode().split("__CALL__\0")[1:]:
            args = call.split("\0")
            assert args.index(f"-var-file={overlay}") < args.index("orchestration_tick_upgrade_hold=true")


@pytest.mark.parametrize(
    "module,installation,migration,hold",
    [
        ("gateway", True, False, True),
        ("gateway-worker-authority", True, False, True),
        ("gateway-final", True, False, True),
        ("gateway-final", False, True, True),
        ("gateway-final", False, False, False),
    ],
)
def test_real_saved_plan_wrapper_orders_overlays_and_releases_only_final_hold(
    tmp_path, module, installation, migration, hold
):
    upgrade = tmp_path / "original upgrade"
    upgrade.mkdir()
    (upgrade / "integration-before.json").write_text(json.dumps({"account": ACCOUNT}))
    (upgrade / "gateway.tfvars.json").write_text("{}")
    internal = tmp_path / "internal installation"
    internal.mkdir()
    (internal / "worker-installation-gateway.tfvars.json").write_text("{}")
    control = tmp_path / "retained-control.tfvars.json"
    control.write_text(json.dumps({"feature_agent_control_enabled": False}))
    args_path = tmp_path / "terraform.args"
    result = shell(
        '''source "$SCRIPTS/terraform-update.sh"
ok() { :; }
fail() { echo "$*" >&2; exit 99; }
terraform() {
  [ "$1" = plan ] || return 98
  printf '%s\\0' "$@" > "$ARGS_PATH"
  return 0
}
terraform_update_apply "$MODULE" 'base.tfvars' -var-file 'operator.tfvars.json' -var 'explicit=value'
''',
        tmp_path, SCRIPTS=str(SCRIPTS), ACCOUNT_ID=ACCOUNT, UPGRADE_RUN_DIR=str(upgrade),
        ADP_WORKER_INSTALLATION_DIR=str(internal) if installation else "",
        ADP_WORKER_MIGRATION_EVIDENCE="reviewed.json" if migration else "",
        ADP_GATEWAY_CONTROL_INPUTS=str(control),
        ARGS_PATH=str(args_path), MODULE=module,
    )
    assert result.returncode == 0, result.stderr
    args = args_path.read_bytes().decode().split("\0")[:-1]
    assert args[:5] == ["plan", "-var-file=base.tfvars", "-var-file", "operator.tfvars.json",
                       f"-var-file={upgrade}/gateway.tfvars.json"]
    expected_internal = f"-var-file={internal}/worker-installation-gateway.tfvars.json"
    assert (expected_internal in args) is installation
    if installation:
        assert args.index(expected_internal) > args.index(f"-var-file={upgrade}/gateway.tfvars.json")
        assert args.index(expected_internal) < args.index("explicit=value")
    assert args.index(f"-var-file={control}") > args.index(f"-var-file={upgrade}/gateway.tfvars.json")
    assert args.index(f"-var-file={control}") < args.index("explicit=value")
    assert f"orchestration_tick_upgrade_hold={str(hold).lower()}" in args
    assert not any(arg.startswith(("-backend", "-state", "-target")) for arg in args)


def test_fresh_resume_retains_false_for_canonical_parameter_import(tmp_path):
    source = (SCRIPTS / "deploy-all.sh").read_text()
    setup_start = source.index('ADP_GATEWAY_CONTROL_INPUTS="$DEPLOY_CHECKPOINT_FILE.agent-control.tfvars.json"')
    setup = source[setup_start:source.index('if deploy_phase_begin gateway-infra;', setup_start)]
    function_start = source.index('tf_adopt_existing() {')
    function = source[function_start:source.index('\n}\n', function_start) + 3]
    imports_start = source.index('  GATEWAY_ADOPT_VAR_FILE=')
    imports = source[imports_start:source.index('  # Issue #3789:', imports_start)]
    checkpoint = tmp_path / "selected deployment.json"
    control = Path(str(checkpoint) + ".agent-control.tfvars.json")
    control.write_text(json.dumps({"feature_agent_control_enabled": False}))
    calls = tmp_path / "import.args"
    result = shell('''GATEWAY_PRODUCT_ARGS=()
warn() { echo "$*" >&2; exit 99; }
aws() { return 0; }
terraform() {
  if [ "$1 $2" = 'state show' ]; then
    [ "$3" != aws_ssm_parameter.feature_agent_control ]; return
  fi
  [ "$1" = import ] || return 98
  printf '%s\\0' "$@" > "$CALLS"
}
''' + setup + function + imports, tmp_path, DEPLOY_CHECKPOINT_FILE=str(checkpoint),
        UPDATE_MODE="false", ENVIRONMENT="dev", AWS_REGION="us-east-1", CALLS=str(calls),
        GATEWAY_INITIAL_ENGINE_DIGEST="sha256:" + "b" * 64)
    assert result.returncode == 0, result.stderr
    args = calls.read_bytes().decode().split("\0")[:-1]
    assert args[-2:] == ["aws_ssm_parameter.feature_agent_control", "/adp/dev/gateway/feature-agent-control"]
    assert f"-var-file={control}" in args
    assert json.loads(control.read_text()) == {"feature_agent_control_enabled": False}


@pytest.mark.parametrize("result_code,recovery_code", [(0, 0), (17, 0), (17, 19)])
def test_real_exit_trap_keeps_failure_status_and_attempts_fail_closed(
    tmp_path, result_code, recovery_code
):
    calls = tmp_path / "calls"
    result = shell(
        '''source "$SCRIPTS/deploy-checkpoints.sh"
python3() { printf '%s\\n' "$*" >> "$CALLS"; return "$RECOVERY_CODE"; }
trap 'deploy_checkpoint_exit $?' EXIT
exit "$RESULT_CODE"
''',
        tmp_path, SCRIPTS=str(SCRIPTS), SCRIPT_DIR=str(SCRIPTS), CALLS=str(calls),
        ADP_WORKER_INSTALLATION_DIR=str(tmp_path / "retained"),
        RECOVERY_CODE=str(recovery_code), RESULT_CODE=str(result_code),
    )
    assert result.returncode == result_code
    if result_code:
        assert "worker_installation.py fail_closed --directory " in calls.read_text()
        assert ("could not verify its pause" in result.stderr) is bool(recovery_code)
    else:
        assert not calls.exists()


@pytest.fixture
def acceptance(monkeypatch):
    monkeypatch.syspath_prepend(str(SCRIPTS / "release"))
    spec = importlib.util.spec_from_file_location("worker_acceptance_wiring", SCRIPTS / "release/acceptance.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.mark.parametrize("change", [None, "maintenance", "configured", "source", "image", "lineage", "paused", "readiness"])
def test_release_acceptance_requires_completed_startup_with_exact_bindings(tmp_path, acceptance, change):
    manifest = {"source_sha": SOURCE, "images": {
        "agent-runtime": {"repository": "adp-agent-runtime", "digest": "sha256:" + "b" * 64},
        "gateway": {"repository": "adp-gateway", "digest": "sha256:" + "c" * 64},
    }}
    receipt = dict(schema=1, mode="automatic-installation", phase="ready", account=ACCOUNT,
                   region="us-east-1", environment="dev", source_sha=SOURCE, state_lineage="original",
                   worker_image=acceptance.image_uri(manifest, "agent-runtime", ACCOUNT),
                   gateway_image=acceptance.image_uri(manifest, "gateway", ACCOUNT))
    state = {"lineage": "original", "outputs": {
        "worker_security_rollout": {"value": {"active": True, "admission_paused": False, "legacy_admin_retired": True}},
        "release_configuration": {"value": {"agent_authority_runtime_ready": True}},
    }}
    if change in ("maintenance", "configured"):
        receipt["phase"] = change
    elif change == "source":
        receipt["source_sha"] = "d" * 40
    elif change == "image":
        receipt["worker_image"] = receipt["worker_image"].replace("b" * 64, "d" * 64)
    elif change == "lineage":
        state["lineage"] = "replacement"
    elif change == "paused":
        state["outputs"]["worker_security_rollout"]["value"]["admission_paused"] = True
    elif change == "readiness":
        state["outputs"]["release_configuration"]["value"]["agent_authority_runtime_ready"] = False
    (tmp_path / "worker-installation.json").write_text(json.dumps(receipt))
    assert acceptance.installed_workers_ready(tmp_path, state, manifest, ACCOUNT) is (change is None)
