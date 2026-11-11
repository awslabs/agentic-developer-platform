"""Fresh/update launchers execute the same separately checkpointed operator setup."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess

import pytest

ROOT = Path(__file__).resolve().parents[4]


@pytest.mark.parametrize(
    "update,selected,expected",
    [
        (False, True, "apply"),
        (True, True, "apply"),
        (True, False, None),
    ],
)
def test_actual_source_phase_uses_target_and_does_not_depend_on_update_mode(
    tmp_path, update, selected, expected
):
    text = (ROOT / "platform/scripts/deploy-all.sh").read_text()
    phase = text.split("if deploy_phase_begin l5-sources; then\n", 1)[1].split(
        "if deploy_phase_begin frontend; then", 1
    )[0]
    script = (
        """set -euo pipefail
step() { :; }
fail() { echo "$*" >&2; exit 1; }
deploy_phase_complete() { echo COMPLETE; }
python3() { printf 'ARG:%s\\n' "$@"; }
if true; then
"""
        + phase
    )
    config = tmp_path / "private-manifest.json"
    config.write_text("{}")
    environment = {
        **os.environ,
        "ROOT_DIR": str(ROOT),
        "UPDATE_MODE": str(update).lower(),
        "CI_MODE": "false",
        "ACCOUNT_ID": "000000000000",
        "ENVIRONMENT": "dev",
        "DEPLOY_CHECKPOINT_FILE": str(tmp_path / "checkpoint.json"),
        "ADP_L5_SOURCE_SETUP_CONFIG": str(config) if selected else "",
    }
    result = subprocess.run(
        ["bash", "-c", script], env=environment, text=True, capture_output=True
    )
    assert result.returncode == 0, result.stderr
    assert result.stdout.count("COMPLETE") == 1
    if selected:
        arguments = result.stdout.splitlines()
        assert "ARG:" + expected in arguments
        assert "ARG:--platform-account" in arguments and "ARG:000000000000" in arguments
        assert "ARG:" + str(tmp_path / "checkpoint.l5-sources") in arguments
    else:
        assert "ARG:" not in result.stdout


@pytest.mark.parametrize(
    "selected,plan_fails", [(True, False), (True, True), (False, False)]
)
def test_full_ci_launcher_plans_selection_before_exit_without_apply_or_checkpoints(
    tmp_path, selected, plan_fails
):
    scripts = tmp_path / "platform/scripts"
    scripts.mkdir(parents=True)
    for name in (
        "deploy-all.sh",
        "deploy-prerequisites.sh",
        "gateway-rollout.sh",
        "load-deploy-config.sh",
        "terraform-update.sh",
        "upgrade-scope.sh",
        "gateway-alb-vars.sh",
    ):
        shutil.copy(ROOT / "platform/scripts" / name, scripts / name)
    launcher = scripts / "deploy-all.sh"
    # Isolate the launcher's legacy CI scratch file while preserving its entire
    # control flow, especially the early CI exit before deployment checkpoints.
    launcher.write_text(
        launcher.read_text().replace(
            "/tmp/ci-check-state.json", str(tmp_path / "ci-state.json")
        )
    )
    (scripts / "preflight-check.sh").write_text("exit 0\n")
    installer = tmp_path / "modules/L5-services/scripts/setup-product-sources.py"
    installer.parent.mkdir(parents=True)
    installer.write_text("""import json, os, sys
from pathlib import Path
with Path(os.environ['SOURCE_CALLS']).open('a') as target:
    target.write(json.dumps(sys.argv[1:]) + '\\n')
if sys.argv[1] == 'apply':
    raise SystemExit('CI must not apply sources')
if sys.argv[1] == 'plan' and os.environ['PLAN_FAILS'] == 'true':
    raise SystemExit('selected plan failed')
""")
    binaries = tmp_path / "bin"
    binaries.mkdir()
    commands = {
        "aws": """#!/usr/bin/env python3
import json, sys
from pathlib import Path
args = sys.argv[1:]
if args[:2] == ['sts', 'get-caller-identity']:
    print('000000000000')
elif args[:2] == ['s3', 'cp'] and args[2].startswith('s3://'):
    Path(args[3]).write_text(json.dumps({'outputs': {'existing': {'value': 'ready'}}}))
