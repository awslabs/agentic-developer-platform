"""Keep baseline provider observations distinct from complete S01 qualification."""

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from contextlib import redirect_stdout
from pathlib import Path
from unittest.mock import patch

from modules.insights.tests.devlake_poc import test_closure_campaign, test_s07


ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"


class ProviderFixtureSourceTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import provider_fixture_source
        import source_reader
        import verify_campaign

        self.source = provider_fixture_source
        self.reader = source_reader
        self.verify = verify_campaign
        self.provider = test_s07.ProviderProfileSourceTests()
        self.provider.setUp()
        self.addCleanup(self.provider.doCleanups)
        self.config, self.responses, self.connections, self.board = self.provider.shared_jira_fixture()
        self.closure = test_closure_campaign.ClosureReceiptTests()
        self.closure.setUp()
        self.addCleanup(self.closure.doCleanups)
        self.manifest = self.closure.manifest
        self.plan = self.closure.plan
        self.row = next(row for row in self.plan["criteria"] if row["criterion_id"] == "S01-AC-02")
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(MAPPING.read_bytes()).hexdigest()
        self.calls = []

    def read(self, url, authorization, hosts):
        self.calls.append(url)
        return copy.deepcopy(self.responses[url]), "f" * 64

    def observe(self):
        return self.source.observe(self.manifest, self.plan, self.config, read=self.read)

    def install_artifact(self, receipt):
        reference = self.manifest["criteria"]["S01-AC-02"]
        raw = json.dumps(receipt, sort_keys=True).encode()
        reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.closure.by_artifact[reference["ref"]] = raw
        self.closure.bindings["S01-AC-02"] = {
            "workflow": ".github/workflows/devlake-poc-provider-fixture-source.yml",
            "job": "observe", "artifact": "devlake-s01-ac02-{run_id}-{run_attempt}",
            "dispatch_revision": "c" * 40,
        }

    def request(self, path):
        reference = self.manifest["criteria"]["S01-AC-02"]["ref"]
        prefix = "repos/aws-e/adp/actions/"
        if path == prefix + "artifacts/" + reference + "/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("observation.json", self.closure.by_artifact[reference])
            return archive.getvalue()
        if path == prefix + "artifacts/" + reference:
            document = {"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                        "name": "devlake-s01-ac02-903-1"}
        elif path == prefix + "runs/903":
            document = {"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                        "event": "workflow_dispatch", "conclusion": "success",
                        "path": ".github/workflows/devlake-poc-provider-fixture-source.yml"}
        elif path == prefix + "runs/903/attempts/1/jobs?per_page=100":
            document = {"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                     "run_id": 903, "runner_name": "controlled-runner"}]}
        else:
            return self.closure.github(path)
        return json.dumps(document).encode()

    def test_baseline_native_reads_do_not_earn_complete_criterion_acceptance(self):
        receipt = self.observe()
        self.source.validate_receipt(receipt, self.row, self.manifest)
        self.assertEqual((receipt["criterion_id"], receipt["scenario_id"], receipt["outcome"]),
                         ("S01-AC-02", "SCN-02", "not-run"))
        self.assertEqual(self.calls.count(self.board), 2)
        self.assertEqual(self.calls.count(self.config["gateway"]["profile_url"]), 2)
        self.assertEqual(self.calls.count(self.config["gateway"]["bindings_url"]), 2)
        for value in ("private", "jira-connection", "jira.invalid", "PLAN"):
            self.assertNotIn(value, json.dumps(receipt))
        self.assertNotIn("status", receipt)
        self.install_artifact(receipt)
        reader = self.reader.approved_reader(self.manifest, self.plan, self.closure.bindings,
                                              self.request, phase="closure")
        result = self.verify.closure_document(self.manifest, self.plan, reader)
        self.assertEqual(result["criteria"]["S01-AC-02"]["outcome"], "not-run")
        self.assertEqual((result["status"], result["required_not_run"]), ("incomplete", 49))
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = self.reader.approved_reader(self.manifest, self.plan, bindings, self.request)
        pilot = self.verify.pilot_document(self.manifest, self.plan, reader)
        self.assertEqual(pilot["criteria"]["S01-AC-02"]["outcome"], "not-run")
        self.assertEqual(pilot["required_not_run"], 46)

    def test_missing_foreign_changed_and_revoked_sources_fail_without_receipt(self):
        original = copy.deepcopy(self.responses)
        for change in (
            lambda: self.responses[self.connections].update(connections=[]),
            lambda: self.responses[self.board]["data"]["values"][0]["location"].update(projectId=8),
            lambda: self.responses[self.config["gateway"]["bindings_url"]]["items"][1].update(status="revoked"),
        ):
            self.responses = copy.deepcopy(original)
            change()
            with self.assertRaises(ValueError):
                self.observe()
        self.responses = original
        count = 0

        def changing(url, authorization, hosts):
            nonlocal count
            result = self.read(url, authorization, hosts)
            if url == self.config["gateway"]["profile_url"]:
                count += 1
                if count == 2:
                    result[0]["revision"] += 1
            return result

        with self.assertRaisesRegex(ValueError, "changed during"):
            self.source.observe(self.manifest, self.plan, self.config, read=changing)

    def test_consumer_rejects_changed_proof_pins_missing_coverage_and_pass_claims(self):
        original = self.observe()
        for change in (
            lambda receipt: receipt.update(outcome="pass"),
            lambda receipt: receipt.update(observer="unrelated-observer"),
            lambda receipt: receipt["observations"]["provider_profile"].update(run_id="999"),
            lambda receipt: receipt["observations"]["provider_profile"].update(definition_revision="d" * 40),
            lambda receipt: receipt["observations"]["provider_profile"]["observations"]["github"].update(response_sha256=""),
            lambda receipt: receipt["observations"].update(missing_live_proof=[]),
            lambda receipt: receipt["observations"]["provider_profile"]["observations"].pop("jira"),
        ):
            receipt = copy.deepcopy(original)
            change(receipt)
            self.install_artifact(receipt)
            reader = self.reader.approved_reader(self.manifest, self.plan, self.closure.bindings,
                                                  self.request, phase="closure")
            with self.assertRaises(ValueError):
                self.verify.closure_document(self.manifest, self.plan, reader)

    def test_observation_requires_its_protected_workflow_even_with_valid_digest(self):
        self.install_artifact(self.observe())
        reference = self.manifest["criteria"]["S01-AC-02"]["ref"]
        self.closure.bindings["S01-AC-02"]["workflow"] = ".github/workflows/devlake-poc-infrastructure-source.yml"
        reader = self.reader.approved_reader(self.manifest, self.plan, self.closure.bindings,
                                              self.closure.github, phase="closure")
        with self.assertRaisesRegex(ValueError, "protected.*source workflow"):
            reader(reference)

    def test_inventory_does_not_count_baseline_fixture_readback_as_complete_coverage(self):
        import criterion_inventory

        inventory = criterion_inventory.inventory(self.plan, self.manifest["source_revision"], "f" * 64)
        row = next(row for row in inventory["criteria"] if row["criterion_id"] == "S01-AC-02")
        self.assertEqual(row["partial_live_contract"], criterion_inventory.S01_PARTIAL_PROVIDER_CONTRACT)
        self.assertIn("S01-AC-02", inventory["missing_pilot"])
        self.assertIn("S01-AC-02", inventory["missing_closure"])
        self.assertIsNone(row["independent_live_oracle"])

    def test_partial_provider_files_require_matching_immutable_source_bytes(self):
        import criterion_inventory

        changed = None

        def pinned_fixture(command, **kwargs):
            if command == ["git", "rev-parse", "HEAD"]:
                raw = b"a" * 40 + b"\n"
            else:
                self.assertEqual(command[:2], ["git", "show"])
                path = command[2].removeprefix("HEAD:")
                raw = b"changed" if path == changed else (ROOT / path).read_bytes()
            return subprocess.CompletedProcess(command, 0, stdout=raw)

        report = criterion_inventory.pinned_inventory(run=pinned_fixture)
        self.assertEqual((report["pilot_criterion_count"], report["closure_criterion_count"]), (46, 49))
        self.assertIn("S01-AC-02", report["missing_pilot"])
        for changed in criterion_inventory.S01_PARTIAL_PROVIDER_CONTRACT.values():
            with self.subTest(path=changed), self.assertRaisesRegex(ValueError, "source differs from pinned checkout"):
                criterion_inventory.pinned_inventory(run=pinned_fixture)

    def test_source_cli_refuses_unpinned_mapping_or_public_config_before_native_reads(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest, config, output = (root / name for name in ("manifest.json", "config.json", "observation.json"))
            manifest.write_text(json.dumps(self.manifest))
            config.write_text(json.dumps(self.config))
            manifest.chmod(0o600)
            config.chmod(0o600)
            command = ["--manifest", str(manifest), "--config", str(config), "--output", str(output)]
            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "aws-e/adp",
                                         "SOURCE_REVISION": self.manifest["source_revision"]}), \
                    patch.object(self.source.subprocess, "check_output", side_effect=[
                        self.manifest["source_revision"] + "\n", b"changed mapping"]), \
                    patch.object(self.source.provider_profile_source, "read_json") as read:
                with self.assertRaisesRegex(ValueError, "mapping differs"):
                    self.source.main(command)
                config.chmod(0o644)
                with self.assertRaisesRegex(ValueError, "private"):
                    self.source.main(command)
                read.assert_not_called()
            self.assertFalse(output.exists())

    def test_source_workflow_pins_reviewed_code_and_keeps_private_inputs_out_of_artifacts(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-provider-fixture-source.yml").read_text()
        self.assertIn("environment: adp-devlake-campaign", workflow)
        self.assertIn("ref: ${{ inputs.source_revision }}", workflow)
        self.assertIn("persist-credentials: false", workflow)
        self.assertLess(workflow.index("git merge-base --is-ancestor"), workflow.index("provider_fixture_source.py"))
        self.assertIn('[[ "$SOURCE_REVISION" =~ ^[a-f0-9]{40}$ ]]', workflow)
        upload = workflow.split("- uses: actions/upload-artifact@v4", 1)[1].split("- if: always()", 1)[0]
        self.assertIn("path: ${{ runner.temp }}/observation.json", upload)
        self.assertNotIn("config.json", upload)
        self.assertIn('rm -f "$RUNNER_TEMP/provider-fixture-config.json"', workflow)

    def test_source_cli_and_real_closure_cli_keep_partial_coverage_explicit(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest_path, config_path, output = (root / name for name in
                                                  ("manifest.json", "config.json", "observation.json"))
            for path, value in ((manifest_path, self.manifest), (config_path, self.config)):
                path.write_text(json.dumps(value))
                path.chmod(0o600)

            def git(command, **kwargs):
                if command == ["git", "rev-parse", "HEAD"]:
                    return self.manifest["source_revision"] + "\n"
                self.assertEqual(command, ["git", "show", "HEAD:" + str(MAPPING.relative_to(ROOT))])
                return MAPPING.read_bytes()

            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "aws-e/adp",
                                         "SOURCE_REVISION": self.manifest["source_revision"]}), \
                    patch.object(self.source.subprocess, "check_output", side_effect=git), \
                    patch.object(self.source.provider_profile_source, "read_json", side_effect=self.read):
                self.source.main(["--manifest", str(manifest_path), "--config", str(config_path),
                                  "--output", str(output)])
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            self.install_artifact(json.loads(output.read_bytes()))
            manifest_path.write_text(json.dumps(self.manifest))
            result_path = root / "closure.json"
            original = self.reader.approved_reader

            def controlled(manifest, plan, bindings, *, phase):
                return original(manifest, plan, bindings, self.request, phase=phase)

            with patch.dict(os.environ, {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "f" * 40,
                                         "ADP_DEVLAKE_WORKFLOW_SHA": "f" * 40,
                                         "adp_source_revision": self.manifest["source_revision"],
                                         "adp_definition_revision": self.manifest["definition_revision"],
                                         "GITHUB_RUN_ID": "300", "GITHUB_RUN_ATTEMPT": "1",
                                         "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.closure.bindings),
                                         "ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(self.closure.manifest.get("provider_selection", {}))}), \
                    patch.object(self.reader, "approved_reader", side_effect=controlled), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(self.verify.main(["--phase", "closure", "--manifest", str(manifest_path),
                                                  "--plan", str(MAPPING), "--output", str(result_path)]), 2)
            result = json.loads(result_path.read_bytes())
            self.assertEqual((result["status"], result["required_not_run"]), ("incomplete", 49))


if __name__ == "__main__":
    unittest.main()
