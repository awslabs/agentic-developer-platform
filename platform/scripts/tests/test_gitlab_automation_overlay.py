"""Canonical plans carry selected automation after retained empty inputs."""
import json
import os
from pathlib import Path
import subprocess

import pytest


ROOT = Path(__file__).resolve().parents[3]


@pytest.mark.parametrize("module", ["gateway-final", "webhook-ingress"])
def test_selected_automation_follows_retained_settings_in_real_plan_arguments(tmp_path, module):
    context = "gateway" if module == "gateway-final" else module
    retained, worker, automation = (tmp_path / name for name in ("retained", "worker", "automation"))
    for path in (retained, worker, automation):
        path.mkdir()
    (retained / "integration-before.json").write_text(json.dumps({"account": "123456789012"}))
    (retained / f"{context}.tfvars.json").write_text('{"gitlab_automation_table":""}')
    (worker / f"worker-installation-{context}.tfvars.json").write_text('{}')
    (automation / f"{context}.tfvars.json").write_text('{"gitlab_automation_table":"owned-registry"}')
    script = '''set -euo pipefail
fail() { echo "$*" >&2; exit 1; }
ok() { :; }
terraform() {
  [ "$1" = plan ] || return 99
  printf '%s\\n' "$@" > "$ARGUMENTS"
}
source "$HELPER"
terraform_update_apply "$MODULE" base.tfvars -var-file=operator.tfvars -var explicit=value
'''
    arguments = tmp_path / "arguments"
    env = dict(os.environ, UPGRADE_RUN_DIR=str(retained), ADP_WORKER_INSTALLATION_DIR=str(worker),
               ADP_GITLAB_AUTOMATION_DIR=str(automation), ACCOUNT_ID="123456789012", MODULE=module,
               HELPER=str(ROOT / "platform/scripts/terraform-update.sh"), ARGUMENTS=str(arguments))
    subprocess.run(["bash", "-c", script], env=env, check=True, capture_output=True, text=True)
    actual = arguments.read_text().splitlines()
    selected = [f"-var-file={path}" for path in (
        "base.tfvars", "operator.tfvars", retained / f"{context}.tfvars.json",
        worker / f"worker-installation-{context}.tfvars.json", automation / f"{context}.tfvars.json")]
    positions = [actual.index(value) for value in selected]
    assert positions == sorted(positions)
    assert actual.index("explicit=value") > positions[-1]
