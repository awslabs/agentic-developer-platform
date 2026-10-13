import json
import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "modules/tools/deploy.sh"
WORKFLOW = ROOT / ".github/workflows/tools-platform-deploy.yml"
ACCOUNT = "123456789012"
ROLE = f"arn:aws:iam::{ACCOUNT}:role/adp-tools-trusted-deployment"
FACADE_ROLE = f"arn:aws:iam::{ACCOUNT}:role/adp-dev-role-tools-facade"
GATEWAY_ARN = f"arn:aws:bedrock-agentcore:us-east-1:{ACCOUNT}:gateway/example"
KEY_ARN = f"arn:aws:kms:us-east-1:{ACCOUNT}:key/00000000-0000-0000-0000-000000000001"
URL = "https://tools.example.invalid/mcp"


class ReleaseScriptTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        executable_dir = self.directory / "bin"
        executable_dir.mkdir()
        executables = {
            "git": '''#!/usr/bin/env bash
if [[ "$1" == -C ]]; then shift 2; fi
if [[ "$1" == rev-parse ]]; then
  if [[ "$2" == HEAD ]]; then echo "$ADP_SOURCE_REVISION"; else echo "${FAKE_MAIN_SHA:-$ADP_SOURCE_REVISION}"; fi
  exit 0
fi
if [[ "$1" == merge-base ]]; then test "${FAKE_GIT_REJECT:-}" != true; exit; fi
exit 2
''',
            "terraform": '''#!/usr/bin/env bash
printf '%s\\n' "$*" >> "$FAKE_TF_LOG"
case " $* " in
  *" output -json "*) cat "$FAKE_OUTPUTS" ;;
  *" show -json "*) cat "$FAKE_PLAN_JSON" ;;
  *" plan "*) for argument in "$@"; do if [[ "$argument" == -out=* ]]; then touch "${argument#-out=}"; fi; done; exit "${FAKE_PLAN_RESULT:-0}" ;;
  *" apply "*) test -f "${!#}" ;;
esac
''',
            "aws": '''#!/usr/bin/env bash
case "$1 $2" in
  'sts get-caller-identity')
    if [[ " $* " == *' --query Account '* ]]; then echo 123456789012
    elif [[ " $* " == *' --query Arn '* ]]; then echo arn:aws:sts::123456789012:assumed-role/adp-tools-trusted-deployment/ci
    else printf '{"Account":"123456789012","Arn":"arn:aws:sts::123456789012:assumed-role/adp-tools-trusted-deployment/ci"}\\n'; fi ;;
  'bedrock-agentcore-control get-gateway') printf '{"status":"%s","gatewayId":"example","gatewayArn":"%s","gatewayUrl":"%s","kmsKeyArn":"%s"}\\n' "${FAKE_GATEWAY_STATUS:-READY}" "$FAKE_GATEWAY_ARN" "$FAKE_GATEWAY_URL" "$FAKE_KEY_ARN" ;;
  'ssm put-parameter') printf '%s\\n' "$*" >> "$FAKE_AWS_LOG" ;;
  'ssm get-parameter') [[ "${FAKE_MISSING_SSM:-}" != true ]] ;;
  'ecr describe-repositories') [[ "${FAKE_MISSING_ECR:-}" != true ]] ;;
  *) exit 2 ;;
esac
''',
            "sleep": "#!/usr/bin/env bash\nexit 0\n",
            "kubectl": "#!/usr/bin/env bash\n[[ ${FAKE_MISSING_CONTEXT:-} != true ]]\n",
        }
        for name, text in executables.items():
            destination = executable_dir / name
            destination.write_text(text)
            destination.chmod(0o755)
        self.outputs = self.directory / "outputs.json"
        self.outputs.write_text(json.dumps({
            "gateway_id": {"value": "example"},
            "assertion_signing_key_arn": {"value": "arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000002"},
            "execution_table_name": {"value": "adp-tools-dev-executions"},
            "gateway_arn": {"value": GATEWAY_ARN},
            "gateway_url": {"value": URL},
            "kms_key_arn": {"value": KEY_ARN},
            "caller_role_arn": {"value": FACADE_ROLE},
            "target_ids": {"value": {"websearch": "search-target", "code-interpreter": "code-target", "browser": "browser-target"}},
        }))
        self.plan = self.directory / "plan.json"
        self.plan.write_text(json.dumps({
            "resource_changes": [{"address": "aws_bedrockagentcore_gateway.tools", "change": {"actions": ["update"]}}],
        }))
        self.tf_log = self.directory / "terraform.log"
        self.aws_log = self.directory / "aws.log"
        self.release_dir = self.directory / "release"
        self.env = {
            **os.environ,
            "PATH": f"{executable_dir}:{os.environ['PATH']}",
            "RUNNER_TEMP": str(self.directory),
            "ADP_TOOLS_MODE": "apply",
            "ADP_TOOLS_ENVIRONMENT": "dev",
            "ADP_TOOLS_AWS_REGION": "us-east-1",
            "ADP_TOOLS_ACCOUNT_ID": ACCOUNT,
            "ADP_TOOLS_STATE_BUCKET": "state.example.invalid",
            "ADP_TOOLS_DEPLOY_ROLE_ARN": ROLE,
            "ADP_TOOLS_TFVARS_JSON": json.dumps({"aws_account_id": ACCOUNT, "tools_facade_role_arn": FACADE_ROLE, "interceptor_lambda_arn": f"arn:aws:lambda:us-east-1:{ACCOUNT}:function:example-interceptor", "interceptor_execution_role_arn": f"arn:aws:iam::{ACCOUNT}:role/example-interceptor"}),
            "ADP_TOOLS_RELEASE_DIR": str(self.release_dir),
            "ADP_SOURCE_REVISION": "a" * 40,
            "ADP_DEFINITION_REVISION": "b" * 40,
            "ADP_CORRELATION": "c" * 64,
            "GITHUB_ACTIONS": "true",
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_WORKFLOW": "Deploy tools platform",
            "GITHUB_EVENT_NAME": "push",
            "FAKE_TF_LOG": str(self.tf_log),
            "FAKE_AWS_LOG": str(self.aws_log),
            "FAKE_OUTPUTS": str(self.outputs),
            "FAKE_PLAN_JSON": str(self.plan),
            "FAKE_GATEWAY_ARN": GATEWAY_ARN,
            "FAKE_GATEWAY_URL": URL,
            "FAKE_KEY_ARN": KEY_ARN,
        }

    def invoke(self):
        return subprocess.run(["bash", str(SCRIPT), "--infra", "--targets"], env=self.env,
                              cwd=ROOT, capture_output=True, text=True, check=False)

    def test_release_plans_applies_verifies_and_publishes(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        terraform_calls = self.tf_log.read_text()
        self.assertLess(terraform_calls.index(" plan "), terraform_calls.index(" apply "))
        self.assertIn("key=tools/platform/dev.tfstate", terraform_calls)
        release = json.loads((self.release_dir / "release.json").read_text())
        self.assertEqual(release["gateway_id"], "example")
        self.assertEqual(release["kms_key_arn"], KEY_ARN)
        self.assertEqual(release["caller_role_arn"], FACADE_ROLE)
        self.assertEqual(set(release["targets"]), {"websearch", "code-interpreter", "browser"})
        self.assertEqual(release["source_revision"], "a" * 40)
        writes = self.aws_log.read_text()
        self.assertEqual(writes.count("ssm put-parameter"), 9)
        self.assertIn("--name /adp/dev/tools/assertion-signing-key-arn --value arn:aws:kms:us-east-1:123456789012:key/00000000-0000-0000-0000-000000000002", writes)
        self.assertIn("--name /adp/dev/tools/execution-table-name --value adp-tools-dev-executions", writes)
        self.assertIn("--name /adp/dev/tools/gateway-id --value example", writes)
        self.assertIn(f"--name /adp/dev/tools/gateway-url --value {URL}", writes)
        self.assertIn(f"--name /adp/dev/tools/gateway-arn --value {GATEWAY_ARN}", writes)
        self.assertIn(f"--name /adp/dev/tools/caller-role-arn --value {FACADE_ROLE}", writes)
        self.assertIn("--name /adp/dev/tools/release", writes)

    def test_missing_interceptor_refuses_unprotected_target_release(self):
        self.env["ADP_TOOLS_TFVARS_JSON"] = json.dumps({"aws_account_id": ACCOUNT, "tools_facade_role_arn": FACADE_ROLE})
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Tools targets require a configured interceptor", result.stderr)
        self.assertFalse(self.tf_log.exists())

    def test_stage_selection_and_resume_use_target_bound_state(self):
        state = self.directory / "deploy-state.json"
        self.env["ADP_TOOLS_DEPLOY_STATE_FILE"] = str(state)
        command = ["bash", str(SCRIPT), "--infra"]
        first = subprocess.run(command, env=self.env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(first.returncode, 0, first.stderr)
        self.assertEqual(json.loads(state.read_text())["completed"], ["infra"])
        self.assertEqual(self.tf_log.read_text().count(" apply "), 1)
        resume = subprocess.run([*command, "--resume"], env=self.env, cwd=ROOT,
                                capture_output=True, text=True)
        self.assertEqual(resume.returncode, 0, resume.stderr)
        self.assertIn("Resuming: infra already complete", resume.stdout)
        self.assertEqual(self.tf_log.read_text().count(" apply "), 1)
        rerun = subprocess.run(command, env=self.env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(rerun.returncode, 0, rerun.stderr)
        self.assertEqual(self.tf_log.read_text().count(" apply "), 2)
        self.env["ADP_TOOLS_ENVIRONMENT"] = "prod"
        mismatch = subprocess.run([*command, "--resume"], env=self.env, cwd=ROOT,
                                  capture_output=True, text=True)
        self.assertNotEqual(mismatch.returncode, 0)
        self.assertIn("different target", mismatch.stderr)

    def test_no_change_plan_does_not_reapply_infrastructure(self):
        self.env["ADP_TOOLS_DEPLOY_STATE_FILE"] = str(self.directory / "deploy-state.json")
        self.plan.write_text(json.dumps({"resource_changes": []}))
        result = subprocess.run(["bash", str(SCRIPT), "--infra"], env=self.env,
                                cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("0 to add, 0 to change, 0 to destroy", result.stdout)
        self.assertNotIn(" apply ", self.tf_log.read_text())
        self.assertEqual(json.loads((self.directory / "deploy-state.json").read_text())["completed"], ["infra"])

    def test_stage_plan_never_applies_or_writes_state(self):
        self.env["ADP_TOOLS_DEPLOY_STATE_FILE"] = str(self.directory / "deploy-state.json")
        self.env["ADP_TOOLS_MODE"] = "plan"
        result = subprocess.run(["bash", str(SCRIPT), "--plan", "--infra", "--targets"],
                                env=self.env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip().splitlines(), ["Plan: infra", "Plan: targets"])
        self.assertFalse(self.tf_log.exists())
        self.assertFalse((self.directory / "deploy-state.json").exists())

    def test_plan_fails_before_apply_when_platform_prerequisites_are_missing(self):
        # The façade stage writes its own kubeconfig, so a missing local context is
        # not a prerequisite failure; the gateway URL parameter and the repository are.
        self.env.update(ADP_TOOLS_EKS_CLUSTER_NAME="example-eks", FAKE_MISSING_CONTEXT="true")
        command = ["bash", str(SCRIPT), "--plan", "--facade"]
        for missing, expected in [("FAKE_MISSING_SSM", "gateway invoke URL SSM parameter"),
                                  ("FAKE_MISSING_ECR", "ECR repository")]:
            self.env[missing] = "true"
            result = subprocess.run(command, env=self.env, cwd=ROOT,
                                    capture_output=True, text=True)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(expected, result.stderr)
            self.assertFalse(self.tf_log.exists())
            self.assertFalse(self.aws_log.exists())
            self.env.pop(missing)

    def test_tools_only_launch_uses_shared_script_and_rejects_conflicting_scopes(self):
        launcher = (ROOT / "platform/scripts/deploy-all.sh").read_text()
        self.assertIn('--tools-only) TOOLS_ONLY=true', launcher)
        self.assertIn('"$AGENT_CONTEXT_ONLY" "$INSIGHTS_ONLY" "$TOOLS_ONLY"', launcher)
        self.assertIn('exec bash "$ROOT_DIR/modules/tools/deploy.sh" "${args[@]}"', launcher)
        help_result = subprocess.run(["bash", str(ROOT / "platform/scripts/deploy-all.sh"), "--help"],
                                     env=self.env, cwd=ROOT, capture_output=True, text=True)
        self.assertEqual(help_result.returncode, 0, help_result.stderr)
        self.assertIn("--tools-only", help_result.stdout)

    def test_mismatched_caller_role_cannot_publish(self):
        outputs = json.loads(self.outputs.read_text())
        outputs["caller_role_arn"]["value"] = f"arn:aws:iam::{ACCOUNT}:role/other-role"
        self.outputs.write_text(json.dumps(outputs))
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertFalse(self.aws_log.exists())
        self.assertFalse(self.release_dir.exists())

    def test_plan_does_not_apply_or_publish(self):
        self.env["ADP_TOOLS_MODE"] = "plan"
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn(" plan ", self.tf_log.read_text())
        self.assertNotIn(" apply ", self.tf_log.read_text())
        self.assertFalse(self.aws_log.exists())
        self.assertFalse(self.release_dir.exists())

    def test_deploy_rejects_leftover_teardown_override(self):
        override = ROOT / "modules/tools/platform/infra/adp_teardown_target_override.tf.json"
        self.addCleanup(override.unlink, missing_ok=True)
        override.write_text('{}')
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("teardown provider/KMS override", result.stderr)
        self.assertFalse(self.tf_log.exists())

    def test_apply_refuses_non_ci_or_unreviewed_source(self):
        self.env["GITHUB_ACTIONS"] = "false"
        self.assertNotEqual(self.invoke().returncode, 0)
        self.env["GITHUB_ACTIONS"] = "true"
        self.env["FAKE_GIT_REJECT"] = "true"
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.tf_log.exists())

    def test_failed_health_check_cannot_publish(self):
        self.env["FAKE_GATEWAY_STATUS"] = "FAILED"
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("did not become READY", result.stderr)
        self.assertFalse(self.aws_log.exists())
        self.assertFalse(self.release_dir.exists())

    def test_clean_drift_exits_without_apply_or_publication(self):
        self.env.update(ADP_TOOLS_MODE="drift", GITHUB_EVENT_NAME="schedule")
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("-detailed-exitcode -lock=false", self.tf_log.read_text())
        self.assertNotIn(" apply ", self.tf_log.read_text())
        self.assertFalse(self.aws_log.exists())

    def test_changed_gateway_fails_naming_the_drift(self):
        self.env.update(ADP_TOOLS_MODE="drift", GITHUB_EVENT_NAME="schedule", FAKE_PLAN_RESULT="2")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("Tools platform drift: aws_bedrockagentcore_gateway.tools", result.stderr)
        self.assertNotIn(" apply ", self.tf_log.read_text())
        self.assertFalse(self.release_dir.exists())

    def test_failed_plan_is_not_reported_as_drift(self):
        self.env.update(ADP_TOOLS_MODE="drift", GITHUB_EVENT_NAME="schedule", FAKE_PLAN_RESULT="1")
        result = self.invoke()
        self.assertNotEqual(result.returncode, 0)
        self.assertNotIn("Tools platform drift:", result.stderr)

    def test_drift_refuses_a_source_older_than_main(self):
        self.env.update(ADP_TOOLS_MODE="drift", GITHUB_EVENT_NAME="schedule", FAKE_MAIN_SHA="b" * 40)
        self.assertNotEqual(self.invoke().returncode, 0)
        self.assertFalse(self.tf_log.exists())

    def test_workflow_release_requires_guard_and_environment(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        release = workflow["jobs"]["release"]
        self.assertEqual(release["needs"], "guard")
        self.assertIn("adp-tools-deploy-prod", release["environment"])
        self.assertIn("adp-tools-deploy-dev", release["environment"])
        self.assertIn("refs/heads/main", release["if"])
        self.assertTrue(any("modules/tools/deploy.sh --infra --targets" in step.get("run", "") for step in release["steps"]))
        self.assertTrue(any(step.get("with", {}).get("name") == "adp-release-tools-platform" for step in release["steps"]))

    def test_scheduled_or_dispatched_drift_job_cannot_apply(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        self.assertIn("schedule", workflow[True])
        drift = workflow["jobs"]["drift"]
        self.assertEqual(drift["needs"], "guard")
        self.assertEqual(drift["environment"], "adp-tools-deploy-dev")
        self.assertIn("inputs.mode == 'drift'", drift["if"])
        self.assertIn("inputs.mode != 'drift'", workflow["jobs"]["release"]["if"])
        run_step = next(step for step in drift["steps"] if "modules/tools/deploy.sh" in step.get("run", ""))
        self.assertEqual(run_step["env"]["ADP_TOOLS_MODE"], "drift")


if __name__ == "__main__":
    unittest.main()
