"""deploy-all.sh chat rollout mode selection and refusal (#7899, SCN-01).

The option parser and the chat-mode gate are extracted from deploy-all.sh and
executed with shell doubles, so a refusal is proven to happen before preflight,
any build or any apply, and the default stays today's `retire` behaviour.
"""

import json
import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SOURCE = (ROOT / "platform/scripts/deploy-all.sh").read_text()


def gate_block():
    # From the option defaults through the option parser, the output helpers and
    # the chat gate itself, up to the first unrelated check. The real `ok`/`warn`/
    # `fail` helpers run (they print to stdout with colour), so assertions read
    # the combined, colour-stripped output.
    start = SOURCE.index("CHAT_MODE=\"${ADP_CHAT_MODE:-retire}\"")
    start = SOURCE.rindex("\n", 0, start) + 1
    end = SOURCE.index('if [ "${ADP_ENABLED_DOMAIN_APPS+x}" = x ]; then')
    block = SOURCE[start:end]
    return (
        "set -euo pipefail\n"
        "AWS_REGION=us-east-1; ENVIRONMENT=dev\n"
        + block
        + '\nprintf "mode=%s exception=%s policy=%s\\n" "$CHAT_MODE" "$CHAT_EXCEPTION" "$CHAT_MODEL_POLICY_ENABLED"\n'
    )


def plain(result):
    return re.sub(r"\x1b\[[0-9;]*m", "", result.stdout + result.stderr)


class ChatModeGateTests(unittest.TestCase):
    def run_gate(self, *args, env=None):
        child = {k: v for k, v in os.environ.items() if not k.startswith("ADP_CHAT_")}
        child.update(env or {})
        return subprocess.run(["bash", "-c", gate_block() + "\n", "deploy-all.sh", *args],
                              capture_output=True, text=True, env=child)

    def test_default_mode_is_retire_and_announces_the_retirement(self):
        result = self.run_gate()
        self.assertEqual(result.returncode, 0, plain(result))
        self.assertIn("mode=retire exception= policy=false", result.stdout)
        self.assertIn("✓ Chat mode: retire", plain(result))
        self.assertIn("will be retired; chat becomes unavailable", plain(result))

    def test_keep_legacy_warns_that_the_credentialed_worker_remains(self):
        result = self.run_gate("--chat", "keep-legacy")
        self.assertEqual(result.returncode, 0, plain(result))
        self.assertIn("mode=keep-legacy exception= policy=false", result.stdout)
        self.assertIn("⚠ Chat mode: keep-legacy", plain(result))
        self.assertIn("will remain running", plain(result))

    def test_delegated_without_a_record_is_refused(self):
        result = self.run_gate("--chat", "delegated")
        self.assertEqual(result.returncode, 1)
        self.assertIn("✗ --chat delegated requires --chat-exception", plain(result))
        self.assertIn("refusing before any build", plain(result))
        self.assertNotIn("mode=", result.stdout)

    def test_delegated_with_a_record_is_accepted_recorded_and_printed(self):
        for record in ("#6937:evidence/42", "#6937 evidence 42", "ADP-7899/exception-1"):
            with self.subTest(record=record):
                result = self.run_gate("--chat", "delegated", "--chat-exception", record)
                self.assertEqual(result.returncode, 0, plain(result))
                self.assertIn(f"mode=delegated exception={record} policy=true", result.stdout)
                self.assertIn(f"✓ Chat mode: delegated (qualification/exception record: {record})", plain(result))

    def test_environment_variables_select_the_same_values(self):
        result = self.run_gate(env={"ADP_CHAT_MODE": "delegated", "ADP_CHAT_EXCEPTION": "#6937-evidence"})
        self.assertEqual(result.returncode, 0, plain(result))
        self.assertIn("mode=delegated exception=#6937-evidence policy=true", result.stdout)
        refused = self.run_gate(env={"ADP_CHAT_MODE": "delegated"})
        self.assertEqual(refused.returncode, 1)
        # The flag wins over the environment.
        result = self.run_gate("--chat", "retire", env={"ADP_CHAT_MODE": "keep-legacy"})
        self.assertIn("mode=retire", result.stdout)

    def test_unknown_mode_and_stray_exception_are_refused(self):
        result = self.run_gate("--chat", "bogus")
        self.assertEqual(result.returncode, 1)
        self.assertIn("retire, delegated or keep-legacy", plain(result))
        result = self.run_gate("--chat-exception", "#6937")
        self.assertEqual(result.returncode, 1)
        self.assertIn("only meaningful with --chat delegated", plain(result))
        result = self.run_gate("--chat", "delegated", "--chat-exception", "bad value; rm -rf")
        self.assertEqual(result.returncode, 1)
        self.assertIn("short record reference", plain(result))
        result = self.run_gate("--chat")
        self.assertNotEqual(result.returncode, 0)

    def test_gate_runs_before_preflight_builds_and_applies(self):
        gate = SOURCE.index('*) fail "--chat must be retire, delegated or keep-legacy')
        for later in ('step "Preflight checks"', "run_codebuild()", 'bash "$SCRIPT_DIR/enable-bedrock-models.sh"',
                      "terraform init", "deploy_checkpoint_init"):
            self.assertLess(gate, SOURCE.index(later), later)

    def test_help_documents_the_chat_options(self):
        for text in ("--chat retire", "--chat keep-legacy", "--chat delegated", "--chat-exception REF"):
            self.assertIn(text, SOURCE)


