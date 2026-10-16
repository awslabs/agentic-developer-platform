"""Chief-of-Staff surfaces are configured per environment, in code, in every renderer (#7197).

FEATURE_CHAT_ENABLED was a committed literal and the assistant/Crew flags were unset,
so the delivered chat, assistant and Crew surfaces could not be enabled on dev
without editing the manifest, and a new environment would miss them entirely. The
flags now flow: gateway infra Terraform (SSM parameter, value from tfvars) ->
gateway-deploy.yml / deploy-all.sh (read + render) -> deployment.yaml placeholder.
"""

from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parents[4]
DEPLOYMENT = REPO_ROOT / "modules/gateway/k8s/deployment.yaml"
WORKFLOW = REPO_ROOT / ".github/workflows/gateway-deploy.yml"
DEPLOY_ALL = REPO_ROOT / "platform/scripts/deploy-all.sh"
INFRA = REPO_ROOT / "modules/gateway/infra/chief-of-staff-flags.tf"
DEV_TFVARS = REPO_ROOT / "environments/dev/modules/gateway.tfvars"

FLAGS = {
    "FEATURE_CHAT_ENABLED": "feature-chat",
    "FEATURE_ASSISTANT_UI_ENABLED": "feature-assistant-ui",
    "FEATURE_CREW_DASHBOARD": "feature-crew-dashboard",
    "CREW_PROXY_ENABLED": "crew-proxy-enabled",
    "CREW_DASHBOARD_ORIGIN": "crew-dashboard-origin",
}


@pytest.mark.parametrize("env_var", sorted(FLAGS))
def test_manifest_uses_a_rendered_value_not_a_cross_environment_literal(env_var):
    active = [line.strip() for line in DEPLOYMENT.read_text().splitlines() if line.strip().startswith(("- name:", "value:"))]
    index = active.index(f"- name: {env_var}")
    assert active[index + 1] == f'value: "__{env_var}__"'


@pytest.mark.parametrize("renderer", [WORKFLOW, DEPLOY_ALL], ids=["gateway-deploy.yml", "deploy-all.sh"])
@pytest.mark.parametrize("env_var", sorted(FLAGS))
def test_both_renderers_read_the_same_parameter_and_render_it(renderer, env_var):
    source = renderer.read_text()
    assert f'"/adp/${{ENVIRONMENT}}/gateway/{FLAGS[env_var]}"' in source, f"{renderer.name} must read {FLAGS[env_var]}"
    assert f"s|__{env_var}__|${{{env_var}}}|g" in source, f"{renderer.name} must render __{env_var}__"


@pytest.mark.parametrize(
    "parameter", ["feature-chat", "feature-assistant-ui", "feature-crew-dashboard", "crew-proxy-enabled", "chat-authority-worker-images"]
)
def test_gateway_infra_declares_the_parameter(parameter):
    """A new environment gets the parameter from Terraform, not from an operator's shell."""
    assert f'"/adp/${{var.environment}}/gateway/{parameter}"' in INFRA.read_text()


def test_dev_turns_chat_and_assistant_on_in_tfvars_not_by_hand():
    source = DEV_TFVARS.read_text()
    assert "feature_chat_enabled         = true" in source
    assert "feature_assistant_ui_enabled = true" in source
    assert "chat_authority_worker_images = [" in source


def test_model_root_bindings_are_declared_and_dev_binds_the_ingest_producer():
    """Model policy refuses every producer until a binding names it (#7899 cutover finding)."""
    infra = INFRA.read_text()
    assert 'resource "aws_ssm_parameter" "model_root_bindings"' in infra
    assert 'name = "/adp/${var.environment}/gateway/model-root-bindings"' in infra
    tfvars = DEV_TFVARS.read_text()
    assert "model_root_bindings = [{" in tfvars
    assert 'producer_role        = "arn:aws:iam::879318057152:role/adp-dev-agent-gateway-ingest"' in tfvars
    assert 'chat_supervisor_role = "arn:aws:iam::879318057152:role/adp-dev-chat-supervisor-role"' in tfvars
    assert '"intent-refinement"' in tfvars
    for renderer in (WORKFLOW, DEPLOY_ALL):
        assert 'get_authority_ssm "/adp/${ENVIRONMENT}/gateway/model-root-bindings"' in renderer.read_text()
    assert '"aws_ssm_parameter.model_root_bindings=/adp/${ENVIRONMENT}/gateway/model-root-bindings"' in DEPLOY_ALL.read_text()


def test_authority_table_falls_back_to_its_deterministic_name_in_both_renderers():
    """A renderer that cannot decrypt the SecureString must not blank AGENT_AUTHORITY_TABLE."""
    for renderer in (WORKFLOW, DEPLOY_ALL):
        assert (
            'get_authority_ssm "/adp/${ENVIRONMENT}/webhook-ingress/agent-authority-table" "adp-${ENVIRONMENT}-agent-authority"'
        ) in renderer.read_text()


def test_chat_data_switch_is_declared_rendered_and_published_by_delegated_mode():
    """The chat data plane answers 503 chat_data_disabled unless ADP_CHAT_DATA_ENABLED is true (dev finding 2026-10-16)."""
    assert 'resource "aws_ssm_parameter" "chat_data_enabled"' in INFRA.read_text()
    assert 'ADP_CHAT_DATA_ENABLED: "__ADP_CHAT_DATA_ENABLED__"' in (REPO_ROOT / "modules/gateway/k8s/configmap.yaml").read_text()
    for renderer in (WORKFLOW, DEPLOY_ALL):
        text = renderer.read_text()
        assert '/adp/${ENVIRONMENT}/gateway/chat-data-enabled" "false"' in text
        assert "s|__ADP_CHAT_DATA_ENABLED__|${ADP_CHAT_DATA_ENABLED}|g" in text
    deploy_all = DEPLOY_ALL.read_text()
    assert '"/adp/${ENVIRONMENT}/gateway/chat-data-enabled=true"' in deploy_all
    assert '"ADP_CHAT_DATA_ENABLED": "true"' in deploy_all
