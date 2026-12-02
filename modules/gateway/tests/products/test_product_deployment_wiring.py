import shlex
import subprocess
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = ROOT / ".github/workflows/gateway-deploy.yml"
DEPLOY_ALL = ROOT / "platform/scripts/deploy-all.sh"
MANIFEST = ROOT / "modules/gateway/k8s/deployment.yaml"


@pytest.mark.parametrize("renderer", [WORKFLOW, DEPLOY_ALL])
@pytest.mark.parametrize(
    "name,parameter",
    [
        ("BG_PRODUCT_PROFILE_ENABLED", "product-profile-enabled"),
        ("BG_PRODUCT_ONBOARDING_ENABLED", "product-onboarding-enabled"),
    ],
)
@pytest.mark.parametrize(
    "setting,expected",
    [
        (None, "false"),
        ("", "false"),
        ("false", "false"),
        ("true", "true"),
        ("TRUE", "false"),
        ("1", "false"),
        ("None", "false"),
        ("yes", "false"),
        (" true ", "false"),
    ],
)
def test_product_flags_are_fail_closed_and_rendered(renderer, name, parameter, setting, expected):
    source = renderer.read_text()
    getter = "get_ssm" if renderer == WORKFLOW else "_get_ssm"
    helper_source = (
        "source platform/scripts/load-profile-connector-settings.sh"
        if renderer == WORKFLOW
        else 'source "$ROOT_DIR/platform/scripts/load-profile-connector-settings.sh"'
    )
    start = source.rindex(helper_source)
    reader_argument = f'"{getter}"' if renderer == WORKFLOW else getter
    end = source.index("\n", source.index(f'load_profile_connector_settings {reader_argument} "$ENVIRONMENT"', start))
    assert end < source.index(f"s|__{name}__|${{{name}}}|g")
    assert f'value: "__{name}__"' in MANIFEST.read_text()
    value = '"$2"' if setting is None else shlex.quote(setting)
    script = f"""set -euo pipefail
ROOT_DIR={shlex.quote(str(ROOT))}
ENVIRONMENT=test
{name}=true
{getter}() {{
  printf '%s|%s\\n' "$1" "$2" >&2
  if [[ "$1" == "/adp/test/gateway/{parameter}" ]]; then
    printf '%s' {value}
  else
    printf '%s' "$2"
  fi
}}
fail() {{ echo "$*" >&2; exit 1; }}
{source[start:end]}
printf '%s' "${{{name}}}"
"""
    result = subprocess.run(["bash", "-c", script], cwd=ROOT, text=True, capture_output=True, timeout=10)
    assert result.returncode == 0, result.stderr
    assert f"/adp/test/gateway/{parameter}|false" in result.stderr.splitlines()
    assert result.stdout == expected


def test_product_preflight_preserves_required_live_acceptance_and_legacy_smoke():
    import yaml

    deploy = yaml.safe_load(WORKFLOW.read_text())["jobs"]
    selected = "${{ inputs.product_cases != '' && inputs.product_cases != 'none' }}"
    assert deploy["smoke-test"]["with"]["product_profile"] == selected
    assert deploy["smoke-test"]["with"]["require_token"] == selected
    assert "smoke-test" in deploy["product-acceptance-guard"]["needs"]
    assert deploy["product-cli-evidence"]["needs"] == "product-acceptance-guard"
    assert deploy["product-acceptance"]["needs"] == ["product-acceptance-guard", "product-cli-evidence"]
    smoke = yaml.safe_load((ROOT / ".github/workflows/gateway-smoke.yml").read_text())
    events = smoke.get("on", smoke.get(True))
    assert events["workflow_call"]["inputs"]["product_profile"]["default"] is False
    steps = {step["name"]: step for step in smoke["jobs"]["smoke"]["steps"] if "name" in step}
    assert steps["Authenticated Product preflight"]["if"] == "inputs.product_profile"
    assert not steps["Authenticated Product preflight"].get("continue-on-error", False)
    assert steps["Read refresh token from Secrets Manager"]["if"] == "${{ !inputs.product_profile }}"
    assert "assert_connections_multi_tenant(connections_body, status_code_conns)" in steps["Assert smoke results"]["run"]