class WorkloadIdentityPublicationTests(unittest.TestCase):
    """Delegated mode publishes the digests/service account the gateway verifies chat
    pods against (src/agentauth/workload.py) and renders them into the ConfigMap."""

    PARAMETERS = (
        ("chat-authority-worker-images", "$SUPERVISOR_DIGEST"),
        ("chat-sandbox-image-digests", "$SANDBOX_DIGEST"),
        ("chat-crew-image-digests", "$SANDBOX_DIGEST"),
        ("chat-worker-service-account", "adp-chat-supervisor"),
    )

    def test_step_10c_publishes_the_four_parameters_before_the_scaledjob_and_patches_the_gateway(self):
        stage = SOURCE[SOURCE.index('step "Step 10c/11: Delegated chat rollout'):SOURCE.index('ok "Delegated chat ScaledJob is Ready')]
        for name, value in self.PARAMETERS:
            self.assertIn(f'"/adp/${{ENVIRONMENT}}/gateway/{name}={value}"', stage)
        publish = stage.index("aws ssm put-parameter")
        patch = stage.index("kubectl patch configmap bedrockgateway-config")
        scaledjob = stage.index('bash "$ROOT_DIR/modules/agent-factory/agent/k8s/deploy-chat-scaledjob.sh"')
        self.assertLess(stage.index('bash "$SCRIPT_DIR/apply-chat-tls.sh"'), publish)
        self.assertLess(publish, patch)
        self.assertLess(patch, scaledjob)
        for key in ("ADP_CHAT_WORKER_IMAGE_DIGESTS", "ADP_CHAT_WORKER_SERVICE_ACCOUNT",
                    "ADP_CHAT_SANDBOX_IMAGE_DIGESTS", "ADP_CHAT_CREW_IMAGE_DIGESTS",
                    "ADP_CHAT_SANDBOX_CA_CONFIGMAP", "ADP_CHAT_DATA_URL"):
            self.assertIn(f'"{key}":', stage)
        self.assertIn("kubectl rollout restart deployment/bedrockgateway", stage)

    def test_both_renderers_read_the_parameters_into_the_configmap(self):
        workflow = (ROOT / ".github/workflows/gateway-deploy.yml").read_text()
        configmap = (ROOT / "modules/gateway/k8s/configmap.yaml").read_text()
        for key, parameter, helper in (
            ("ADP_CHAT_SANDBOX_IMAGE_DIGESTS", "chat-sandbox-image-digests", "get_authority_ssm"),
            ("ADP_CHAT_CREW_IMAGE_DIGESTS", "chat-crew-image-digests", "get_authority_ssm"),
        ):
            self.assertIn(f'{key}: "__{key}__"', configmap)
            for renderer in (SOURCE, workflow):
                self.assertIn(f'{key}_RAW=$({helper} "/adp/${{ENVIRONMENT}}/gateway/{parameter}" "")', renderer)
                self.assertIn(f"s|__{key}__|${{{key}_SED}}|g", renderer)
        self.assertIn('ADP_CHAT_WORKER_SERVICE_ACCOUNT: "__ADP_CHAT_WORKER_SERVICE_ACCOUNT__"', configmap)
        self.assertNotIn('ADP_CHAT_WORKER_SERVICE_ACCOUNT: "adp-agent"', configmap)
        self.assertIn('ADP_CHAT_WORKER_SERVICE_ACCOUNT=$(_get_ssm "/adp/${ENVIRONMENT}/gateway/chat-worker-service-account" "adp-agent")', SOURCE)
        self.assertIn('ADP_CHAT_WORKER_SERVICE_ACCOUNT=$(get_ssm "/adp/${ENVIRONMENT}/gateway/chat-worker-service-account" "adp-agent")', workflow)
        for renderer in (SOURCE, workflow):
            self.assertIn("s|__ADP_CHAT_WORKER_SERVICE_ACCOUNT__|${ADP_CHAT_WORKER_SERVICE_ACCOUNT}|g", renderer)
            self.assertIn('=~ ^(adp-agent|adp-chat-supervisor)$ ]] || ADP_CHAT_WORKER_SERVICE_ACCOUNT="adp-agent"', renderer)

    def test_terraform_seeds_the_parameters_and_never_reverts_published_values(self):
        tf = (ROOT / "modules/gateway/infra/chief-of-staff-flags.tf").read_text()
        for resource, name in (
            ("chat_authority_worker_images", "chat-authority-worker-images"),
            ("chat_sandbox_image_digests", "chat-sandbox-image-digests"),
            ("chat_crew_image_digests", "chat-crew-image-digests"),
            ("chat_worker_service_account", "chat-worker-service-account"),
        ):
            block = tf[tf.index(f'resource "aws_ssm_parameter" "{resource}"'):]
            block = block[:block.index("\n}\n") + 3]
            self.assertIn(f'name  = "/adp/${{var.environment}}/gateway/{name}"', block)
            self.assertIn("ignore_changes = [value]", block)
            self.assertIn(f'"aws_ssm_parameter.{resource}=/adp/${{ENVIRONMENT}}/gateway/{name}"', SOURCE)
        self.assertIn('value = "adp-agent"', tf)

    def test_blank_ssm_seed_renders_as_no_digests(self):
        renderer = ROOT / "platform/scripts/render-model-root-config.py"
        for raw in (" ", "", "\n"):
            result = subprocess.run(["python3", str(renderer), "images"], input=raw, capture_output=True, text=True)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(result.stdout.strip(), "")
        digests = f"sha256:{'a' * 64},sha256:{'b' * 64}"
        result = subprocess.run(["python3", str(renderer), "images"], input=digests, capture_output=True, text=True)
        self.assertEqual(result.stdout.strip(), digests)


