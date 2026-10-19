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
def test_product_flags_are_fail_closed_and_rendered(renderer, name, parameter):
    source = renderer.read_text()
    getter = "get_ssm" if renderer == WORKFLOW else "_get_ssm"
    assert f'{name}=$({getter} "/adp/${{ENVIRONMENT}}/gateway/{parameter}" "false")' in source
    assert f'[[ "${name}" == "true" ]] || {name}="false"' in source
    assert f"s|__{name}__|${{{name}}}|g" in source
    assert f'value: "__{name}__"' in MANIFEST.read_text()