elif args[:2] == ['eks', 'describe-cluster']:
    print('ACTIVE')
else:
    raise SystemExit('Unexpected AWS operation: ' + str(args))
""",
        "git": """#!/bin/bash
if [[ "$*" == *rev-parse* ]]; then
  echo aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
elif [[ "$*" == 'remote get-url origin' ]]; then
  echo https://github.com/example/adp.git
else
  exit 1
fi
""",
    }
    for command in ("terraform", "kubectl", "curl"):
        commands[command] = (
            "#!/bin/bash\necho 'Unexpected deploy operation' >&2\nexit 90\n"
        )
    for command, content in commands.items():
        path = binaries / command
        path.write_text(content)
        path.chmod(0o755)
    config = tmp_path / "private source.json"
    config.write_text("{}")
    calls = tmp_path / "source-calls.jsonl"
    environment = {
        "PATH": str(binaries) + os.pathsep + os.defpath,
        "TMPDIR": str(tmp_path),
        "ADP_ACCOUNT_ID": "000000000000",
        "ADP_REGION": "us-east-1",
        "ADP_ENVIRONMENT": "dev",
        "ADP_GITHUB_ORG": "example",
        "TF_VAR_eks_public_access_cidrs": '["127.0.0.1/32"]',
        "SOURCE_CALLS": str(calls),
        "PLAN_FAILS": str(plan_fails).lower(),
    }
    arguments = ["bash", str(launcher), "--ci", "--dev-box", "off"]
    if selected:
        arguments += ["--l5-source-config", str(config)]
    result = subprocess.run(arguments, env=environment, text=True, capture_output=True)
    assert (result.returncode != 0) == plan_fails, result.stdout + result.stderr
    assert not (tmp_path / ".adp-deploy-checkpoints").exists()
    if not selected:
        assert not calls.exists()
        return
    observed = [json.loads(line) for line in calls.read_text().splitlines()]
    assert [call[0] for call in observed] == ["validate", "plan"]
    planned = observed[1]
    for flag, value in (
        ("--config", str(config)),
        ("--platform-account", "000000000000"),
        ("--environment", "dev"),
    ):
        assert planned[planned.index(flag) + 1] == value
    receipts = Path(planned[planned.index("--receipt-dir") + 1])
    assert receipts.parent == tmp_path and receipts.is_dir()
    assert receipts.stat().st_mode & 0o777 == 0o700
    assert str(receipts) in result.stdout
    if plan_fails:
        assert "Product source planning failed" in result.stdout + result.stderr
        assert "All modules have outputs" not in result.stdout


def test_public_update_launcher_preserves_private_manifest(tmp_path):
    shutil.copy(ROOT / "deploy.sh", tmp_path / "deploy.sh")
    scripts = tmp_path / "platform/scripts"
    scripts.mkdir(parents=True)
    for name in ("deploy-prerequisites.sh", "release-resume-context.py"):
        shutil.copy(ROOT / "platform/scripts" / name, scripts / name)
    (scripts / "deploy-all.sh").write_text(
        'printf "SOURCE:%s\\n" "$ADP_L5_SOURCE_SETUP_CONFIG"\n'
    )
    config = tmp_path / "private source.json"
    config.write_text("{}")
    result = subprocess.run(
        [
            "bash",
            str(tmp_path / "deploy.sh"),
            "--update",
            "--l5-source-config",
            str(config),
        ],
        text=True,
        capture_output=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SOURCE:" + str(config.resolve()) in result.stdout


def test_source_manifest_contents_participate_in_checkpoint_binding(
    tmp_path, monkeypatch
):
    spec = importlib.util.spec_from_file_location(
        "source_checkpoints", ROOT / "platform/scripts/deploy-checkpoints.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    assert (
        module.PHASES.index("finalize")
        < module.PHASES.index("l5-sources")
        < module.PHASES.index("frontend")
    )
    monkeypatch.setattr(module.subprocess, "check_output", lambda *args: b"")
    config = tmp_path / "private.json"
    config.write_text('{"private": "original-selection"}')
    monkeypatch.setenv("ADP_L5_SOURCE_SETUP_CONFIG", str(config))
    first = module.fingerprint(tmp_path, "dev")
    config.write_text('{"private": "changed-selection"}')
    assert module.fingerprint(tmp_path, "dev") != first
