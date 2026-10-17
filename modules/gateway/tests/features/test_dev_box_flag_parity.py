"""Dev Box gateway configuration flows from the module's Terraform through both renderers (#7998).

The Dev Box module is optional: its SSM parameters (/adp/<env>/dev-box/*) exist only
where modules/user-services/dev-box/scripts/deploy-dev-box.sh ran. Both renderers
must read the same parameters into the same ConfigMap keys, apply the same
fail-closed defaults when they are absent ("" deployment id => admission disabled,
"0" bounds => capacity refused), and never carry a committed literal.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
WORKFLOW = REPO_ROOT / ".github/workflows/gateway-deploy.yml"
DEPLOY_ALL = REPO_ROOT / "platform/scripts/deploy-all.sh"
CONFIGMAP = REPO_ROOT / "modules/gateway/k8s/configmap.yaml"
INFRA = REPO_ROOT / "modules/user-services/dev-box/infra/self_managed.tf"
STAGE = REPO_ROOT / "modules/user-services/dev-box/scripts/deploy-dev-box.sh"
ROUTES = REPO_ROOT / "modules/gateway/src/cloud_desktop/routes.py"
CAPACITY = REPO_ROOT / "modules/gateway/src/cloud_desktop/capacity.py"

# ConfigMap key -> (SSM parameter under /adp/<env>/dev-box, renderer default)
DEV_BOX_VALUES = {
    "BG_DEV_BOX_DEPLOYMENT_ID": ("deployment-id", ""),
    "BG_DEV_BOX_MAX_DEPLOYMENT_LIVE_BOXES": ("max-deployment-live-boxes", "0"),
    "BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_BOXES": ("max-deployment-running-boxes", "0"),
    "BG_DEV_BOX_MAX_DEPLOYMENT_STORAGE_GB": ("max-deployment-storage-gb", "0"),
    "BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_HOURS": ("max-deployment-running-hours", "0"),
    "BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD": ("max-deployment-budget-usd", "0"),
}


@pytest.mark.parametrize("key", sorted(DEV_BOX_VALUES))
def test_configmap_carries_a_placeholder_for_each_dev_box_key(key):
    assert f'{key}: "__{key}__"' in CONFIGMAP.read_text()


def test_no_dev_box_literal_remains_in_the_configmap():
    active = [line.strip() for line in CONFIGMAP.read_text().splitlines() if line.strip().startswith("BG_DEV_BOX_")]
    assert len(active) == len(DEV_BOX_VALUES), active
    for line in active:
        key, _, value = line.partition(":")
        assert value.strip() == f'"__{key}__"', line


@pytest.mark.parametrize("renderer", [WORKFLOW, DEPLOY_ALL], ids=["gateway-deploy.yml", "deploy-all.sh"])
@pytest.mark.parametrize("key", sorted(DEV_BOX_VALUES))
def test_both_renderers_read_the_same_parameter_with_the_fail_closed_default(renderer, key):
    parameter, default = DEV_BOX_VALUES[key]
    source = renderer.read_text()
    getter = "get_ssm" if renderer is WORKFLOW else "_get_ssm"
    assert f'{key}=$({getter} "/adp/${{ENVIRONMENT}}/dev-box/{parameter}" "{default}")' in source, f"{renderer.name} must read {parameter}"
    assert f"s|__{key}__|${{{key}}}|g" in source, f"{renderer.name} must render __{key}__"


@pytest.mark.parametrize("renderer", [WORKFLOW, DEPLOY_ALL], ids=["gateway-deploy.yml", "deploy-all.sh"])
def test_both_renderers_validate_identically_and_treat_absence_as_disabled(renderer):
    source = renderer.read_text()
    assert '[ "$BG_DEV_BOX_DEPLOYMENT_ID" != "None" ] && [ "$BG_DEV_BOX_DEPLOYMENT_ID" != " " ] || BG_DEV_BOX_DEPLOYMENT_ID=""' in source
    for key in (
        "BG_DEV_BOX_MAX_DEPLOYMENT_LIVE_BOXES",
        "BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_BOXES",
        "BG_DEV_BOX_MAX_DEPLOYMENT_STORAGE_GB",
        "BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_HOURS",
    ):
        assert f'[[ "${key}" =~ ^[0-9]+$ ]] || {key}="0"' in source, key
    assert '[[ "$BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD" =~ ^[0-9]+(\\.[0-9]{1,6})?$ ]] || BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD="0"' in source


@pytest.mark.parametrize("key", sorted(DEV_BOX_VALUES))
def test_the_module_terraform_declares_each_parameter(key):
    parameter = DEV_BOX_VALUES[key][0]
    infra = INFRA.read_text()
    assert f'"{parameter}"' in infra, f"self_managed.tf must publish {parameter}"
    assert 'name  = "${local.ssm_prefix}/${each.key}"' in infra and 'ssm_prefix                   = "/adp/${var.environment}/dev-box"' in infra


def test_the_stage_patches_the_live_configmap_with_the_same_keys():
    stage = STAGE.read_text()
    for key, (parameter, default) in DEV_BOX_VALUES.items():
        assert f'"{key}": ("{parameter}", "{default}")' in stage, key
    assert "kubectl patch configmap bedrockgateway-config" in stage
    assert "kubectl rollout restart deploy/bedrockgateway" in stage


def test_gateway_fails_closed_without_the_module():
    """Routes deny admission with an empty deployment id; capacity refuses "0" bounds."""
    routes = ROUTES.read_text()
    assert 'value = os.getenv("BG_DEV_BOX_DEPLOYMENT_ID", "")' in routes
    assert 'raise HTTPException(403, "Dev Box admission is disabled")' in routes
    capacity = CAPACITY.read_text()
    assert "if not value.isdecimal() or int(value) <= 0:" in capacity
    assert 'raise HTTPException(403, "Dev Box deployment capacity is not configured")' in capacity
