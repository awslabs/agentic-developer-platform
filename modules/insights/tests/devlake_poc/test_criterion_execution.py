"""Controlled source execution never makes offline tests into live acceptance."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"


class CriterionExecutionTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import criterion_execution

        self.producer = criterion_execution
        self.plan = json.loads(MAPPING.read_text())
        self.manifest = {
            "source_revision": subprocess.check_output(["git", "rev-parse", "HEAD"], cwd=ROOT).decode().strip(),
            "definition_revision": "b" * 40, "run_id": "123", "run_attempt": "1",
            "component_digests": {name: "c" * 64 for name in
                                  ("gateway", "connector", "collector", "schema", "mapper", "configuration")},
        }

    def test_actual_pinned_scenario_runs_but_cannot_claim_live_pass(self):
        receipt = self.producer.execute(self.manifest, self.plan, "S02-AC-01")
        self.assertEqual(receipt["outcome"], "not-run")
        self.assertEqual(receipt["observations"]["scenario_execution"]["status"], "pass")
        self.assertEqual(receipt["source_revision"], self.manifest["source_revision"])

    def test_offline_cleanup_selector_runs_without_claiming_live_cleanup(self):
        receipt = self.producer.execute(self.manifest, self.plan, "S08-AC-03")
        self.assertEqual(receipt["scenario_id"], "SCN-03")
        self.assertEqual(receipt["outcome"], "not-run")
        self.assertEqual(receipt["observations"]["scenario_execution"]["status"], "pass")

    def test_cleanup_source_artifact_readback_preserves_not_run_and_rejects_forged_pass(self):
        import verify_campaign

        criterion = next(row for row in self.plan["criteria"] if row["criterion_id"] == "S08-AC-03")
        with tempfile.TemporaryDirectory() as directory:
            artifact = Path(directory) / "observation.json"
            source_manifest = Path(directory) / "manifest.json"
            source_manifest.write_text(json.dumps({
                **self.manifest,
                "acceptance_mapping_sha256": hashlib.sha256(MAPPING.read_bytes()).hexdigest(),
            }))
            source_manifest.chmod(0o600)
            command = [sys.executable, str(SOURCE / "criterion_execution.py"),
                       "--manifest", str(source_manifest), "--plan", str(MAPPING),
                       "--criterion-id", "S08-AC-03", "--output", str(artifact)]
            subprocess.run(command, cwd=ROOT, env={**os.environ, "GITHUB_ACTIONS": "true"},
                           capture_output=True, check=True, timeout=300)
            self.assertEqual(stat.S_IMODE(artifact.stat().st_mode), 0o600)
            receipt = json.loads(artifact.read_bytes())
            manifest = {**self.manifest, "criteria": {"S08-AC-03": {
                "ref": str(artifact), "sha256": hashlib.sha256(artifact.read_bytes()).hexdigest(),
            }}}
            def readback(reference):
                return Path(reference).read_bytes()
            measured = verify_campaign._criterion_document(manifest, {"S08-AC-03": criterion}, readback, "closure")
            self.assertEqual(measured["criteria"]["S08-AC-03"]["outcome"], "not-run")
            self.assertEqual(measured["required_not_run"], 1)
            self.assertEqual(measured["status"], "fail")

            artifact.write_text(json.dumps({**receipt, "outcome": "pass"}, sort_keys=True))
            with self.assertRaisesRegex(ValueError, "readback digest differs"):
                verify_campaign._criterion_document(manifest, {"S08-AC-03": criterion}, readback, "closure")
            manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(artifact.read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "offline scenario cannot earn a live outcome"):
                verify_campaign._criterion_document(manifest, {"S08-AC-03": criterion}, readback, "closure")

    def test_mapped_insights_selectors_are_executable_but_never_earn_live_pass(self):
        selected = [row for row in self.plan["criteria"]
                    if row["story"] in self.producer.OFFLINE_STORIES and
                    row["scenario_kind"] in ("automatic-e2e", "automatic-integration")]
        self.assertEqual(len(selected), 28)

        def run(args, **kwargs):
            if args[0] == "git":
                return subprocess.run(args, **kwargs)
            return subprocess.CompletedProcess(args, 0)

        for row in selected:
            with self.subTest(criterion_id=row["criterion_id"]):
                receipt = self.producer.execute(self.manifest, self.plan, row["criterion_id"], run=run)
                self.assertEqual(receipt["evidence_ref"], row["scenario_reference"])
                self.assertEqual(receipt["outcome"], "not-run")
                self.assertEqual(receipt["observations"]["scenario_execution"]["status"], "pass")
                self.assertEqual(len(receipt["observations"]["scenario_execution"]["source_sha256"]), 64)

    def test_other_stories_and_swapped_selector_paths_refuse_before_running(self):
        for criterion_id in ("S01-AC-01", "S08-AC-01", "S08-AC-02", "S10-AC-01", "S11-AC-01", "S12-AC-01"):
            with self.subTest(criterion_id=criterion_id), self.assertRaisesRegex(ValueError, "no executable producer"):
                self.producer.execute(self.manifest, self.plan, criterion_id)
        changed = json.loads(json.dumps(self.plan))
        row = next(item for item in changed["criteria"] if item["criterion_id"] == "S05-AC-01")
        row["scenario_reference"] = "modules/insights/tests/devlake_poc/test_s02.py::test_install"
        with self.assertRaisesRegex(ValueError, "no executable producer"):
            self.producer.execute(self.manifest, changed, "S05-AC-01")
        row["scenario_reference"] = "modules/insights/tests/devlake_poc/../../test_s05.py::test_evidence_chain"
        with self.assertRaisesRegex(ValueError, "no executable producer"):
            self.producer.execute(self.manifest, changed, "S05-AC-01")

    def test_failed_and_skipped_executions_remain_distinct(self):
        for code, outcome in ((1, "fail"), (2, "skipped"), (3, "not-run")):
            with self.subTest(code=code):
                def run(args, **kwargs):
                    if args[0] == "git":
                        return subprocess.run(args, **kwargs)
                    return subprocess.CompletedProcess(args, code)

                receipt = self.producer.execute(self.manifest, self.plan, "S02-AC-01", run=run)
                self.assertEqual(receipt["outcome"], outcome)
                self.assertEqual(receipt["observations"]["scenario_execution"]["status"], outcome)

    def test_missing_producer_and_changed_source_pin_refuse_before_execution(self):
        with self.assertRaisesRegex(ValueError, "pinned source revision"):
            self.producer.execute({**self.manifest, "source_revision": "a" * 40}, self.plan, "S02-AC-01")
        changed = json.loads(json.dumps(self.plan))
        next(row for row in changed["criteria"] if row["criterion_id"] == "S02-AC-01")[
            "scenario_reference"] = "modules/insights/tests/devlake_poc/test_s02.py::test_missing_producer"
        with self.assertRaisesRegex(ValueError, "selector is absent"):
            self.producer.execute(self.manifest, changed, "S02-AC-01")

    def test_protected_source_workflow_uploads_the_scoped_receipt(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-scenario-source.yml").read_text()
        self.assertIn("environment: adp-devlake-campaign", workflow)
        self.assertIn("github.event.repository.default_branch", workflow)
        self.assertIn("criterion_execution.py", workflow)
        self.assertIn("--output \"$RUNNER_TEMP/observation.json\"", workflow)
        self.assertIn("uses: actions/upload-artifact@v4", workflow)
        self.assertIn("devlake-offline-${{ inputs.criterion_id }}-${{ github.run_id }}-${{ github.run_attempt }}", workflow)

    def test_cli_refuses_unprotected_context_and_changed_mapping(self):
        with tempfile.TemporaryDirectory() as directory:
            manifest = Path(directory) / "manifest.json"
            output = Path(directory) / "observation.json"
            manifest.write_text(json.dumps(self.manifest))
            manifest.chmod(0o600)
            command = [sys.executable, str(SOURCE / "criterion_execution.py"),
                       "--manifest", str(manifest), "--plan", str(MAPPING),
                       "--criterion-id", "S02-AC-01", "--output", str(output)]
            import os

            environment = {**os.environ, "GITHUB_ACTIONS": "false"}
            result = subprocess.run(command, env=environment, capture_output=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"protected source workflow context is required", result.stderr)
            self.assertFalse(output.exists())
            environment["GITHUB_ACTIONS"] = "true"
            result = subprocess.run(command, env=environment, capture_output=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"accepted inventory differs from pinned source", result.stderr)
            self.assertFalse(output.exists())
            self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(MAPPING.read_bytes()).hexdigest()
            manifest.write_text(json.dumps(self.manifest))
            manifest.chmod(0o644)
            result = subprocess.run(command, env=environment, capture_output=True, check=False)
            self.assertNotEqual(result.returncode, 0)
            self.assertIn(b"private campaign manifest is required", result.stderr)
            self.assertFalse(output.exists())

if __name__ == "__main__":
    unittest.main()