class JournalTests(unittest.TestCase):
    def test_mode_and_record_are_written_to_the_checkpoint_journal(self):
        init = SOURCE.index("deploy_checkpoint_init\n")
        self.assertIn('deploy_checkpoint note chat-mode "$CHAT_MODE"', SOURCE[init:init + 400])
        self.assertIn('deploy_checkpoint note chat-exception "$CHAT_EXCEPTION"', SOURCE[init:init + 500])
        checkpoints = ROOT / "platform/scripts/deploy-checkpoints.py"
        with tempfile.TemporaryDirectory() as tmp:
            state = Path(tmp) / "state.json"
            state.write_text(json.dumps({"version": 1, "binding": {}, "phases": {}, "status": "running"}))
            for key, value in (("chat-mode", "delegated"), ("chat-exception", "#6937 evidence 1")):
                result = subprocess.run(["python3", str(checkpoints), str(state), "note", key, value],
                                        capture_output=True, text=True)
                self.assertEqual(result.returncode, 0, result.stderr)
            notes = json.loads(state.read_text())["notes"]
            self.assertEqual(notes, {"chat-mode": "delegated", "chat-exception": "#6937 evidence 1"})
            bad = subprocess.run(["python3", str(checkpoints), str(state), "note", "Bad Key", "x"],
                                 capture_output=True, text=True)
            self.assertEqual(bad.returncode, 2)
        # The mode is part of the resume binding so a resumed run cannot change it.
        helper = (ROOT / "platform/scripts/deploy-checkpoints.sh").read_text()
        self.assertIn("${CHAT_MODE:-retire}:${CHAT_EXCEPTION:-}", helper)


class ScaledJobGuardTests(unittest.TestCase):
    def test_environment_guard_accepts_any_environment_name_but_only_the_reviewed_namespace(self):
        script = ROOT / "modules/agent-factory/agent/k8s/deploy-chat-scaledjob.sh"
        source = script.read_text()
        self.assertNotIn('"$ENVIRONMENT" == dev', source)
        self.assertIn('[[ "$ENVIRONMENT" =~ ^[a-z][a-z0-9-]{1,20}$ && "$NAMESPACE" == adp-gateway-agents ]]', source)
        # Execute only the guard lines with the remaining checks still in place.
        start = source.index('NAMESPACE="${NAMESPACE:-adp-gateway-agents}"')
        end = source.index(': "${SUPERVISOR_IMAGE:?')
        guard = "set -euo pipefail\n" + source[start:end] + 'echo guard-passed\n'
        for environment, namespace, accepted in (
            ("dev", "adp-gateway-agents", True),
            ("staging", "adp-gateway-agents", True),
            ("customer-prod", "adp-gateway-agents", True),
            ("Dev", "adp-gateway-agents", False),
            ("dev", "other", False),
            ("d", "adp-gateway-agents", False),
        ):
            with self.subTest(environment=environment, namespace=namespace):
                result = subprocess.run(["bash", "-c", guard], capture_output=True, text=True, env={
                    **os.environ, "ENVIRONMENT": environment, "NAMESPACE": namespace,
                    "ADP_CHAT_EXISTING_NAMESPACE_ONLY": "true", "ADP_CHAT_MODEL_POLICY_ENABLED": "true",
                })
                self.assertEqual(result.returncode == 0, accepted, result.stderr)
        # Every other precondition still refuses.
        result = subprocess.run(["bash", "-c", guard], capture_output=True, text=True, env={
            **os.environ, "ENVIRONMENT": "staging", "ADP_CHAT_EXISTING_NAMESPACE_ONLY": "true",
            "ADP_CHAT_MODEL_POLICY_ENABLED": "false",
        })
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("model policy must be enabled", result.stderr)


if __name__ == "__main__":
    unittest.main()
