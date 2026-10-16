"""Render the actual deploy script's Deployment block without AWS/Kubernetes."""
import os
from pathlib import Path
import subprocess
import unittest

ROOT = Path(__file__).resolve().parents[3]


class DeploymentRenderTests(unittest.TestCase):
    def test_image_and_all_feature_flags_are_rendered(self):
        source = (ROOT / "platform/scripts/deploy-all.sh").read_text()
        start = source.index("  # Render deployment settings as well as the ConfigMap.")
        end = source.index('\n  if [ "$UPDATE_MODE" = true ]; then', start)
        block = source[start:end]
        for enabled in ("false", "true"):
            with self.subTest(enabled=enabled):
                env = dict(os.environ, ENVIRONMENT="test", REGISTRY="example.test",
                           IMAGE_TAG="release-sha", TEST_FLAG=enabled,
                           GATEWAY_IMAGE="example.test/adp-gateway:release-sha",
                           PERSONA_MODEL_MAPPING_ENABLED="false")
                prefix = '''set -euo pipefail
UPDATE_MODE=false
_get_ssm() { echo "$TEST_FLAG"; }
fail() { echo "$*" >&2; exit 1; }
gateway_deployment_replicas() { echo 2; }
kubectl() { shift; shift; cat "$1"; }
migrate_gateway_before_rollout() { printf 'MIGRATED manifest=%s image=%s\\n' "$1" "$2"; cat "$1" >&2; }
'''
                result = subprocess.run(["/bin/bash", "-c", prefix + block],
                                        cwd=ROOT / "modules/gateway", env=env,
                                        text=True, capture_output=True)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotRegex(result.stdout, r'__[A-Z_]+__|REPLACE_WITH_GATEWAY_IMAGE')
                # The schema migration runs on the rendered manifest with the release image
                # before the Deployment is applied (parity with gateway-deploy.yml).
                self.assertRegex(result.stdout, r'MIGRATED manifest=\S+ image=example.test/adp-gateway:release-sha')
                self.assertLess(result.stdout.index("MIGRATED"), result.stdout.index("image: example.test"))
                self.assertIn("image: example.test/adp-gateway:release-sha", result.stderr)
                self.assertIn("image: example.test/adp-gateway:release-sha", result.stdout)
                for flag in ("FEATURE_ORCHESTRATION_ENGINE_ENABLED",
                             "FEATURE_AGENT_CONTROL_ENABLED", "FEATURE_AGENT_EXPLANATIONS_ENABLED", "FEATURE_NEW_UI_ENABLED"):
                    self.assertRegex(result.stdout, rf'name: {flag}\s+value: "{enabled}"')


if __name__ == "__main__":
    unittest.main()
