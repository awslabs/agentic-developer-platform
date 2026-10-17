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

import yaml

ROOT = Path(__file__).resolve().parents[3]
SOURCE = (ROOT / "platform/scripts/deploy-all.sh").read_text()
K8S = ROOT / "modules/agent-factory/agent/k8s"
SCALEDJOB_SCRIPT = (K8S / "deploy-chat-scaledjob.sh").read_text()
ACCOUNT = "123456789012"
SUPERVISOR = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-chat-agent@sha256:{'a' * 64}"
SANDBOX = f"{ACCOUNT}.dkr.ecr.us-east-1.amazonaws.com/adp-chat-agent@sha256:{'b' * 64}"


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



class ScaledJobSsmResolutionTests(unittest.TestCase):
    """deploy-chat-scaledjob.sh resolves the SSM-backed Crew values itself (#8058).

    The helper functions are extracted from the script and run with an `aws` shell double,
    so the contract — env wins when set, otherwise SSM; `None`/blank mean unset; invalid
    shapes fail with a named message; the source is logged — is proven without a cluster.
    """

    def helpers(self):
        start = SCALEDJOB_SCRIPT.index("_chat_normalise() {")
        end = SCALEDJOB_SCRIPT.index('if [[ "${ADP_CHAT_CREW_CONTROLS_ONLY:-false}" == true ]]; then')
        return SCALEDJOB_SCRIPT[start:end]

    def resolve(self, body, ssm=None, env=None):
        cases = "".join(f'    "{name}") printf "%s\\n" "{value}" ;;\n' for name, value in (ssm or {}).items())
        script = f"""set -euo pipefail
ENVIRONMENT=dev; AWS_REGION=us-east-1
aws() {{
  echo "aws $*" >> "$CALLS"
  [[ "$1 $2 $3" == "ssm get-parameter --name" ]] || {{ echo "unexpected aws $*" >&2; exit 9; }}
  case "$4" in
{cases}    *) echo "An error occurred (${{MOCK_SSM_ERROR:-ParameterNotFound}}) when calling the GetParameter operation: $4" >&2; return 254 ;;
  esac
}}
{self.helpers()}
{body}
"""
        child = {k: v for k, v in os.environ.items() if not k.startswith("ADP_CREW_")}
        child.update(env or {})
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            calls.touch()
            child["CALLS"] = str(calls)
            result = subprocess.run(["bash", "-c", script], capture_output=True, text=True, env=child)
            return result, calls.read_text()

    ORIGIN = "resolve_chat_value ADP_CREW_DASHBOARD_ORIGIN crew-dashboard-origin\nvalidate_crew_dashboard_origin\n" \
             'bash -c \'printf "child=%s\\n" "$ADP_CREW_DASHBOARD_ORIGIN"\'\n'
    S3_IP = "resolve_chat_value ADP_CREW_S3_INTERFACE_IP crew-s3-interface-ip\nvalidate_crew_s3_interface_ip\n" \
            'bash -c \'printf "child=%s\\n" "$ADP_CREW_S3_INTERFACE_IP"\'\n'

    def test_unset_variable_is_resolved_from_ssm_and_exported(self):
        result, calls = self.resolve(self.ORIGIN, ssm={"/adp/dev/gateway/crew-dashboard-origin": "https://d19slsojnl7bhj.cloudfront.net"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[deploy-chat] ADP_CREW_DASHBOARD_ORIGIN from ssm /adp/dev/gateway/crew-dashboard-origin: https://d19slsojnl7bhj.cloudfront.net",
                      result.stdout)
        self.assertIn("child=https://d19slsojnl7bhj.cloudfront.net", result.stdout)
        self.assertIn("aws ssm get-parameter --name /adp/dev/gateway/crew-dashboard-origin --query Parameter.Value --output text --region us-east-1", calls)

    def test_set_variable_wins_without_reading_ssm(self):
        result, calls = self.resolve(self.ORIGIN, ssm={"/adp/dev/gateway/crew-dashboard-origin": "https://other.example.test"},
                                     env={"ADP_CREW_DASHBOARD_ORIGIN": "https://crew.example.test"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[deploy-chat] ADP_CREW_DASHBOARD_ORIGIN from env: https://crew.example.test", result.stdout)
        self.assertIn("child=https://crew.example.test", result.stdout)
        self.assertEqual(calls, "")

    def test_none_blank_and_missing_values_resolve_to_empty(self):
        for label, ssm, env in (
            ("None", {"/adp/dev/gateway/crew-dashboard-origin": "None"}, {}),
            ("blank", {"/adp/dev/gateway/crew-dashboard-origin": " "}, {}),
            ("missing", {}, {}),
            ("env blank falls back to a missing parameter", {}, {"ADP_CREW_DASHBOARD_ORIGIN": " "}),
            ("env None falls back", {}, {"ADP_CREW_DASHBOARD_ORIGIN": "None"}),
        ):
            with self.subTest(label=label):
                result, calls = self.resolve(self.ORIGIN, ssm=ssm, env=env)
                self.assertEqual(result.returncode, 0, result.stderr)
                suffix = " (ParameterNotFound)" if not ssm else ""
                self.assertIn(f"[deploy-chat] ADP_CREW_DASHBOARD_ORIGIN from ssm /adp/dev/gateway/crew-dashboard-origin{suffix}: <empty>", result.stdout)
                self.assertIn("child=\n", result.stdout)
                self.assertIn("crew-dashboard-origin", calls)

    def test_a_failed_ssm_read_stops_the_rollout_instead_of_meaning_empty(self):
        """dev 2026-10-17: the ADP-managed identity lacked ssm:GetParameter, the read was treated
        as empty and the ScaledJob was applied with a blank Crew dashboard origin (#8058)."""
        for code in ("AccessDeniedException", "ThrottlingException", "UnrecognizedClientException"):
            for body in (self.ORIGIN, self.S3_IP):
                with self.subTest(code=code, body=body.split()[1]):
                    result, calls = self.resolve(body, env={"MOCK_SSM_ERROR": code})
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn(f"failed ({code}); refusing to treat the value as empty", result.stderr)
                    self.assertIn("An error occurred", result.stderr)
                    self.assertNotIn("[deploy-chat]", result.stdout)
                    self.assertNotIn("child=", result.stdout)
                    self.assertIn("crew-", calls)
        # A failure without an AWS error code (network, missing CLI) is reported too.
        script = "aws() { echo 'Could not connect to the endpoint URL' >&2; return 255; }\n" + self.ORIGIN
        result, _ = self.resolve(script)
        self.assertEqual(result.returncode, 1)
        self.assertIn("failed (no AWS error code); refusing to treat the value as empty: Could not connect", result.stderr)
        # The env value still wins without any read.
        result, calls = self.resolve(self.ORIGIN, env={"MOCK_SSM_ERROR": "AccessDeniedException", "ADP_CREW_DASHBOARD_ORIGIN": "https://crew.example.test"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls, "")

    def test_the_adp_managed_chat_deploy_identity_may_read_the_crew_parameters(self):
        policy = (ROOT / "platform/automation-infra/chat-deployment.tf").read_text()
        statement = policy[policy.index('Action = ["ssm:GetParameter"]'):]
        statement = statement[:statement.index("] },")]
        for parameter in ("apigw-invoke-url", "crew-dashboard-origin", "crew-s3-interface-ip"):
            self.assertIn(f'"{parameter}"', statement)
        self.assertIn("parameter/adp/${var.environment}/gateway/${parameter}", statement)

    def test_invalid_dashboard_origin_fails_with_a_named_message_from_either_source(self):
        for value in ("http://crew.example.test", "https://crew.example.test/", "https://crew.example.test:8443",
                      "https://crew.example.test/path", "123456789012", "https://Crew.example.test", "crew.example.test"):
            for source in ("ssm", "env"):
                with self.subTest(value=value, source=source):
                    ssm = {"/adp/dev/gateway/crew-dashboard-origin": value} if source == "ssm" else {}
                    env = {"ADP_CREW_DASHBOARD_ORIGIN": value} if source == "env" else {}
                    result, _ = self.resolve(self.ORIGIN, ssm=ssm, env=env)
                    self.assertEqual(result.returncode, 1, result.stdout)
                    self.assertIn("Crew dashboard origin must be an https origin", result.stderr)
                    self.assertNotIn("child=", result.stdout)

    def test_s3_interface_ip_is_resolved_and_must_be_private_ipv4(self):
        result, _ = self.resolve(self.S3_IP, ssm={"/adp/dev/gateway/crew-s3-interface-ip": "10.0.12.34"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[deploy-chat] ADP_CREW_S3_INTERFACE_IP from ssm /adp/dev/gateway/crew-s3-interface-ip: 10.0.12.34", result.stdout)
        self.assertIn("child=10.0.12.34", result.stdout)
        result, calls = self.resolve(self.S3_IP, env={"ADP_CREW_S3_INTERFACE_IP": "172.16.0.5"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("from env: 172.16.0.5", result.stdout)
        self.assertEqual(calls, "")
        result, _ = self.resolve(self.S3_IP, ssm={"/adp/dev/gateway/crew-s3-interface-ip": "None"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("child=\n", result.stdout)
        for value in ("8.8.8.8", "not-an-ip", "fd00::1", "169.254.169.254", "100.64.0.1"):
            with self.subTest(value=value):
                result, _ = self.resolve(self.S3_IP, ssm={"/adp/dev/gateway/crew-s3-interface-ip": value})
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("Crew S3 interface IP must be a private IPv4 address", result.stderr)

    def test_script_resolves_exactly_the_parameters_deploy_all_sources_for_it(self):
        """Parity (#7898, #8058): the SSM keys the script resolves are the ones deploy-all.sh
        --chat delegated reads and passes; the ADP-managed workflow passes none of them."""
        stage = SOURCE[SOURCE.index('step "Step 10c/11: Delegated chat rollout'):SOURCE.index('ok "Delegated chat ScaledJob is Ready')]
        passed = set(re.findall(r'(ADP_CREW_[A-Z0-9_]+)=\$\(_chat_ssm "/adp/\$\{ENVIRONMENT\}/gateway/([a-z0-9-]+)"\)', stage))
        resolved = set(re.findall(r"resolve_chat_value (ADP_CREW_[A-Z0-9_]+) ([a-z0-9-]+)", SCALEDJOB_SCRIPT))
        self.assertEqual(resolved, {("ADP_CREW_DASHBOARD_ORIGIN", "crew-dashboard-origin"), ("ADP_CREW_S3_INTERFACE_IP", "crew-s3-interface-ip")})
        self.assertEqual(passed, resolved)
        self.assertIn('parameter="/adp/${ENVIRONMENT}/gateway/$2"', SCALEDJOB_SCRIPT)
        for name, _ in resolved:
            self.assertIn(f'{name}="${name}"', stage, f"deploy-all.sh passes {name} to the script")
        workflow = yaml.safe_load((ROOT / ".github/workflows/chat-agent-deploy.yml").read_text())
        steps = {step.get("name"): step for step in workflow["jobs"]["build-and-deploy"]["steps"]}
        update = steps["Update chat ScaledJob manifest"]
        self.assertNotIn("ADP_CREW_", json.dumps(update.get("env", {})))
        self.assertIsNone(re.search(r"^\s*(export\s+)?ADP_CREW_", update["run"], re.M), "the workflow exports no Crew value")
        # Full mode resolves the dashboard origin only after the model verify, never before the image checks.
        full = SCALEDJOB_SCRIPT[SCALEDJOB_SCRIPT.index('NAMESPACE="${NAMESPACE:-adp-gateway-agents}"'):]
        self.assertLess(full.index("enable-bedrock-models.sh"), full.index("resolve_chat_value ADP_CREW_DASHBOARD_ORIGIN"))
        self.assertLess(full.index("resolve_chat_value ADP_CREW_DASHBOARD_ORIGIN"), full.index("render-chat-supervisor-job.mjs"))
        # The explicit sandbox start deadline is rendered with its default (#8059).
        self.assertIn('export ADP_CHAT_SANDBOX_START_DEADLINE_MS="${ADP_CHAT_SANDBOX_START_DEADLINE_MS:-120000}"', full)


class PrepullOwnershipTests(unittest.TestCase):
    """The pre-pull DaemonSet is rendered and waited for by deploy-chat-scaledjob.sh before the
    ScaledJob, on both deploy paths; deploy-all.sh applies it itself only outside delegated
    mode (#8059)."""

    def test_script_prepulls_both_digests_and_waits_before_the_scaledjob(self):
        full = SCALEDJOB_SCRIPT[SCALEDJOB_SCRIPT.index('NAMESPACE="${NAMESPACE:-adp-gateway-agents}"'):]
        role_check = full.index("Unexpected chat queue polling role")
        admission = full.index('kubectl apply -f "${SCRIPT_DIR}/chat-sandbox-admission.yaml"')
        prepull = full.index('kubectl apply -f "$WORK/prepull.json"')
        wait = full.index('kubectl rollout status daemonset/chat-agent-image-prepull -n "$NAMESPACE" --timeout="$PREPULL_TIMEOUT"')
        verify = full.index("Pre-pull DaemonSet does not carry the release digests")
        supervisor = full.index('kubectl apply -f "$WORK/supervisor.yaml"')
        objects = full.index('kubectl apply -f "$WORK/objects.json"')
        self.assertLess(role_check, admission)
        self.assertLess(admission, prepull)
        self.assertLess(prepull, wait)
        self.assertLess(wait, verify)
        self.assertLess(verify, supervisor)
        self.assertLess(supervisor, objects)
        self.assertIn('PREPULL_TIMEOUT="${ADP_CHAT_PREPULL_TIMEOUT:-600s}"', SCALEDJOB_SCRIPT)

    def render_prepull(self, supervisor, sandbox, manifest=None):
        start = SCALEDJOB_SCRIPT.index("<<'PYCODE'", SCALEDJOB_SCRIPT.index('python3 - "$WORK/prepull-base.json"')) + len("<<'PYCODE'\n")
        code = SCALEDJOB_SCRIPT[start:SCALEDJOB_SCRIPT.index("\nPYCODE\n", start)]
        manifest = manifest if manifest is not None else yaml.safe_load(
            (K8S / "image-prepull-daemonset.yaml").read_text().replace("REPLACE_WITH_AGENT_IMAGE", supervisor))
        with tempfile.TemporaryDirectory() as tmp:
            base = Path(tmp) / "prepull-base.json"
            base.write_text(json.dumps(manifest))
            return subprocess.run(["python3", "-", str(base), supervisor, sandbox], input=code, capture_output=True, text=True)

    def test_manifest_declares_one_container_and_the_script_adds_the_sandbox_digest(self):
        manifest = yaml.safe_load((K8S / "image-prepull-daemonset.yaml").read_text())
        containers = manifest["spec"]["template"]["spec"]["containers"]
        self.assertEqual([(c["name"], c["image"]) for c in containers], [("prepull", "REPLACE_WITH_AGENT_IMAGE")])
        result = self.render_prepull(SUPERVISOR, SANDBOX)
        self.assertEqual(result.returncode, 0, result.stderr)
        rendered = json.loads(result.stdout)["spec"]["template"]["spec"]["containers"]
        self.assertEqual([(c["name"], c["image"]) for c in rendered], [("prepull", SUPERVISOR), ("prepull-sandbox", SANDBOX)])
        self.assertEqual(rendered[0]["securityContext"], rendered[1]["securityContext"])
        self.assertEqual(rendered[0]["command"], rendered[1]["command"])
        self.assertEqual(rendered[0]["resources"], rendered[1]["resources"])
        # A manifest that drifted from the one-container contract is refused rather than guessed at.
        drifted = yaml.safe_load((K8S / "image-prepull-daemonset.yaml").read_text().replace("REPLACE_WITH_AGENT_IMAGE", SUPERVISOR))
        drifted["spec"]["template"]["spec"]["containers"].append({"name": "extra", "image": SANDBOX})
        self.assertNotEqual(self.render_prepull(SUPERVISOR, SANDBOX, drifted).returncode, 0)
        base = yaml.safe_load((K8S / "image-prepull-daemonset.yaml").read_text().replace("REPLACE_WITH_AGENT_IMAGE", SUPERVISOR))
        self.assertNotEqual(self.render_prepull(SANDBOX, SUPERVISOR, base).returncode, 0, "the base image must be the supervisor digest")

    def test_deploy_all_applies_the_daemonset_only_outside_delegated_mode(self):
        self.assertEqual(SOURCE.count("image-prepull-daemonset.yaml"), 1)
        stage = SOURCE[SOURCE.index('step "Step 10c/11: Delegated chat rollout'):SOURCE.index('ok "Delegated chat ScaledJob is Ready')]
        self.assertNotIn("image-prepull-daemonset.yaml", stage)
        self.assertNotIn("rollout status daemonset", stage)
        delegated = SOURCE.index('step "Step 10c/11: Delegated chat images cached by deploy-chat-scaledjob.sh"')
        legacy = SOURCE.index('step "Step 10c/11: Cache chat release image (delegated chat not selected)"')
        apply = SOURCE.index("image-prepull-daemonset.yaml")
        wait = SOURCE.index("kubectl rollout status daemonset/chat-agent-image-prepull -n adp-gateway-agents --timeout=600s")
        branch_end = SOURCE.index("\n  fi\n", legacy)
        self.assertLess(delegated, legacy)
        self.assertLess(legacy, apply)
        self.assertLess(apply, wait)
        self.assertLess(wait, branch_end, "the DaemonSet apply sits inside the non-delegated branch")
        self.assertLess(branch_end, SOURCE.index('case "$CHAT_MODE" in\n    delegated) ok "Delegated chat is live'))


class VerifyChatRolloutTests(unittest.TestCase):
    """verify-chat-rollout.sh judges the live ScaledJob and DaemonSet against SSM and the
    release independently of the deploy script (chat-agent-deploy.yml drift step)."""

    SCRIPT = K8S / "verify-chat-rollout.sh"

    def live(self, crew_origin="https://crew.example.test", sandbox_env=SANDBOX, prepull_sandbox=SANDBOX, prepull=SUPERVISOR,
             deadline="120000", ready="True", updated=3):
        scaledjob = {"kind": "ScaledJob", "spec": {"jobTargetRef": {"template": {"spec": {
            "serviceAccountName": "adp-chat-supervisor",
            "containers": [{"name": "supervisor", "image": SUPERVISOR, "env": [
                {"name": "ADP_CHAT_SANDBOX_IMAGE", "value": sandbox_env},
                {"name": "ADP_CREW_DASHBOARD_ORIGIN", "value": crew_origin},
                {"name": "ADP_CHAT_SANDBOX_START_DEADLINE_MS", "value": deadline},
            ]}]}}}}, "status": {"conditions": [{"type": "Ready", "status": ready}]}}
        daemonset = {"kind": "DaemonSet", "spec": {"template": {"spec": {"containers": [
            {"name": "prepull", "image": prepull}, {"name": "prepull-sandbox", "image": prepull_sandbox}]}}},
            "status": {"desiredNumberScheduled": 3, "updatedNumberScheduled": updated, "numberReady": updated}}
        return scaledjob, daemonset

    def run_verify(self, scaledjob, daemonset, ssm_origin="https://crew.example.test", env=None):
        with tempfile.TemporaryDirectory() as tmp:
            binaries = Path(tmp) / "bin"
            binaries.mkdir()
            (binaries / "kubectl").write_text(
                "#!/bin/bash\n"
                'echo "kubectl $*" >> "$CALLS"\n'
                'case "$2" in scaledjob) cat "$MOCK_SCALEDJOB" ;; daemonset) cat "$MOCK_DAEMONSET" ;; *) exit 9 ;; esac\n')
            (binaries / "aws").write_text(
                "#!/bin/bash\n"
                'echo "aws $*" >> "$CALLS"\n'
                '[[ "$1 $2 $3 $4" == "ssm get-parameter --name /adp/dev/gateway/crew-dashboard-origin" ]] || exit 9\n'
                '[[ -n "$MOCK_SSM_ORIGIN" ]] || { echo "An error occurred (${MOCK_SSM_ERROR:-ParameterNotFound}) when calling the GetParameter operation: $4" >&2; exit 254; }\n'
                'echo "$MOCK_SSM_ORIGIN"\n')
            for binary in binaries.iterdir():
                binary.chmod(0o755)
            (Path(tmp) / "scaledjob.json").write_text(json.dumps(scaledjob))
            (Path(tmp) / "daemonset.json").write_text(json.dumps(daemonset))
            calls = Path(tmp) / "calls"
            calls.touch()
            child = {k: v for k, v in os.environ.items() if not k.startswith("ADP_CREW_") and not k.startswith("ADP_CHAT_")}
            child.update({
                "PATH": f"{binaries}:{os.environ['PATH']}", "CALLS": str(calls), "MOCK_SSM_ORIGIN": ssm_origin,
                "MOCK_SCALEDJOB": str(Path(tmp) / "scaledjob.json"), "MOCK_DAEMONSET": str(Path(tmp) / "daemonset.json"),
                "ENVIRONMENT": "dev", "AWS_REGION": "us-east-1", "SUPERVISOR_IMAGE": SUPERVISOR, "SANDBOX_IMAGE": SANDBOX,
            })
            child.update(env or {})
            result = subprocess.run(["bash", str(self.SCRIPT)], capture_output=True, text=True, env=child)
            return result, calls.read_text()

    def test_matching_live_objects_pass_and_the_expectation_comes_from_ssm(self):
        result, calls = self.run_verify(*self.live())
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("[verify-chat] expected ADP_CREW_DASHBOARD_ORIGIN from ssm /adp/dev/gateway/crew-dashboard-origin: https://crew.example.test", result.stdout)
        self.assertIn("[verify-chat] live ScaledJob and pre-pull DaemonSet match SSM and the release.", result.stdout)
        self.assertIn("ok DaemonSet container prepull-sandbox image (== ScaledJob ADP_CHAT_SANDBOX_IMAGE)", result.stdout)
        self.assertIn("kubectl get scaledjob chat-agent-worker -n adp-gateway-agents -o json", calls)
        self.assertIn("kubectl get daemonset chat-agent-image-prepull -n adp-gateway-agents -o json", calls)
        # Both empty is the Crew-edge-off steady state, not drift; only ParameterNotFound counts as empty.
        result, _ = self.run_verify(*self.live(crew_origin=""), ssm_origin="")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("from ssm /adp/dev/gateway/crew-dashboard-origin (ParameterNotFound): <empty>", result.stdout)
        result, _ = self.run_verify(*self.live(crew_origin=""), ssm_origin="None")
        self.assertEqual(result.returncode, 0, result.stderr)

    def test_drift_fails_with_a_named_line_per_mismatch(self):
        for label, live, ssm, expected in (
            ("dashboard origin blanked (dev 2026-10-17)", self.live(crew_origin=""), "https://crew.example.test",
             "DRIFT ScaledJob env ADP_CREW_DASHBOARD_ORIGIN is empty while SSM holds 'https://crew.example.test'"),
            ("DaemonSet still on the previous sandbox digest", self.live(prepull_sandbox=SANDBOX.replace("b" * 64, "c" * 64)),
             "https://crew.example.test", "DRIFT DaemonSet container prepull-sandbox image"),
            ("DaemonSet supervisor digest", self.live(prepull=SANDBOX), "https://crew.example.test",
             "DRIFT DaemonSet container prepull image (supervisor)"),
            ("ScaledJob sandbox env differs from the build", self.live(sandbox_env=SANDBOX.replace("b" * 64, "c" * 64)),
             "https://crew.example.test", "DRIFT ScaledJob env ADP_CHAT_SANDBOX_IMAGE"),
            ("missing deadline", self.live(deadline=""), "https://crew.example.test",
             "DRIFT ScaledJob env ADP_CHAT_SANDBOX_START_DEADLINE_MS: live='' expected 5000..300000"),
            ("ScaledJob not Ready", self.live(ready="False"), "https://crew.example.test", "DRIFT ScaledJob Ready"),
            ("DaemonSet not rolled out", self.live(updated=1), "https://crew.example.test", "DRIFT DaemonSet updatedNumberScheduled"),
        ):
            with self.subTest(label=label):
                result, _ = self.run_verify(*live, ssm_origin=ssm)
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(expected, result.stderr)
                self.assertIn("live chat rollout drifts from SSM or the release", result.stderr)

    def test_a_failed_ssm_read_refuses_to_compare(self):
        """The expectation must never come from a failed read: on dev the AccessDenied read was
        treated as empty and `live='' expected=''` passed vacuously (#8058)."""
        for code in ("AccessDeniedException", "ThrottlingException"):
            with self.subTest(code=code):
                result, calls = self.run_verify(*self.live(crew_origin=""), ssm_origin="", env={"MOCK_SSM_ERROR": code})
                self.assertEqual(result.returncode, 1, result.stdout)
                self.assertIn(f"SSM read of /adp/dev/gateway/crew-dashboard-origin failed ({code}); refusing to compare against a failed read", result.stderr)
                self.assertNotIn("ok ", result.stdout)
                self.assertNotIn("kubectl", calls, "nothing is read from the cluster after a failed SSM read")

    def test_explicit_expectations_override_ssm_and_the_default_deadline(self):
        result, calls = self.run_verify(*self.live(crew_origin="https://override.example.test", deadline="90000"),
                                        env={"ADP_CREW_DASHBOARD_ORIGIN": "https://override.example.test",
                                             "ADP_CHAT_SANDBOX_START_DEADLINE_MS": "90000"})
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("expected ADP_CREW_DASHBOARD_ORIGIN from env", result.stdout)
        self.assertNotIn("aws ", calls)
        result, _ = self.run_verify(*self.live(deadline="120000"), env={"ADP_CHAT_SANDBOX_START_DEADLINE_MS": "90000"})
        self.assertEqual(result.returncode, 1)
        self.assertIn("DRIFT ScaledJob env ADP_CHAT_SANDBOX_START_DEADLINE_MS: live='120000' expected='90000'", result.stderr)

    def test_inputs_are_validated_before_any_cluster_access(self):
        for env in ({"SUPERVISOR_IMAGE": "adp-chat-agent:latest"}, {"SANDBOX_IMAGE": SUPERVISOR}, {"ENVIRONMENT": "Dev"}, {"NAMESPACE": "other"}):
            with self.subTest(env=env):
                result, calls = self.run_verify(*self.live(), env=env)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(calls, "")


if __name__ == "__main__":
    unittest.main()
