"""The self-managed deploy path declares and applies what the GitHub workflows apply.

Each check pins a fact the operator asked for: a fresh or updated environment must be
reproducible from deploy-all.sh alone, with no GitHub protected environment involved
(#3408). The checks are static so they run without AWS or a cluster.
"""
from pathlib import Path
import re
import unittest

ROOT = Path(__file__).resolve().parents[3]
DEPLOY_ALL = (ROOT / "platform/scripts/deploy-all.sh").read_text()
WORKFLOW = (ROOT / ".github/workflows/gateway-deploy.yml").read_text()


class SelfManagedParityTests(unittest.TestCase):
    def test_configmap_chat_and_tools_keys_are_rendered_from_the_same_parameters(self):
        for key, parameter in (
            ("ADP_CHAT_INPUT_QUEUE_URL", "/adp/${ENVIRONMENT}/agent-gateway/chat-input-queue-url"),
            ("ADP_CHAT_RESPONSE_QUEUE_URL", "/adp/${ENVIRONMENT}/agent-gateway/response-queue-url"),
            ("BG_INTAKE_SESSIONS_TABLE", "/adp/${ENVIRONMENT}/agent-gateway/sessions-table"),
            ("BG_INTAKE_CONTEXT_TABLE", "/adp/${ENVIRONMENT}/agent-gateway/context-table"),
            ("BG_INTAKE_INGEST_FUNCTION", "/adp/${ENVIRONMENT}/agent-gateway/ingest-function"),
            ("ADP_TOOLS_GATEWAY_ROLE_ARN", "/adp/${ENVIRONMENT}/tools/target-role-arn"),
            ("ADP_TOOLS_FACADE_ROLE_ARN", "/adp/${ENVIRONMENT}/tools/caller-role-arn"),
            ("ADP_TOOLS_ASSERTION_KEY_ARN", "/adp/${ENVIRONMENT}/tools/assertion-signing-key-arn"),
            ("ADP_CHAT_SANDBOX_CA_CONFIGMAP", "/adp/${ENVIRONMENT}/gateway/chat-sandbox-ca-configmap"),
        ):
            with self.subTest(key=key):
                self.assertIn(f'{key}=$(_get_ssm "{parameter}"', DEPLOY_ALL)
                self.assertIn(f'{key}=$(get_ssm "{parameter}"', WORKFLOW)
                self.assertIn(f's|__{key}__|${{{key}}}|g', DEPLOY_ALL)
                self.assertIn(f's|__{key}__|${{{key}}}|g', WORKFLOW)

    def test_sandbox_data_url_is_derived_identically_from_the_ca_configmap_name(self):
        # Empty CA name -> empty URL; otherwise the fixed in-cluster listener (#7899).
        derivation = (
            'ADP_CHAT_DATA_URL=""\n',
            '[ -z "$ADP_CHAT_SANDBOX_CA_CONFIGMAP" ] || ADP_CHAT_DATA_URL="https://chat-sandbox-gateway.adp-gateway.svc:8443"',
            '[ "$ADP_CHAT_SANDBOX_CA_CONFIGMAP" != "None" ] || ADP_CHAT_SANDBOX_CA_CONFIGMAP=""',
            's|__ADP_CHAT_DATA_URL__|${ADP_CHAT_DATA_URL}|g',
        )
        for renderer in (DEPLOY_ALL, WORKFLOW):
            for line in derivation:
                self.assertIn(line, renderer)
        configmap = (ROOT / "modules/gateway/k8s/configmap.yaml").read_text()
        self.assertIn('ADP_CHAT_DATA_URL: "__ADP_CHAT_DATA_URL__"', configmap)
        self.assertIn('ADP_CHAT_SANDBOX_CA_CONFIGMAP: "__ADP_CHAT_SANDBOX_CA_CONFIGMAP__"', configmap)

    def test_chat_workload_identities_are_rendered_from_the_same_parameters(self):
        for key, parameter in (
            ("ADP_CHAT_WORKER_IMAGE_DIGESTS", "/adp/${ENVIRONMENT}/gateway/chat-authority-worker-images"),
            ("ADP_CHAT_SANDBOX_IMAGE_DIGESTS", "/adp/${ENVIRONMENT}/gateway/chat-sandbox-image-digests"),
            ("ADP_CHAT_CREW_IMAGE_DIGESTS", "/adp/${ENVIRONMENT}/gateway/chat-crew-image-digests"),
        ):
            with self.subTest(key=key):
                for renderer in (DEPLOY_ALL, WORKFLOW):
                    self.assertIn(f'{key}_RAW=$(get_authority_ssm "{parameter}" "")', renderer)
                    self.assertIn(f's|__{key}__|${{{key}_SED}}|g', renderer)
        for renderer in (DEPLOY_ALL, WORKFLOW):
            self.assertIn('s|__ADP_CHAT_WORKER_SERVICE_ACCOUNT__|${ADP_CHAT_WORKER_SERVICE_ACCOUNT}|g', renderer)

    def test_delegated_chat_stage_is_part_of_the_self_managed_path(self):
        self.assertIn('--chat) CHAT_MODE=', DEPLOY_ALL)
        self.assertIn('--chat-exception) CHAT_EXCEPTION=', DEPLOY_ALL)
        for script in ("apply-chat-tls.sh", "deploy-chat-scaledjob.sh"):
            self.assertIn(script, DEPLOY_ALL)
        tls = DEPLOY_ALL.index('bash "$SCRIPT_DIR/apply-chat-tls.sh"')
        scaledjob = DEPLOY_ALL.index('ADP_CHAT_CREW_CONTROLS_ONLY=false \\\n      bash "$ROOT_DIR/modules/agent-factory/agent/k8s/deploy-chat-scaledjob.sh"')
        drain = DEPLOY_ALL.index('python3 "$SCRIPT_DIR/upgrade-chat.py" drain')
        self.assertLess(tls, scaledjob)
        self.assertLess(scaledjob, drain)
        launcher = (ROOT / "deploy.sh").read_text()
        self.assertIn("--chat|--chat-exception)", launcher)

    def test_schema_migration_runs_before_the_deployment_is_applied(self):
        helper = DEPLOY_ALL.index("migrate_gateway_before_rollout() {")
        self.assertIn("migrate-before-rollout.py", DEPLOY_ALL[helper:helper + 400])
        call = DEPLOY_ALL.index('migrate_gateway_before_rollout "$RENDERED_DEPLOYMENT" "$GATEWAY_IMAGE"')
        apply = DEPLOY_ALL.index('kubectl apply -f "$RENDERED_DEPLOYMENT" -n adp-gateway')
        self.assertLess(call, apply)

    def test_runtime_verifier_access_entry_lives_in_the_platform_stack(self):
        platform = (ROOT / "platform/infra/runtime-verifier-access.tf").read_text()
        self.assertIn('resource "aws_eks_access_entry" "runtime_verifier"', platform)
        self.assertIn('kubernetes_groups = ["adp:runtime-verifier-${var.environment}"]', platform)
        self.assertIn("cluster_name      = module.eks.cluster_name", platform)
        self.assertFalse((ROOT / "platform/automation-infra/runtime-verifier-access.tf").exists(),
                         "the access entry must not be declared in two stacks")
        for tf in (ROOT / "platform/automation-infra").glob("*.tf"):
            self.assertNotIn('"aws_eks_access_entry" "runtime_verifier"', tf.read_text(), tf.name)

    def test_hand_applied_dev_objects_are_adopted_before_each_apply(self):
        self.assertIn("tf_adopt_existing() {", DEPLOY_ALL)
        for address, import_id in (
            ("aws_ssm_parameter.feature_chat", "/adp/${ENVIRONMENT}/gateway/feature-chat"),
            ("aws_ssm_parameter.chat_authority_worker_images", "/adp/${ENVIRONMENT}/gateway/chat-authority-worker-images"),
        ):
            self.assertIn(f'"{address}={import_id}"', DEPLOY_ALL)
        self.assertIn('tf_adopt_existing "kubernetes_${kind}.runtime_verifier" "adp-gateway/adp-runtime-verifier"', DEPLOY_ALL)
        webhook = (ROOT / "modules/agent-factory/webhook-ingress/scripts/deploy-webhook-ingress.sh").read_text()
        self.assertIn("adopt_door_identity_rbac() {", webhook)
        self.assertLess(webhook.index("    adopt_door_identity_rbac\n"), webhook.index("terraform_update_apply webhook-ingress"))

    def test_agent_context_manifests_receive_the_environment(self):
        call = DEPLOY_ALL.index('cd "$ROOT_DIR/modules/agent-context"\n  export ENVIRONMENT\n')
        self.assertLess(call, DEPLOY_ALL.index("bash deploy.sh --skip-terraform"))
        deploy_sh = (ROOT / "modules/agent-context/deploy.sh").read_text()
        self.assertRegex(deploy_sh, r'ENVIRONMENT="\$\{ENVIRONMENT:-dev\}"')

    def test_docs_name_the_self_managed_owner_for_each_operator_item(self):
        doc = (ROOT / "docs/adp-platform-deployment/deployment-reference.md").read_text()
        section = doc[doc.index("## Operator-set configuration"):doc.index("## When it breaks")]
        self.assertNotIn("platform/automation-infra/runtime-verifier-access.tf", section)
        self.assertIn("platform/infra/runtime-verifier-access.tf", section)
        self.assertIn("deploy-chat-scaledjob.sh", section)
        self.assertNotIn("Not yet in deploy-all.sh", section)
        self.assertIn("--chat delegated", section)
        self.assertIn("apply-chat-tls.sh", section)
        self.assertIn("/adp/<env>/gateway/chat-sandbox-ca-configmap", section)
        self.assertIn("adp/<env>/chat-sandbox-gateway/issuer", section)
        self.assertNotIn("| `adp-deploy-<env>` | `ADP_DEPLOY_ROLE_ARN`", section)


if __name__ == "__main__":
    unittest.main()
