"""Execute the factory upgrade stage with service doubles to catch omitted publishes."""

import os
from pathlib import Path
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[3]
SHA = "b" * 40
DIGEST = "sha256:" + "a" * 64
REGISTRY = "111122223333.dkr.ecr.us-east-1.amazonaws.com"


class FactoryArtifactsTests(unittest.TestCase):
    def run_stage(self, package_exit=0, chat_exit=0, intake_managed=True,
                  current_pentest_client="value"):
        source = (ROOT / "platform/scripts/deploy-all.sh").read_text()
        start = source.index(
            'if [ "$DEPLOY_FACTORY" = true ]; then\n  step "Step 10/11:'
        )
        # Exercise the factory body, excluding its surrounding checkpoint wrapper.
        block = source[start : source.index("\ndeploy_phase_complete", start)]
        prefix = """set -euo pipefail
step() { :; }; ok() { :; }; warn() { :; }
fail() { echo "$*" >&2; exit 1; }
bash() {
  echo "script $(basename "$1") image=${AGENT_IMAGE:-}" >> "$CALLS"
  if [[ "$1" == */build-agent-factory-lambdas.sh ]]; then return "$PACKAGE_EXIT"; fi
}
python3() {
  if [[ "$1" == */upgrade-chat.py ]]; then echo "chat $2" >> "$CALLS"; return 0; fi
  command python3 "$@"
}
terraform_update_apply() { echo "plan $1" >> "$CALLS"; }
tf_adopt_existing() { :; }
terraform() {
  if [ "$1" = console ]; then echo "$INTAKE_MANAGED_TEST"; fi
  if [ "$1" = output ]; then echo value; fi
}
kubectl() {
  if [ "$1" = apply ]; then cat >/dev/null; fi
  if [ "$1" = get ]; then
    if [ "$2" = configmap ]; then echo "$CURRENT_PENTEST_CLIENT_TEST";
    else echo "${AGENT_IMAGE:-}"; fi
  fi
  if [ "$1 $2" = "rollout restart" ]; then echo "restart gateway" >> "$CALLS"; fi
}
run_codebuild() {
  echo "build $1 tag=$IMAGE_TAG" >> "$CALLS"
  if [[ "$1" == *-chat-agent ]]; then return "$CHAT_EXIT"; fi
}
"""
        with tempfile.TemporaryDirectory() as tmp:
            calls = Path(tmp) / "calls"
            binary = Path(tmp) / "aws"
            binary.write_text(
                '#!/bin/sh\n'
                'if [ "$1 $2" = "iam list-role-policies" ]; then '
                'echo \'{"PolicyNames":["adp-dev-policy-gateway-intake"]}\'; exit 0; fi\n'
                'if [ "$1 $2" = "iam get-role-policy" ]; then '
                'echo \'{"PolicyDocument":{"Version":"2012-10-17","Statement":[]}}\'; exit 0; fi\n'
                'printf "sha256:%s\\n" "' + "a" * 64 + '"\n'
            )
            binary.chmod(0o755)
            env = dict(
                os.environ,
                ROOT_DIR=str(ROOT),
                SCRIPT_DIR=str(ROOT / "platform/scripts"),
                ENVIRONMENT="dev",
                AWS_REGION="us-east-1",
                ACCOUNT_ID="111122223333",
                DEPLOY_FACTORY="true",
                DEPLOY_GATEWAY="true",
                UPDATE_MODE="true",
                LOCAL_MODE="false",
                UPGRADE_RUN_DIR=tmp,
                STATE_BUCKET="state",
                REGISTRY=REGISTRY,
                IMAGE_TAG=SHA,
                CALLS=str(calls),
                PACKAGE_EXIT=str(package_exit),
                CHAT_EXIT=str(chat_exit),
                INTAKE_MANAGED_TEST=str(intake_managed).lower(),
                CURRENT_PENTEST_CLIENT_TEST=current_pentest_client,
                PATH=tmp + os.pathsep + os.environ["PATH"],
            )
            result = subprocess.run(
                ["bash", "-c", prefix + (ROOT / 'platform/scripts/gateway-rollout.sh').read_text() + '\n' + block + '\nprintf "tag=%s\\n" "$IMAGE_TAG"'],
                env=env,
                text=True,
                capture_output=True,
            )
            return result, calls.read_text().splitlines()

    def test_all_artifacts_are_published_with_distinct_worker_images(self):
        result, calls = self.run_stage()
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(
            calls,
            [
                "script build-agent-factory-lambdas.sh image=",
                "chat prepare",
                "plan agent-factory",
                "plan agent-factory",
                "chat drain",
                "plan agent-factory",
                "plan agent-factory",
                "chat verify",
                f"build adp-dev-agent-gateway tag={SHA}",
                f"build adp-dev-chat-agent tag={SHA}",
            ],
        )
        self.assertIn("tag=" + SHA, result.stdout)

    def test_inline_mode_runs_one_factory_plan(self):
        result, calls = self.run_stage(intake_managed=False)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.count("plan agent-factory"), 3)

    def test_changed_pentest_client_restarts_gateway(self):
        result, calls = self.run_stage(current_pentest_client="old-value")
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(calls.count("restart gateway"), 1)

    def test_failed_lambda_package_stops_before_infrastructure(self):
        result, calls = self.run_stage(package_exit=43)
        self.assertEqual(result.returncode, 43)
        self.assertEqual(len(calls), 1)

    def test_failed_chat_build_stops_before_chat_deployment(self):
        result, calls = self.run_stage(chat_exit=44)
        self.assertEqual(result.returncode, 44)
        self.assertFalse(any("deploy-chat-scaledjob.sh" in line for line in calls))


if __name__ == "__main__":
    unittest.main()
