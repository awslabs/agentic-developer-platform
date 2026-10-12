import os
import subprocess
import tempfile
import unittest
from pathlib import Path

import yaml


ROOT = Path(__file__).resolve().parents[4]
GUARD = ROOT / "modules/tools/platform/scripts/guard_dispatch.sh"
WORKFLOW = ROOT / ".github/workflows/tools-platform-deploy.yml"


class DispatchGuardTests(unittest.TestCase):
    def setUp(self):
        self.env = {
            **os.environ,
            "GITHUB_REF": "refs/heads/main",
            "GITHUB_EVENT_NAME": "workflow_dispatch",
            "GITHUB_SHA": "a" * 40,
            "ADP_CORRELATION": "b" * 64,
            "ADP_SOURCE": "a" * 40,
            "ADP_DEFINITION": "c" * 40,
            "ACTUAL_DEFINITION": "c" * 40,
            "ADP_MANUAL_SOURCE": "",
        }

    def guard(self, phase, cwd=None):
        return subprocess.run(
            ["bash", str(GUARD), phase], env=self.env, cwd=cwd,
            capture_output=True, text=True, check=False,
        )

    def test_valid_engine_and_manual_definition(self):
        self.assertEqual(self.guard("definition").returncode, 0)
        self.env.update(ADP_CORRELATION="", ADP_SOURCE="", ADP_DEFINITION="", ADP_MANUAL_SOURCE="a" * 40)
        self.assertEqual(self.guard("definition").returncode, 0)

    def test_mismatch_and_missing_engine_fields_refused(self):
        self.env["ACTUAL_DEFINITION"] = "d" * 40
        self.assertNotEqual(self.guard("definition").returncode, 0)
        self.env["ADP_DEFINITION"] = ""
        self.assertNotEqual(self.guard("definition").returncode, 0)
        self.env["ADP_MANUAL_SOURCE"] = "e" * 40
        self.assertNotEqual(self.guard("definition").returncode, 0)

    def test_non_main_dispatch_refused(self):
        self.env["GITHUB_REF"] = "refs/heads/feature"
        self.assertNotEqual(self.guard("definition").returncode, 0)

    def test_scheduled_dev_drift_requires_main_and_refuses_prod(self):
        self.env.update(GITHUB_EVENT_NAME="schedule", GITHUB_SHA="a" * 40, ADP_TOOLS_MODE="drift", ADP_TOOLS_ENVIRONMENT="dev")
        self.assertEqual(self.guard("definition").returncode, 0)
        self.env["ADP_TOOLS_ENVIRONMENT"] = "prod"
        self.assertNotEqual(self.guard("definition").returncode, 0)
        self.env.update(ADP_TOOLS_ENVIRONMENT="dev", GITHUB_REF="refs/heads/feature")
        self.assertNotEqual(self.guard("definition").returncode, 0)

    def test_source_must_be_ancestor_of_main(self):
        with tempfile.TemporaryDirectory() as directory:
            def git(*args):
                return subprocess.run(["git", *args], cwd=directory, capture_output=True, text=True, check=True).stdout.strip()

            git("init", "-b", "main")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "base")
            base = git("rev-parse", "HEAD")
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "reviewed")
            git("update-ref", "refs/remotes/origin/main", git("rev-parse", "HEAD"))
            self.env["ADP_SOURCE"] = base
            self.assertEqual(self.guard("source", directory).returncode, 0)
            git("checkout", "-b", "feature", base)
            git("-c", "user.name=Test", "-c", "user.email=test@example.invalid", "commit", "--allow-empty", "-m", "unreviewed")
            self.env["ADP_SOURCE"] = git("rev-parse", "HEAD")
            self.assertNotEqual(self.guard("source", directory).returncode, 0)

    def test_workflow_rejects_before_source_checkout_and_plan(self):
        workflow = yaml.safe_load(WORKFLOW.read_text())
        steps = workflow["jobs"]["guard"]["steps"]
        self.assertEqual(steps[0]["with"]["ref"], "${{ github.workflow_sha }}")
        self.assertIn("guard_dispatch.sh definition", steps[1]["run"])
        self.assertIn("guard_dispatch.sh source", steps[2]["run"])
        self.assertEqual(steps[3]["with"]["ref"], "${{ inputs.manual_source_revision || inputs.adp_source_revision || github.sha }}")
        self.assertNotIn("terraform plan", "\n".join(step.get("run", "") for step in steps[:3]))


if __name__ == "__main__":
    unittest.main()
