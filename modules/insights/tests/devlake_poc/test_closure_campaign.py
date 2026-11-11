"""Controlled transport and CLI contracts for closure receipt publication."""

import hashlib
import copy
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

from modules.insights.tests.devlake_poc import test_s07

SOURCE = test_s07.SOURCE
VERIFY = test_s07.VERIFY


class ClosureAggregationTests(unittest.TestCase):
    def setUp(self):
        self.plan = json.loads((SOURCE.parents[4] /
            "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_text())
        self.results = {row["criterion_id"]: {"outcome": "pass"} for row in self.plan["criteria"]}
        self.pilot_digest = "a" * 64

    def test_unit_aggregation_accepts_only_complete_verified_inputs(self):
        self.assertEqual(VERIFY._closure_status(self.results, self.plan, self.pilot_digest, "pass"),
                         ("pass", []))
        for pilot, native, missing in ((None, "pass", "accepted-pilot-verdict"),
                                       (self.pilot_digest, None, "protected-final-machine-verdict"),
                                       (self.pilot_digest, "incomplete", "protected-final-machine-verdict")):
            with self.subTest(pilot=pilot, native=native):
                self.assertEqual(VERIFY._closure_status(self.results, self.plan, pilot, native),
                                 ("incomplete", [missing]))

    def test_each_failed_criterion_and_native_failure_prevents_aggregation(self):
        for criterion in self.results:
            with self.subTest(criterion=criterion):
                changed = {**self.results, criterion: {"outcome": "fail"}}
                self.assertEqual(VERIFY._closure_status(changed, self.plan, self.pilot_digest, "pass"),
                                 ("fail", []))
        self.assertEqual(VERIFY._closure_status(self.results, self.plan, self.pilot_digest, "fail"),
                         ("fail", []))

    def test_each_skipped_or_not_run_criterion_prevents_aggregation(self):
        for criterion in self.results:
            for outcome in ("skipped", "not-run"):
                with self.subTest(criterion=criterion, outcome=outcome):
                    changed = {**self.results, criterion: {"outcome": outcome}}
                    missing = (["full-s08-cleanup"] if criterion == "S08-AC-03" else [])
                    self.assertEqual(VERIFY._closure_status(changed, self.plan, self.pilot_digest, "pass"),
                                     ("incomplete", missing + ["required-criterion-results"]))

    def test_aggregation_rejects_changed_inventory_or_invalid_predicates(self):
        for results in ({}, {**self.results, "extra": {"outcome": "pass"}},
                        {**self.results, "S08-AC-03": {"outcome": "unknown"}}):
            with self.subTest(results=results):
                with self.assertRaisesRegex(ValueError, "exact verified result inventory"):
                    VERIFY._closure_status(results, self.plan, self.pilot_digest, "pass")
        for pilot, native in (("bad-digest", "pass"), (self.pilot_digest, "unknown")):
            with self.assertRaisesRegex(ValueError, "exact verified result inventory"):
                VERIFY._closure_status(self.results, self.plan, pilot, native)


class ClosureWorkflowTests(unittest.TestCase):
    def test_closure_authority_precedes_evaluation_without_waiting_for_verdict(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        authority, receipt = workflow.split("  closure-authority:\n", 1)[1].split("  closure-receipt:\n", 1)
        self.assertTrue(receipt.startswith("    needs: closure-authority\n"))
        self.assertNotIn("needs:", authority)
        self.assertNotIn("needs:", workflow.split("  probe:\n", 1)[1].split("  billing-reconciliation:\n", 1)[0])
        self.assertIn("environment: adp-devlake-campaign", authority)
        self.assertIn("environment: adp-devlake-campaign", receipt)
        self.assertIn("permissions:\n      contents: read\n      id-token: write\n", authority)
        self.assertIn("inputs.phase == 'closure'", authority)
        self.assertEqual(authority.count("uses: actions/upload-artifact@v4"), 1)
        self.assertIn("path: ${{ runner.temp }}/observation.json", authority)
        self.assertIn("name: devlake-closure-authority-${{ github.run_id }}-${{ github.run_attempt }}", authority)
        self.assertNotIn("path: ${{ runner.temp }}/authority.json", authority)
        evaluation = receipt.split("id: evaluate\n", 1)[1].split("- name: Seal closure receipt", 1)[0]
        self.assertIn('--authority-config "$RUNNER_TEMP/closure-authority-config.json"', evaluation)
        self.assertIn('native_args=(--native-config "$RUNNER_TEMP/closure-native-config.json")', evaluation)
        self.assertIn('"${native_args[@]}"', evaluation)
        self.assertIn('CLOSURE_NATIVE_CONFIG: ${{ secrets.ADP_DEVLAKE_CLOSURE_NATIVE_CONFIG }}', receipt)
        self.assertIn('      issues: read\n', receipt)
        self.assertNotIn('path: ${{ runner.temp }}/closure-native-config.json', receipt)

    def test_scheduled_cleanup_does_not_wait_for_pending_closure(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        self.assertIn("group: insights-poc-finalize-${{ inputs.phase == 'closure' && 'closure' || 'artifact' }}", workflow)
        self.assertIn("if: github.event_name == 'workflow_dispatch' && inputs.phase == 'closure'", workflow)
        self.assertIn("if: inputs.action != 'closure' && inputs.phase != 'closure'", workflow)
        block = workflow.split("- name: Verify selected finalizer identity and protected artifact ledger", 1)[1]
        script = textwrap.dedent(block.split("run: |", 1)[1].split("  billing-reconciliation:", 1)[0])
        with tempfile.TemporaryDirectory() as directory:
            command = 'python3() { printf "%s\n" "$*" >> "$RUNNER_TEMP/calls"; }; ' + script
            for campaign_id, revision, config, completion, expected in (
                    ("", "", "", "", "finalize.py --mode scheduled"),
                    ("pilot-case", "b" * 40, '{"bucket":"test"}', "", "campaign_cleanup.py"),
                    ("pilot-case", "b" * 40, '{"bucket":"test"}', "true", "campaign_cleanup.py"),
                    ("pilot-case", "", '{"bucket":"test"}', "true", None),
                    ("", "b" * 40, '{"bucket":"test"}', "", None)):
                calls = Path(directory) / "calls"
                calls.unlink(missing_ok=True)
                result = subprocess.run(["bash", "-c", command], capture_output=True, text=True,
                                        env={**os.environ, "RUNNER_TEMP": directory, "EVENT": "schedule",
                                             "ADP_DEVLAKE_CAMPAIGN_ID": campaign_id,
                                             "ADP_DEVLAKE_CAMPAIGN_REVISION": revision,
                                             "ADP_DEVLAKE_NORMAL_COMPLETION": completion,
                                             "ADP_DEVLAKE_STORE_CONFIG": config}, check=False)
                self.assertEqual(result.returncode == 0, expected is not None, result.stderr)
                if expected is not None:
                    self.assertIn(expected, calls.read_text())
                    self.assertEqual("--plan " in calls.read_text(), completion == "true")
                else:
                    self.assertFalse(calls.exists())

    def test_workflow_seals_only_completed_verification_from_this_run(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        block = workflow.split("- name: Evaluate pinned closure observations without claiming acceptance", 1)[1]
        script = textwrap.dedent(block.split("run: |", 1)[1].split("- name: Seal closure receipt", 1)[0])
        with tempfile.TemporaryDirectory() as directory:
            receipt = Path(directory) / "closure-receipt.json"
            receipt.write_text("stale")
            for code, exists, produced, expected in ((1, True, False, False), (2, True, False, False),
                                                     (2, False, False, False), (2, False, True, True),
                                                     (0, False, True, True), (0, False, False, False),
                                                     (1, False, True, False), (3, False, True, True),
                                                     (3, False, False, False), (3, True, False, False)):
                outputs = Path(directory) / "outputs"
                outputs.unlink(missing_ok=True)
                if exists:
                    receipt.write_text("stale")
                else:
                    receipt.unlink(missing_ok=True)
                result = subprocess.run(
                    ["bash", "-e", "-c", 'python3() { if [ "$PRODUCE" = 1 ]; then '
                     'echo incomplete > "$RUNNER_TEMP/closure-receipt.json"; fi; '
                     'return "$RESULT_CODE"; }; ' + script],
                    env={**os.environ, "RUNNER_TEMP": directory,
                         "CLOSURE_AUTHORITY_CONFIG": '{"controlled":"authority"}',
                         "RESULT_CODE": str(code), "PRODUCE": str(int(produced)),
                         "GITHUB_OUTPUT": str(outputs)},
                    capture_output=True, text=True, check=False,
                )
                self.assertEqual(result.returncode == 0, expected, (code, exists, produced, result.stderr))
                if expected:
                    self.assertEqual(outputs.read_text(), "outcome=" + {0: "pass", 2: "incomplete", 3: "fail"}[code] + "\n")
                else:
                    self.assertFalse(outputs.exists())

    def test_qualified_and_incomplete_jobs_publish_distinct_contracts(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        incomplete, qualified = workflow.split("  closure-verify:\n", 1)[1].split("  finalize:\n", 1)
        self.assertIn("if: needs.closure-receipt.outputs.outcome == 'incomplete'", incomplete)
        self.assertIn("|| needs.closure-receipt.outputs.outcome == 'fail'", incomplete)
        self.assertIn("run: exit 1", incomplete)
        self.assertNotIn("path: ${{ runner.temp }}/summary.json", incomplete)
        self.assertIn("if: needs.closure-receipt.outputs.outcome == 'pass'", qualified)
        self.assertIn("environment: adp-devlake-campaign", qualified)
        self.assertIn("--expected-sha256 \"$EXPECTED_RECEIPT_SHA256\"", qualified)
        self.assertIn("--qualified", qualified)
        self.assertIn("name: devlake-closure-${{ github.run_id }}-${{ github.run_attempt }}", qualified)
        self.assertIn("path: ${{ runner.temp }}/summary.json", qualified)
        self.assertLess(qualified.index("checkpoint_store.py restore-final"), qualified.index("closure_receipt.py verify"))
        self.assertLess(qualified.index("closure_receipt.py verify"), qualified.index("actions/upload-artifact"))


class PrivateStore:
    def __init__(self):
        self.config = {"bucket": "private", "bucket_owner": "000000000001", "kms_key_id": "test-key"}
        self.objects = {}
        self.client = self
        self.index_digest = "a" * 64
        self.lose_ack = False

    def _key(self, campaign_id, revision, stage):
        return f"{campaign_id}/{revision}/{stage}"

    def _read(self, campaign_id, revision, stage):
        return self.objects[self._key(campaign_id, revision, stage)]

    def verify_final_index(self, root, campaign_id, revision):
        return self.index_digest

    def put_object(self, *, Key, Body, IfNoneMatch, ServerSideEncryption, SSEKMSKeyId, **kwargs):
        if Key in self.objects:
            raise ValueError("immutable object already exists")
        if (IfNoneMatch, ServerSideEncryption, SSEKMSKeyId) != ("*", "aws:kms", "test-key"):
            raise ValueError("private KMS publication required")
        self.objects[Key] = Body
        if self.lose_ack:
            raise OSError("acknowledgement lost")


class ClosureReceiptTests(unittest.TestCase):
    def setUp(self):
        test_s07.PilotEvidenceTests.setUp(self)
        sys.path.insert(0, str(SOURCE.parent))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE.parent)))
        import source_reader

        self.reader_module = source_reader
        self.manifest.update(run_id="300", run_attempt="1")
        self.manifest["pilot"] = {**self.pins, "dispatch_revision": "c" * 40}
        self.manifest["s08"] = {**self.pins, "run_id": "301", "run_attempt": "1",
                                "definition_revision": "d" * 40, "dispatch_revision": "d" * 40}
        self.manifest["criteria"] = {}
        self.bindings = {}
        self.by_artifact = {}
        for index, row in enumerate(self.plan["criteria"], start=1000):
            criterion_id = row["criterion_id"]
            artifact_id = str(index)
            receipt = {**self.pins, "run_id": "300", "run_attempt": "1",
                       "criterion_id": criterion_id, "scenario_id": row["scenario_id"],
                       "outcome": "not-run", "observer": "controlled-test-reader",
                       "evidence_ref": "private-test-observation",
                       "observations": {"measurement": "not-run"}}
            if criterion_id == "S09-AC-01":
                receipt.update(observer="controlled-scenario-runner",
                               evidence_ref=row["scenario_reference"],
                               observations={"scenario_execution": {
                                   "scope": "offline-contract", "selector": row["scenario_reference"],
                                   "status": "pass"}})
            raw = json.dumps(receipt, sort_keys=True).encode()
            self.by_artifact[artifact_id] = raw
            self.manifest["criteria"][criterion_id] = {
                "ref": artifact_id, "sha256": VERIFY.hashlib.sha256(raw).hexdigest()}
            self.bindings[criterion_id] = self.binding(f"controlled-{criterion_id}-{{run_id}}-{{run_attempt}}")
            if criterion_id == "S09-AC-01":
                self.bindings[criterion_id] = {
                    **self.binding("devlake-offline-S09-AC-01-{run_id}-{run_attempt}"),
                    "workflow": ".github/workflows/devlake-poc-scenario-source.yml"}
        cleanup = {"scope": "live-source-measurement", "phase": "finalized",
                   "source_revision": self.pins["source_revision"], "observed_at": "2026-11-02T00:00:00+00:00",
                   "observations": {"cleanup": {"scope": "registered-artifacts-only",
                                                "states": {"api": "absent"}, "pilot_id": "pilot-fixture",
                                                "account_id": "000000000001", "region": "us-east-1"}}}
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"] = {
            "ref": "4999", "sha256": VERIFY.hashlib.sha256(raw).hexdigest()}
        self.bindings["delivery_cleanup"] = self.binding(
            "devlake-infrastructure-finalized-{run_id}-{run_attempt}")
        self.bindings["native"] = self.binding("controlled-native-{run_id}-{run_attempt}")
        self.bindings["providers"] = {
            **self.binding("devlake-provider-profile-{run_id}-{run_attempt}"),
            "workflow": ".github/workflows/devlake-poc-provider-profile.yml"}

    def binding(self, artifact):
        return {"workflow": ".github/workflows/devlake-poc-infrastructure-source.yml",
                "job": "observe", "artifact": artifact, "dispatch_revision": "c" * 40}

    def github(self, path):
        prefix = "repos/aws-e/adp/actions/"
        self.assertTrue(path.startswith(prefix))
        part = path.removeprefix(prefix)
        if part.startswith("artifacts/"):
            artifact_id = part.split("/")[1]
            if part.endswith("/zip"):
                archive = io.BytesIO()
                with zipfile.ZipFile(archive, "w") as bundle:
                    bundle.writestr("observation.json", self.by_artifact[artifact_id])
                return archive.getvalue()
            criterion_id = next((key for key, value in self.manifest["criteria"].items()
                                 if value["ref"] == artifact_id), "delivery_cleanup")
            binding = self.bindings[criterion_id]
            run_id = 902 if criterion_id == "S09-AC-01" else 901
            document = {"workflow_run": {"id": run_id, "head_sha": "c" * 40}, "expired": False,
                        "name": binding["artifact"].format(run_id=run_id, run_attempt=1)}
        elif part in ("runs/901", "runs/902"):
            run_id = int(part.split("/")[1])
            workflow = ("devlake-poc-scenario-source.yml" if run_id == 902 else
                        "devlake-poc-infrastructure-source.yml")
            document = {"id": run_id, "run_attempt": 1, "head_sha": "c" * 40,
                        "conclusion": "success", "event": "workflow_dispatch",
                        "path": f".github/workflows/{workflow}@refs/heads/main"}
        elif part in ("runs/901/attempts/1/jobs?per_page=100",
                      "runs/902/attempts/1/jobs?per_page=100"):
            run_id = int(part.split("/")[1])
            document = {"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                   "run_id": run_id, "runner_name": "controlled-runner"}]}
        else:
            self.fail(f"unexpected controlled source route: {part}")
        return json.dumps(document).encode()

    def reader(self):
        return self.reader_module.approved_reader(
            self.manifest, self.plan, self.bindings, self.github, phase="closure")

    def pilot_artifact(self):
        from provider_evidence import selection_digest

        selected = self.manifest["pilot"]
        selection, _ = test_s07.provider_fixture(selected["source_revision"], selected["run_id"],
                                                  selected["run_attempt"])
        selected["provider_selection"] = selection
        summary = {**selected, "gateway_revision": selected["source_revision"],
                   "scope": "live-evidence-evaluation", "phase": "pilot", "status": "pass",
                   "independent_verification": "confirmed", "required_passed": 46,
                   "provider_evidence_verified": True,
                   "provider_revisions_digest": selection_digest(selection, selected["source_revision"]),
                   "required_failed": 0, "required_skipped": 0, "required_not_run": 0,
                   "criteria": {row["criterion_id"]: {"outcome": "pass"}
                                for row in self.plan["criteria"] if row["story"] != "S08"},
                   "human_interventions": 0, "unresolved_operations": [],
                   "authority_snapshot_valid": True, "requirements_snapshot_matches": True,
                   "live_profile_contract_verified": True,
                   "recovery_scenario": {"scenario_id": "SCN-02", "outcome": "pass"},
                   "unattended": {"resume_qualified": True, "repair_qualified": True}}
        self.bindings["pilot"] = {"workflow": ".github/workflows/devlake-poc-qualify.yml",
                                  "job": "qualify", "artifact": "devlake-pilot-{run_id}-{run_attempt}",
                                  "dispatch_revision": selected["dispatch_revision"]}
        self.pin_pilot_artifact(summary)
        return summary

    def pin_pilot_artifact(self, summary):
        self.by_artifact["5000"] = json.dumps(summary, sort_keys=True).encode()
        self.manifest["pilot_receipt"] = {
            "ref": "5000", "sha256": hashlib.sha256(self.by_artifact["5000"]).hexdigest()}

    def pilot_transport(self, path):
        selected = self.manifest["pilot"]
        prefix = "repos/aws-e/adp/actions/"
        run_id = int(selected["run_id"])
        attempt = int(selected["run_attempt"])
        if path == prefix + "artifacts/5000":
            document = {"id": 5000, "expired": False,
                        "name": f"devlake-pilot-{run_id}-{attempt}",
                        "workflow_run": {"id": run_id, "head_sha": selected["dispatch_revision"]}}
        elif path == prefix + f"runs/{run_id}":
            document = {"id": run_id, "head_sha": selected["dispatch_revision"],
                        "run_attempt": attempt, "conclusion": "success", "event": "workflow_dispatch",
                        "path": ".github/workflows/devlake-poc-qualify.yml@refs/heads/main"}
        elif path == prefix + f"runs/{run_id}/attempts/{attempt}/jobs?per_page=100":
            document = {"total_count": 1, "jobs": [{"name": "qualify", "run_id": run_id,
                                                   "conclusion": "success", "runner_name": "controlled-runner"}]}
        elif path == prefix + "artifacts/5000/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("summary.json", self.by_artifact["5000"])
            return archive.getvalue()
        else:
            return self.github(path)
        return json.dumps(document).encode()

    def test_normal_completion_requires_sealed_provider_selection_at_source_entry(self):
        self.pilot_artifact()
        pilot = self.manifest["pilot"]

        def transport(path):
            if path == f"repos/aws-e/adp/actions/runs/{pilot['run_id']}/artifacts?per_page=100":
                return json.dumps({"total_count": 1, "artifacts": [{"id": 5000, "name":
                    f"devlake-pilot-{pilot['run_id']}-{pilot['run_attempt']}", "expired": False}]}).encode()
            return self.pilot_transport(path)

        result = self.reader_module.completed_pilot(pilot, self.plan, "300", transport)
        self.assertEqual(result["artifact_id"], "5000")
        self.assertEqual(result["sha256"], self.manifest["pilot_receipt"]["sha256"])
        for changed in ({"provider_selection": None},
                        {"provider_selection": {**pilot["provider_selection"], "source_revision": "0" * 40}}):
            with self.subTest(changed=changed), self.assertRaises(ValueError):
                self.reader_module.completed_pilot({**pilot, **changed}, self.plan, "300", transport)

    def test_closure_reads_the_pinned_native_pilot_without_qualifying_missing_rows(self):
        self.pilot_artifact()
        reader = self.reader_module.approved_reader(
            self.manifest, self.plan, self.bindings, self.pilot_transport, phase="closure")
        receipt = VERIFY.closure_document(self.manifest, self.plan, reader)
        self.assertNotIn("accepted-pilot-verdict", receipt["missing_live_proof"])
        self.assertEqual(receipt["pilot_receipt_sha256"], self.manifest["pilot_receipt"]["sha256"])
        self.assertEqual((receipt["status"], receipt["required_not_run"]), ("incomplete", 49))
        self.assertIn("full-s08-cleanup", receipt["missing_live_proof"])
        self.assertIn("protected-final-machine-verdict", receipt["missing_live_proof"])

    def test_closure_refuses_changed_or_unqualified_native_pilot_artifacts(self):
        summary = self.pilot_artifact()
        for changed in ({"status": "fail"}, {"required_not_run": 1},
                        {"run_attempt": "9"}, {"source_revision": "e" * 40},
                        {"dispatch_revision": "e" * 40}, {"definition_revision": "e" * 40},
                        {"component_digests": {**summary["component_digests"], "gateway": "0" * 64}}):
            with self.subTest(changed=changed):
                self.pin_pilot_artifact({**summary, **changed})
                reader = self.reader_module.approved_reader(
                    self.manifest, self.plan, self.bindings, self.pilot_transport, phase="closure")
                with self.assertRaises(ValueError):
                    VERIFY.closure_document(self.manifest, self.plan, reader)
        self.pin_pilot_artifact(summary)
        self.manifest["pilot_receipt"]["sha256"] = "0" * 64
        reader = self.reader_module.approved_reader(
            self.manifest, self.plan, self.bindings, self.pilot_transport, phase="closure")
        with self.assertRaisesRegex(ValueError, "digest"):
            VERIFY.closure_document(self.manifest, self.plan, reader)

    def test_pilot_predecessor_reader_rejects_foreign_failed_and_aliased_workflows(self):
        self.pilot_artifact()
        prefix = "repos/aws-e/adp/actions/"
        selected = self.manifest["pilot"]
        for route, changed in (
                ("artifacts/5000", {"expired": True}),
                ("artifacts/5000", {"id": 5001}),
                ("artifacts/5000", {"workflow_run": {"id": 300, "head_sha": "c" * 40}}),
                (f"runs/{selected['run_id']}", {"run_attempt": 9}),
                (f"runs/{selected['run_id']}", {"conclusion": "failure"}),
                (f"runs/{selected['run_id']}", {"path": ".github/workflows/other.yml"}),
                (f"runs/{selected['run_id']}/attempts/{selected['run_attempt']}/jobs?per_page=100",
                 {"total_count": 1, "jobs": [{"name": "qualify", "run_id": int(selected["run_id"]),
                                               "conclusion": "skipped", "runner_name": "controlled-runner"}]})):
            def transport(path):
                raw = self.pilot_transport(path)
                return json.dumps({**json.loads(raw), **changed}).encode() if path == prefix + route else raw

            with self.subTest(route=route, changed=changed):
                reader = self.reader_module.approved_reader(
                    self.manifest, self.plan, self.bindings, transport, phase="closure")
                with self.assertRaises(ValueError):
                    reader("5000")
        self.manifest["criteria"]["S01-AC-01"] = self.manifest["pilot_receipt"]
        reader = self.reader_module.approved_reader(
            self.manifest, self.plan, self.bindings, self.pilot_transport, phase="closure")
        with self.assertRaisesRegex(ValueError, "ambiguous"):
            reader("5000")
        self.bindings["pilot"]["job"] = "contracts"
        with self.assertRaisesRegex(ValueError, "qualification workflow"):
            self.reader_module.approved_reader(
                self.manifest, self.plan, self.bindings, self.pilot_transport, phase="closure")

    def test_real_closure_cli_persists_pilot_readback_without_claiming_closure(self):
        import authority_readback
        import closure_receipt

        self.pilot_artifact()
        original_reader = self.reader_module.approved_reader

        def reader(manifest, plan, bindings, *, phase):
            return original_reader(manifest, plan, bindings, self.pilot_transport, phase=phase)

        selected = {**VERIFY._pilot_pins(self.manifest), "dispatch_revision": "f" * 40}
        config, environment, observe = self.closure_authority(selected)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            manifest_path = root / "closure-manifest.json"
            manifest_path.write_text(json.dumps(self.manifest))
            mapping = root / "mapping.json"
            mapping.write_text(json.dumps(self.plan))
            output = root / "receipt.json"
            authority_config = root / "authority.json"
            authority_config.write_text(json.dumps(config))
            authority_config.chmod(0o600)
            arguments = ["--phase", "closure", "--manifest", str(manifest_path),
                         "--plan", str(mapping), "--output", str(output),
                         "--authority-config", str(authority_config)]
            with patch.dict(os.environ, environment), \
                    patch.object(authority_readback, "observe", side_effect=observe), \
                    patch.object(self.reader_module, "approved_reader", side_effect=reader), \
                    redirect_stdout(io.StringIO()):
                status = VERIFY.main(arguments)
            self.assertEqual(status, 2)
            store = PrivateStore()
            revision = selected["source_revision"]
            closure_receipt.publish(store, root, "pilot-fixture", revision, output)
            restored, _ = closure_receipt.verify(store, root, "pilot-fixture", revision)
            self.assertEqual(restored["pilot_receipt_sha256"], self.manifest["pilot_receipt"]["sha256"])
            self.assertNotIn("accepted-pilot-verdict", restored["missing_live_proof"])
            self.assertEqual((restored["status"], restored["required_not_run"]), ("incomplete", 49))
            self.assertEqual(restored["closure_authority"]["workflow"], "insights-poc-finalize.yml")
            for field, value in selected.items():
                if field != "component_digests":
                    self.assertEqual(restored["closure_authority"][field], value)
            self.assertIn("protected-final-machine-verdict", restored["missing_live_proof"])
            with self.assertRaises(ValueError):
                closure_receipt.publish(store, root, "pilot-fixture", revision, output,
                                         selected=selected, plan=self.plan)
            output.unlink()
            for changed in ({"source_revision": "0" * 40}, {"definition_revision": "1" * 40},
                            {"correlation": "orch:00000000-0000-4000-8000-000000000002"},
                            {"contract_digest": "0" * 64}):
                authority_config.write_text(json.dumps({**config, **changed}))
                with self.subTest(changed=changed), patch.dict(os.environ, environment), \
                        patch.object(authority_readback, "observe", side_effect=observe), \
                        patch.object(self.reader_module, "approved_reader", side_effect=reader):
                    self.assertEqual(VERIFY.main(arguments), 1)
                    self.assertFalse(output.exists())

    def test_rerun_closure_cli_reads_native_requirements_with_isolated_mapping(self):
        import authority_readback
        import closure_native_source
        import closure_receipt
        import native_source
        from modules.insights.tests.devlake_poc.test_closure_native_source import ClosureNativeFixture

        class SnapshotClock(datetime):
            @classmethod
            def now(cls, tz=None):
                return cls(2026, 11, 1, tzinfo=timezone.utc)

        self.pilot_artifact()
        self.manifest["run_attempt"] = "3"
        for reference in self.manifest["criteria"].values():
            observation = json.loads(self.by_artifact[reference["ref"]])
            observation["run_attempt"] = "3"
            raw = json.dumps(observation, sort_keys=True).encode()
            self.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        selected = {**VERIFY._pilot_pins(self.manifest), "dispatch_revision": "f" * 40}
        fixture = ClosureNativeFixture(self.manifest, selected)
        fixture.retain_dispatch_history(3)
        fixture.retain_pilot_history(int(self.manifest["pilot"]["run_attempt"]))
        fixture.pilot_attempts[1]["conclusion"] = "failure"
        config, environment, observe = self.closure_authority(selected)
        original_reader = self.reader_module.approved_reader

        def reader(manifest, plan, bindings, *, phase):
            return original_reader(manifest, plan, bindings, self.pilot_transport, phase=phase)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            manifest_path = root / "manifest.json"
            manifest_path.write_text(json.dumps(self.manifest))
            mapping = root / "mapping.json"
            mapping.write_text(json.dumps(self.plan))
            output = root / "receipt.json"
            authority_config = root / "authority.json"
            authority_config.write_text(json.dumps(config))
            authority_config.chmod(0o600)
            native_config = root / "native.json"
            native_config.write_text(json.dumps(fixture.config))
            native_config.chmod(0o600)
            arguments = ["--phase", "closure", "--manifest", str(manifest_path),
                         "--plan", str(mapping), "--output", str(output),
                         "--native-config", str(native_config), "--authority-config", str(authority_config)]

            def evaluate(arguments=arguments):
                with patch.dict(os.environ, environment), \
                        patch.object(authority_readback, "observe", side_effect=observe), \
                        patch.object(self.reader_module, "approved_reader", side_effect=reader), \
                        patch.object(native_source, "gateway_read", side_effect=fixture.read), \
                        patch.object(self.reader_module, "_github", side_effect=fixture.request), \
                        patch.object(closure_native_source, "datetime", SnapshotClock), \
                        redirect_stdout(io.StringIO()), redirect_stderr(io.StringIO()):
                    return VERIFY.main(arguments)

            intervention = [{"id": "00000000-0000-4000-8000-000000000003", "node_id": None,
                             "kind": "human_instruction", "created_at": "2026-10-31T00:00:00+00:00"}]
            for decisions, conclusion in (([], "success"), (intervention, "success"),
                                          ([], "failure"), (intervention, "failure")):
                fixture.decisions = decisions
                fixture.attempts[1]["conclusion"] = conclusion
                failed = bool(decisions)
                with self.subTest(decisions=len(decisions), conclusion=conclusion):
                    self.assertEqual(evaluate(), 3 if failed else 2)
                    receipt = json.loads(output.read_bytes())
                    self.assertEqual(receipt["closure_native"]["human_decisions"]["decision_count"], len(decisions))
                    self.assertEqual(receipt["closure_native"]["requirements"]["issue_count"], 14)
                    self.assertEqual(receipt["closure_native"]["observed_at"], fixture.moment.isoformat())
                    self.assertEqual(receipt["closure_native"]["dispatch_action_sha256"],
                                     hashlib.sha256(b"native-rerun-action-2").hexdigest())
                    self.assertEqual((receipt["status"], receipt["required_not_run"]),
                                     ("fail" if failed else "incomplete", 49))
                    self.assertEqual(receipt["native_evaluation"]["predicates"]["human_interventions"],
                                     "fail" if decisions else "pass")
                    self.assertEqual(receipt["closure_native"]["operations"]["verified_dispatch_count"], 4)
                    self.assertEqual(receipt["closure_native"]["operations"]["failed_workflow_count"],
                                     1 if conclusion == "success" else 2)
                    self.assertEqual(receipt["native_evaluation"]["predicates"]["operation_readback"], "pass")
                    self.assertEqual(receipt["required_failed"], 0)
                    self.assertIn("full-s08-cleanup", receipt["missing_live_proof"])
                    self.assertNotIn("protected-final-machine-verdict", receipt["missing_live_proof"])
                    self.assertIn("required-criterion-results", receipt["missing_live_proof"])
                    self.assertNotIn("private-reader", output.read_text())
                    self.assertEqual(output.stat().st_mode & 0o777, 0o600)
                    store = PrivateStore()
                    store.lose_ack = True
                    digest = closure_receipt.publish(store, root, "pilot-fixture", selected["source_revision"], output)
                    with tempfile.TemporaryDirectory() as fresh_directory:
                        fresh_root = Path(fresh_directory)
                        self.sealed_pilot(fresh_root)
                        self.assertEqual(closure_receipt.verify(store, fresh_root, "pilot-fixture",
                                                                selected["source_revision"]), (receipt, digest))
                    with self.assertRaises(ValueError):
                        closure_receipt.publish(store, root, "pilot-fixture", selected["source_revision"], output,
                                                selected=selected, plan=self.plan)
                    output.unlink()

            fixture.native_calls.clear()
            self.assertEqual(evaluate(arguments[:-2]), 1)
            self.assertEqual(fixture.native_calls, [])
            self.assertFalse(output.exists())
            for change in ({"correlation": "orch:00000000-0000-4000-8000-000000000004"},
                           {"source_revision": "0" * 40}, {"definition_revision": "0" * 40},
                           {"dispatch_revision": "0" * 40}, {"acceptance_mapping_sha256": "0" * 64}):
                native_config.write_text(json.dumps({**fixture.config, **change}))
                with self.subTest(change=change):
                    self.assertEqual(evaluate(), 1)
                    self.assertFalse(output.exists())
            native_config.write_text(json.dumps(fixture.config))
            fixture.issues[next(iter(fixture.issues))]["body"] += " changed"
            self.assertEqual(evaluate(), 1)
            self.assertFalse(output.exists())

    def sealed_pilot(self, root):
        directory = root / "pilot-fixture"
        directory.mkdir(mode=0o700, exist_ok=True)
        path = directory / "manifest.json"
        path.write_text(json.dumps({"campaign_id": "pilot-fixture", **self.pins}))
        path.chmod(0o600)
        return path

    def test_native_closure_dispatch_admits_only_the_sealed_pilot_and_current_attempt(self):
        import closure_receipt

        store = PrivateStore()
        revision = self.pins["source_revision"]
        selected = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "f" * 40,
                    "ADP_DEVLAKE_WORKFLOW_SHA": "f" * 40,
                    "adp_correlation": "protected-operation",
                    "adp_contract_digest": "d" * 64,
                    "adp_source_revision": revision,
                    "adp_definition_revision": self.pins["definition_revision"],
                    "GITHUB_RUN_ID": "300", "GITHUB_RUN_ATTEMPT": "1"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            campaign = root / "pilot-fixture"
            campaign.mkdir(mode=0o700)
            initial = {**self.pins, "campaign_id": "pilot-fixture"}
            closure = {**self.manifest, "campaign_id": "pilot-fixture"}
            restored = campaign / "manifest.json"
            launch = root / "approved-manifest.json"
            closing = root / "closure-manifest.json"
            for path, document in ((restored, initial), (launch, initial), (closing, closure)):
                path.write_text(json.dumps(document))
                path.chmod(0o600)

            def admission(environment=selected):
                return closure_receipt.admit(store, root, "pilot-fixture", revision,
                                             launch, closing, environment)

            self.assertEqual(admission(), store.index_digest)
            with patch.object(closure_receipt.checkpoint_store, "Store", return_value=store), \
                    patch.dict(os.environ, selected):
                output = io.StringIO()
                with redirect_stdout(output):
                    self.assertEqual(closure_receipt.main([
                        "admit", "--config", str(root / "unused"), "--root", str(root),
                        "--campaign-id", "pilot-fixture", "--revision", revision,
                        "--launch-manifest", str(launch), "--closure-manifest", str(closing)]), 0)
                self.assertEqual(json.loads(output.getvalue()),
                                 {"scope": "closure-dispatch-admitted", "final_index_sha256": store.index_digest})

            for changed in ({"GITHUB_RUN_ATTEMPT": "2"},
                            {"adp_definition_revision": "c" * 40},
                            {"ADP_DEVLAKE_WORKFLOW_SHA": "e" * 40},
                            {"adp_contract_digest": ""}):
                with self.assertRaises(ValueError):
                    admission({**selected, **changed})
            launch.write_text(json.dumps({**initial, "run_attempt": "1"}))
            with self.assertRaisesRegex(ValueError, "sealed campaign"):
                admission()
            launch.write_bytes(restored.read_bytes())
            closing.write_text(json.dumps({**closure, "pilot": {**self.pins, "run_attempt": "1"}}))
            with self.assertRaisesRegex(ValueError, "pilot pins differ"):
                admission()
            closing.write_text(json.dumps(closure))
            for changed in ({"component_digests": {**self.pins["component_digests"], "gateway": "0" * 64}},
                            {"run_id": "123", "run_attempt": "2"}, {"run_id": "300"},
                            {"dispatch_revision": "invalid"}):
                with self.subTest(changed=changed), self.assertRaisesRegex(
                        ValueError, "closure or pilot pins differ"):
                    closing.write_text(json.dumps({**closure, "s08": {**closure["s08"], **changed}}))
                    admission()
            closing.write_text(json.dumps({**closure, "s08": None}))
            with self.assertRaisesRegex(ValueError, "closure or pilot pins differ"):
                admission()
            closing.write_text(json.dumps(closure))
            self.assertEqual(admission(), store.index_digest)

            launch.chmod(0o644)
            with self.assertRaisesRegex(ValueError, "private bounded launch manifest"):
                admission()
            launch.chmod(0o600)
            launch.unlink()
            launch.symlink_to(restored)
            with self.assertRaisesRegex(ValueError, "private launch manifest"):
                admission()
            launch.unlink()
            launch.write_bytes(restored.read_bytes())
            launch.chmod(0o600)
            store.index_digest = None
            with self.assertRaisesRegex(ValueError, "final index is unavailable"):
                admission()

    def test_native_dispatch_uses_phase_without_disabling_cleanup(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        self.assertIn("inputs.phase == 'closure'", workflow)
        self.assertIn("inputs.phase != 'closure'", workflow)
        self.assertIn("run-name: ADP deployment ${{ inputs.adp_correlation }}", workflow)
        self.assertIn("--launch-manifest \"$LAUNCH_MANIFEST\"", workflow)
        self.assertIn("--closure-manifest \"$RUNNER_TEMP/closure-manifest.json\"", workflow)
        for job in ("closure-receipt", "closure-verify", "finalize"):
            block = workflow.split(f"  {job}:\n", 1)[1]
            self.assertIn("CAMPAIGN_REVISION: ${{ vars.ADP_DEVLAKE_CAMPAIGN_REVISION }}", block)
            self.assertIn('--revision "$CAMPAIGN_REVISION"', block)
            self.assertIn('--closure-revision "$adp_source_revision"', block)
        self.assertLess(workflow.index("checkpoint_store.py restore-final"),
                        workflow.index("closure_receipt.py admit"))
        evaluator = workflow.split("  closure-receipt:\n", 1)[1]
        self.assertLess(evaluator.index("closure_receipt.py admit"), evaluator.index("--phase closure"))
        self.assertIn("python3 modules/insights/poc/devlake/finalize.py --mode scheduled", workflow)

    def test_44_row_closure_source_to_cli_receipt_remains_incomplete(self):
        self.assert_incomplete_closure_cli_and_private_readback()

    def assert_incomplete_closure_cli_and_private_readback(self):
        import closure_receipt

        self.assertEqual(len(self.manifest["criteria"]), 49)
        with tempfile.TemporaryDirectory() as directory:
            manifest_path = Path(directory) / "manifest.json"
            output_path = Path(directory) / "closure-receipt.json"
            manifest_path.write_text(json.dumps(self.manifest))
            plan_path = SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
            selected = {"GITHUB_ACTIONS": "true", "GITHUB_SHA": "f" * 40,
                        "ADP_DEVLAKE_WORKFLOW_SHA": "f" * 40,
                        "adp_source_revision": self.pins["source_revision"],
                        "adp_definition_revision": self.pins["definition_revision"],
                        "GITHUB_RUN_ID": "300", "GITHUB_RUN_ATTEMPT": "1",
                        "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.bindings),
                        "ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(self.manifest.get("provider_selection", {}))}
            original = self.reader_module.approved_reader

            def controlled(manifest, plan, bindings, *, phase):
                self.assertEqual(phase, "closure")
                return original(manifest, plan, bindings, self.github, phase=phase)

            printed = io.StringIO()
            with patch.dict(os.environ, selected), \
                    patch.object(self.reader_module, "approved_reader", side_effect=controlled), \
                    redirect_stdout(printed):
                self.assertEqual(VERIFY.main(["--phase", "closure", "--manifest", str(manifest_path),
                                              "--plan", str(plan_path), "--output", str(output_path)]), 2)
            receipt = json.loads(output_path.read_text())
            self.assertEqual((receipt["phase"], receipt["status"], receipt["required_not_run"]),
                             ("closure", "incomplete", 49))
            self.assertEqual(receipt["pilot"]["run_id"], "123")
            self.assertEqual(receipt["s08"]["run_id"], "301")
            self.assertNotIn("PASS", printed.getvalue())
            self.sealed_pilot(Path(directory))
            store = PrivateStore()
            digest = closure_receipt.publish(store, Path(directory), "pilot-fixture",
                                             self.pins["source_revision"], output_path)
            fresh = PrivateStore()
            fresh.objects = copy.deepcopy(store.objects)
            with tempfile.TemporaryDirectory() as other_directory:
                self.sealed_pilot(Path(other_directory))
                self.assertEqual(closure_receipt.verify(fresh, Path(other_directory), "pilot-fixture",
                                                        self.pins["source_revision"]), (receipt, digest))

    def test_fully_observed_failures_remain_failed_with_isolated_mapping(self):
        import closure_native_source
        import closure_receipt
        from modules.insights.tests.devlake_poc.test_closure_native_source import ClosureNativeFixture

        self.pilot_artifact()
        for reference in self.manifest["criteria"].values():
            observation = json.loads(self.by_artifact[reference["ref"]])
            observation["outcome"] = "fail"
            if "scenario_execution" in observation["observations"]:
                observation["observations"]["scenario_execution"]["status"] = "fail"
            raw = json.dumps(observation, sort_keys=True).encode()
            self.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        selected = {**VERIFY._pilot_pins(self.manifest), "dispatch_revision": "f" * 40}
        fixture = ClosureNativeFixture(self.manifest, selected)
        snapshot = closure_native_source.collect(self.manifest, selected, fixture.config,
                                                 fixture.read, fixture.request, fixture.clock)
        config, _, observe = self.closure_authority(selected)
        authority = observe(selected, config, phase="closure")
        reader = self.reader_module.approved_reader(self.manifest, self.plan, self.bindings,
                                                    self.pilot_transport, phase="closure")
        receipt = VERIFY.closure_document(self.manifest, self.plan, reader,
                                          native_snapshot=snapshot, authority=authority)
        self.assertEqual((receipt["status"], receipt["required_failed"], receipt["required_not_run"]),
                         ("fail", 49, 0))
        self.assertEqual(receipt["missing_live_proof"], [])
        self.assertEqual(receipt["native_evaluation"]["status"], "pass")
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            output = root / "receipt.json"
            output.write_text(json.dumps(receipt))
            output.chmod(0o600)
            store = PrivateStore()
            digest = closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"], output)
            self.assertEqual(closure_receipt.verify(store, root, "pilot-fixture", self.pins["source_revision"]),
                             (receipt, digest))

    def test_skipped_closure_observation_stays_incomplete_not_failed(self):
        reference = self.manifest["criteria"]["S01-AC-01"]
        observation = json.loads(self.by_artifact[reference["ref"]])
        observation["outcome"] = "skipped"
        raw = json.dumps(observation, sort_keys=True).encode()
        self.by_artifact[reference["ref"]] = raw
        reference["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual((receipt["status"], receipt["required_failed"], receipt["required_skipped"],
                          receipt["required_not_run"]), ("incomplete", 0, 1, 48))

    def test_measured_failure_survives_closure_cli_and_private_readback(self):
        criterion_id = "S01-AC-01"
        reference = self.manifest["criteria"][criterion_id]
        observation = json.loads(self.by_artifact[reference["ref"]])
        observation["outcome"] = "fail"
        raw = json.dumps(observation, sort_keys=True).encode()
        self.by_artifact[reference["ref"]] = raw
        reference["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
        self.assert_failed_closure_cli_and_private_readback(criterion_id)

    def assert_failed_closure_cli_and_private_readback(self, criterion_id):
        import authority_readback
        import closure_receipt

        selected = {**self.pins, "run_id": "300", "run_attempt": "1", "dispatch_revision": "f" * 40}
        config, environment, observe = self.closure_authority(selected)
        original = self.reader_module.approved_reader

        def reader(manifest, plan, bindings, *, phase):
            return original(manifest, plan, self.bindings, self.github, phase=phase)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            manifest_path = root / "closure.json"
            manifest_path.write_text(json.dumps(self.manifest))
            mapping = root / "mapping.json"
            mapping.write_text(json.dumps(self.plan))
            authority_config = root / "authority.json"
            authority_config.write_text(json.dumps(config))
            authority_config.chmod(0o600)
            output = root / "receipt.json"
            printed = io.StringIO()
            with patch.dict(os.environ, environment), \
                    patch.object(authority_readback, "observe", side_effect=observe), \
                    patch.object(self.reader_module, "approved_reader", side_effect=reader), \
                    redirect_stdout(printed):
                status = VERIFY.main(["--phase", "closure", "--manifest", str(manifest_path),
                                      "--plan", str(mapping), "--output", str(output),
                                      "--authority-config", str(authority_config)])
            self.assertEqual(status, 3)
            self.assertIn("FAIL closure observations: 1 failed", printed.getvalue())
            store = PrivateStore()
            revision = selected["source_revision"]
            digest = closure_receipt.publish(store, root, "pilot-fixture", revision, output)
            restored, observed_digest = closure_receipt.verify(store, root, "pilot-fixture", revision)
            self.assertEqual(observed_digest, digest)
            self.assertEqual((restored["status"], restored["required_failed"], restored["required_not_run"]),
                             ("fail", 1, 48))
            self.assertEqual(restored["criteria"][criterion_id]["outcome"], "fail")
            self.assertEqual(restored["closure_authority"]["run_id"], "300")
            if criterion_id == "S08-AC-03":
                self.assertNotIn("full-s08-cleanup", restored["missing_live_proof"])
            else:
                self.assertIn("full-s08-cleanup", restored["missing_live_proof"])
            with self.assertRaises(ValueError):
                closure_receipt.publish(store, root, "pilot-fixture", revision, output,
                                        selected=selected, plan=self.plan)

    def qualified_evaluator_result(self):
        selected = {**VERIFY._pilot_pins(self.manifest), "dispatch_revision": "f" * 40}
        result = {**selected, "gateway_revision": selected["source_revision"],
                  "scope": "live-evidence-evaluation", "phase": "closure", "status": "pass",
                  "independent_verification": "confirmed", "required_passed": 49,
                  "required_failed": 0, "required_skipped": 0, "required_not_run": 0,
                  "criteria": {row["criterion_id"]: {"outcome": "pass"} for row in self.plan["criteria"]},
                  "pilot": self.manifest["pilot"], "s08": self.manifest["s08"],
                  "human_interventions": 0, "unresolved_operations": [],
                  "authority_snapshot_valid": True, "requirements_snapshot_matches": True,
                  "cleanup_status": "confirmed", "decision_authority": "accepted-rubric-delegated-review",
                  "business_adoption_authorized": False}
        return result, selected

    def qualified_environment(self, selected):
        return {"GITHUB_ACTIONS": "true", "GITHUB_SHA": selected["dispatch_revision"],
                "ADP_DEVLAKE_WORKFLOW_SHA": selected["dispatch_revision"],
                "adp_source_revision": selected["source_revision"],
                "adp_definition_revision": selected["definition_revision"],
                "GITHUB_RUN_ID": selected["run_id"], "GITHUB_RUN_ATTEMPT": selected["run_attempt"],
                "ADP_DEVLAKE_SOURCE_BINDINGS": json.dumps(self.bindings),
                        "ADP_DEVLAKE_PROVIDER_SELECTION": json.dumps(self.manifest.get("provider_selection", {}))}

    def closure_authority(self, selected):
        import authority_job
        import authority_readback

        config = {"gateway_url": "https://gateway.example.invalid/api/orchestration/operations-release-job/target",
                  "allowed_hosts": ["gateway.example.invalid"], "oidc_hosts": ["oidc.example.invalid"],
                  "role_arn": "arn:aws:iam::000000000000:role/observer",
                  "mutation_role_arn": "arn:aws:iam::000000000000:role/finalizer",
                  "target": {"connection_id": "owned", "resource_kind": "fixture", "resource_id": "one",
                             "account_id": "000000000000", "region": "us-east-1"},
                  "correlation": "orch:00000000-0000-4000-8000-000000000001", "contract_digest": "d" * 64,
                  "source_revision": selected["source_revision"], "definition_revision": selected["definition_revision"]}
        environment = {**self.qualified_environment(selected), "adp_correlation": config["correlation"],
                       "adp_contract_digest": config["contract_digest"]}
        context = {**environment, "GITHUB_REPOSITORY": "aws-e/adp",
                   "GITHUB_WORKFLOW_SHA": selected["dispatch_revision"],
                   "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/insights-poc-finalize.yml@refs/heads/main",
                   "ADP_CORRELATION": config["correlation"], "ADP_CONTRACT_DIGEST": config["contract_digest"],
                   "ADP_SOURCE_REVISION": selected["source_revision"],
                   "ADP_DEFINITION_REVISION": selected["definition_revision"],
                   "ACTIONS_ID_TOKEN_REQUEST_URL": "https://oidc.example.invalid/token",
                   "ACTIONS_ID_TOKEN_REQUEST_TOKEN": "request-token"}

        def authorize(_url, _headers, body=None):
            return ({"value": "oidc-token"} if body is None else
                    {"authorized": True, "target": config["target"], "source_revision": selected["source_revision"],
                     "contract_digest": config["contract_digest"], "run_id": selected["run_id"],
                     "run_attempt": selected["run_attempt"]})

        proof = authority_job.authorize(config, context, authorize, phase="closure")
        public = authority_job.public_receipt(proof)
        archive = io.BytesIO()
        with zipfile.ZipFile(archive, "w") as bundle:
            bundle.writestr("observation.json", json.dumps(public))
        run_id = int(selected["run_id"])
        responses = {
            f"runs/{run_id}": {"id": run_id, "run_attempt": int(selected["run_attempt"]),
                                 "head_sha": selected["dispatch_revision"], "event": "workflow_dispatch",
                                 "display_title": "ADP deployment " + config["correlation"], "conclusion": None,
                                 "path": ".github/workflows/insights-poc-finalize.yml"},
            f"runs/{run_id}/attempts/{selected['run_attempt']}/jobs?per_page=100": {
                "total_count": 1, "jobs": [{"name": "closure-authority", "run_id": run_id,
                                            "conclusion": "success", "runner_name": "protected"}]},
            f"runs/{run_id}/artifacts?per_page=100": {"total_count": 1, "artifacts": [
                {"id": 9000, "name": f"devlake-closure-authority-{run_id}-{selected['run_attempt']}",
                 "expired": False, "workflow_run": {"id": run_id, "head_sha": selected["dispatch_revision"]}}]},
        }

        def transport(path):
            if path.endswith("/artifacts/9000/zip"):
                return archive.getvalue()
            return json.dumps(responses[path.removeprefix("repos/aws-e/adp/actions/")]).encode()

        observe = authority_readback.observe
        return config, environment, lambda pins, selection, **kwargs: observe(pins, selection, transport, **kwargs)

    def test_cli_exports_only_valid_qualified_evaluator_output(self):
        import authority_readback

        result, selected = self.qualified_evaluator_result()
        config, environment, observe = self.closure_authority(selected)
        result["private_observations"] = {"authorization": "controlled-private-value"}
        result["pilot"] = {**result["pilot"], "private_binding": "controlled-private-value"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            manifest = root / "manifest.json"
            manifest.write_text(json.dumps(self.manifest))
            plan = root / "mapping.json"
            plan.write_text(json.dumps(self.plan))
            output = root / "summary.json"
            authority_config = root / "authority.json"
            authority_config.write_text(json.dumps(config))
            authority_config.chmod(0o600)
            arguments = ["--phase", "closure", "--manifest", str(manifest),
                         "--plan", str(plan), "--output", str(output), "--authority-config", str(authority_config)]
            with patch.dict(os.environ, environment), \
                    patch.object(authority_readback, "observe", side_effect=observe), \
                    patch.object(self.reader_module, "approved_reader", return_value=self.reader()), \
                    patch.object(VERIFY, "closure_document", return_value=result), redirect_stdout(io.StringIO()):
                self.assertEqual(VERIFY.main(arguments), 0)
            document = json.loads(output.read_bytes())
            self.assertEqual(len(document["criteria"]), 60)
            self.assertNotIn("controlled-private-value", output.read_text())
            self.assertEqual(VERIFY.validate_closure_artifact(document, self.plan, selected), document)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            output.unlink()
            with patch.dict(os.environ, environment), \
                    patch.object(self.reader_module, "approved_reader", return_value=self.reader()), \
                    patch.object(VERIFY, "closure_document", return_value=result):
                self.assertEqual(VERIFY.main(arguments[:-2]), 1)
                self.assertFalse(output.exists())
            for change in ({"required_not_run": 1}, {"authority_snapshot_valid": False},
                           {"run_attempt": "2"}, {"status": "fail"}):
                output.unlink(missing_ok=True)
                with self.subTest(change=change), patch.dict(os.environ, environment), \
                        patch.object(authority_readback, "observe", side_effect=observe), \
                        patch.object(self.reader_module, "approved_reader", return_value=self.reader()), \
                        patch.object(VERIFY, "closure_document", return_value={**result, **change}):
                    self.assertEqual(VERIFY.main(arguments), 1)
                    self.assertFalse(output.exists())

    def test_qualified_receipt_survives_lost_ack_and_fresh_runner_export(self):
        import closure_receipt

        result, selected = self.qualified_evaluator_result()
        summary = VERIFY.native_closure_envelope(result, self.plan, selected, "devlake-closure-300-1")
        store = PrivateStore()
        store.lose_ack = True
        revision = self.pins["source_revision"]
        with tempfile.TemporaryDirectory() as directory, tempfile.TemporaryDirectory() as restored:
            root, fresh = Path(directory), Path(restored)
            self.sealed_pilot(root)
            self.sealed_pilot(fresh)
            receipt_path = root / "summary.json"
            receipt_path.write_text(json.dumps(summary))
            receipt_path.chmod(0o600)
            digest = closure_receipt.publish(store, root, "pilot-fixture", revision, receipt_path,
                                             selected=selected, plan=self.plan)
            self.assertEqual(closure_receipt.verify(store, fresh, "pilot-fixture", revision,
                                                   selected=selected, plan=self.plan), (summary, digest))
            mapping = fresh / "mapping.json"
            mapping.write_text(json.dumps(self.plan))
            output = fresh / "summary.json"
            arguments = ["verify", "--config", str(fresh / "unused"), "--root", str(fresh),
                         "--campaign-id", "pilot-fixture", "--revision", revision,
                         "--qualified", "--plan", str(mapping), "--output", str(output)]
            with patch.dict(os.environ, self.qualified_environment(selected)), \
                    patch.object(closure_receipt.checkpoint_store, "Store", return_value=store), \
                    redirect_stdout(io.StringIO()):
                self.assertEqual(closure_receipt.main(arguments + ["--expected-sha256", "0" * 64]), 1)
                self.assertFalse(output.exists())
                self.assertEqual(closure_receipt.main(arguments + ["--expected-sha256", digest]), 0)
                self.assertEqual(json.loads(output.read_bytes()), summary)
                self.assertEqual(output.stat().st_mode & 0o777, 0o600)
            with self.assertRaises(KeyError):
                closure_receipt.verify(store, fresh, "pilot-fixture", revision,
                                       selected={**selected, "run_attempt": "2"}, plan=self.plan)
            store.index_digest = "f" * 64
            with self.assertRaisesRegex(ValueError, "final index"):
                closure_receipt.verify(store, fresh, "pilot-fixture", revision, selected=selected, plan=self.plan)

    def test_qualified_storage_refuses_unearned_or_altered_results_before_write(self):
        import closure_receipt

        result, selected = self.qualified_evaluator_result()
        summary = VERIFY.native_closure_envelope(result, self.plan, selected, "devlake-closure-300-1")
        incomplete = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        altered_epic = copy.deepcopy(summary)
        altered_epic["criteria"]["EC-01"]["outcome"] = "not-run"
        missing_row = copy.deepcopy(summary)
        missing_row["criteria"].pop("S08-AC-03")
        foreign_pilot = {**summary, "pilot": {**summary["pilot"], "run_id": "999"}}
        store = PrivateStore()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            path = root / "receipt.json"
            for receipt in (incomplete, altered_epic, missing_row, foreign_pilot,
                            {**summary, "private_observations": {"authorization": "controlled-private-value"}},
                            {**summary, "source_revision": "e" * 40},
                            {**summary, "independent_verification": "offline-only"}):
                path.write_text(json.dumps(receipt))
                path.chmod(0o600)
                with self.subTest(receipt=receipt.get("status")), self.assertRaises(ValueError):
                    closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"],
                                             path, selected=selected, plan=self.plan)
                self.assertEqual(store.objects, {})

    def test_later_s08_source_preserves_original_pilot_and_refuses_changed_predecessor(self):
        import closure_receipt

        later_revision = "e" * 40
        self.manifest["source_revision"] = later_revision
        self.manifest["s08"]["source_revision"] = later_revision
        for reference in self.manifest["criteria"].values():
            artifact_id = reference["ref"]
            observation = json.loads(self.by_artifact[artifact_id])
            observation["source_revision"] = later_revision
            raw = json.dumps(observation, sort_keys=True).encode()
            self.by_artifact[artifact_id] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual((receipt["source_revision"], receipt["pilot"]["source_revision"],
                          receipt["s08"]["source_revision"], receipt["required_not_run"]),
                         (later_revision, self.pins["source_revision"], later_revision, 49))
        store = PrivateStore()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            path = root / "receipt.json"
            path.write_text(json.dumps(receipt))
            path.chmod(0o600)
            digest = closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"],
                                             path, later_revision)
            self.assertEqual(closure_receipt.verify(store, root, "pilot-fixture",
                                                    self.pins["source_revision"], later_revision), (receipt, digest))
            with self.assertRaisesRegex(ValueError, "pinned incomplete"):
                closure_receipt.verify(store, root, "pilot-fixture",
                                       self.pins["source_revision"], "d" * 40)
        self.manifest["s08"]["source_revision"] = self.pins["source_revision"]
        with self.assertRaisesRegex(ValueError, "closure s08 predecessor"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_missing_s08_binding_changed_pins_and_cleanup_refuse(self):
        missing = dict(self.bindings)
        missing.pop("S08-AC-01")
        with self.assertRaisesRegex(ValueError, "inventory is incomplete"):
            self.reader_module.approved_reader(self.manifest, self.plan, missing,
                                               self.github, phase="closure")
        receipt = self.manifest["delivery_cleanup_receipt"]
        receipt["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "cleanup readback differs"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        receipt["sha256"] = VERIFY.hashlib.sha256(self.by_artifact["4999"]).hexdigest()
        self.manifest["s08"]["run_id"] = "300"
        with self.assertRaisesRegex(ValueError, "must be distinct"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_independent_s08_criterion_preserves_missing_live_proof(self):
        import infrastructure_source

        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "not-run")
        self.assertEqual(criterion["observations"]["cleanup_measurement"], cleanup)
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        self.bindings["S08-AC-03"] = self.binding(
            "devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")

        def replace(document):
            raw = json.dumps(document, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()

        replace(criterion)
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual(receipt["criteria"]["S08-AC-03"]["outcome"], "not-run")
        self.assertEqual(receipt["required_not_run"], 49)
        replace({**criterion, "outcome": "pass"})
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        replace({**criterion, "observations": {"cleanup_measurement": {
            **cleanup, "observed_at": "2026-11-03T00:00:00+00:00"}}})
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        replace(criterion)
        self.bindings["S08-AC-03"] = self.binding("unrelated-{run_id}-{run_attempt}")
        with self.assertRaisesRegex(ValueError, "dedicated finalized source artifact"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.manifest["acceptance_mapping_sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "accepted inventory"):
            infrastructure_source.cleanup_criterion(self.manifest, cleanup)

    def test_independent_s14_tool_absence_reaches_closure_without_earning_other_criteria(self):
        import infrastructure_source

        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        self.assertEqual(infrastructure_source.tool_cleanup_criterion(
            self.manifest, cleanup)["outcome"], "not-run")
        cleanup["observations"]["cleanup"]["tool_sources"] = {
            "scope": "independent-tool-owned-absence", "status": "absent",
            "owned": ["Deployment/s14-fixture/s14-jenkins"], "unavailable_sources": ["gitlab"],
            "unverified_sources": []}
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.manifest["criteria"]["S14-AC-04"]["ref"] = "4997"
        self.bindings["S14-AC-04"] = self.binding(
            "devlake-infrastructure-S14-AC-04-{run_id}-{run_attempt}")

        def replace(receipt):
            observed = json.dumps(receipt, sort_keys=True).encode()
            self.by_artifact["4997"] = observed
            self.manifest["criteria"]["S14-AC-04"]["sha256"] = hashlib.sha256(observed).hexdigest()

        criterion = infrastructure_source.tool_cleanup_criterion(self.manifest, cleanup)
        unverified = copy.deepcopy(cleanup)
        unverified["observations"]["cleanup"]["tool_sources"]["unverified_sources"] = ["gitlab"]
        self.assertEqual(infrastructure_source.tool_cleanup_criterion(
            self.manifest, unverified)["outcome"], "not-run")
        replace(criterion)
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual(receipt["criteria"]["S14-AC-04"]["outcome"], "pass")
        self.assertEqual((receipt["status"], receipt["required_passed"]), ("incomplete", 1))
        replace({**criterion, "observations": {"cleanup_measurement": {
            **cleanup, "observed_at": "2026-11-03T00:00:00+00:00"}}})
        with self.assertRaisesRegex(ValueError, "S14 tool cleanup differs"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        replace(criterion)
        self.bindings["S14-AC-04"] = self.binding("unrelated-{run_id}-{run_attempt}")
        with self.assertRaisesRegex(ValueError, "dedicated finalized source artifact"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_s14_pilot_requires_matching_protected_cleanup_readback(self):
        import infrastructure_source

        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        self.manifest["criteria"] = {key: value for key, value in self.manifest["criteria"].items()
                                     if not key.startswith("S08-")}
        self.bindings = {key: value for key, value in self.bindings.items() if not key.startswith("S08-")}
        self.manifest["criteria"]["S14-AC-04"]["ref"] = "4997"
        self.bindings["S14-AC-04"] = self.binding("devlake-infrastructure-S14-AC-04-{run_id}-{run_attempt}")
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"]["tool_sources"] = {
            "scope": "independent-tool-owned-absence", "status": "absent",
            "owned": ["Deployment/s14-fixture/s14-jenkins"], "unavailable_sources": ["gitlab"],
            "unverified_sources": []}

        def pin(reference, document):
            raw = json.dumps(document, sort_keys=True).encode()
            self.by_artifact[reference["ref"]] = raw
            reference["sha256"] = hashlib.sha256(raw).hexdigest()

        def evaluate():
            reader = self.reader_module.approved_reader(
                self.manifest, self.plan, self.bindings, self.github, phase="pilot")
            return VERIFY.pilot_document(self.manifest, self.plan, reader)

        criterion = infrastructure_source.tool_cleanup_criterion(self.manifest, cleanup)
        pin(self.manifest["delivery_cleanup_receipt"], cleanup)
        pin(self.manifest["criteria"]["S14-AC-04"], criterion)
        summary = evaluate()
        self.assertEqual(summary["criteria"]["S14-AC-04"]["outcome"], "pass")
        self.assertEqual((summary["required_passed"], summary["required_not_run"]), (1, 45))
        self.assertNotEqual(summary["status"], "pass")

        reference = self.manifest.pop("delivery_cleanup_receipt")
        binding = self.bindings.pop("delivery_cleanup")
        with self.assertRaisesRegex(ValueError, "S14 tool cleanup differs"):
            evaluate()
        self.manifest["delivery_cleanup_receipt"], self.bindings["delivery_cleanup"] = reference, binding
        reference["sha256"] = "0" * 64
        with self.assertRaisesRegex(ValueError, "cleanup readback differs"):
            evaluate()
        pin(reference, cleanup)

        for change in ({"source_revision": "0" * 40}, {"phase": "active"}, {"observed_at": "invalid"}):
            with self.subTest(change=change):
                pin(reference, {**cleanup, **change})
                with self.assertRaisesRegex(ValueError, "cleanup readback lacks finalized artifacts"):
                    evaluate()
        pin(reference, cleanup)
        altered = copy.deepcopy(criterion)
        altered["observations"]["cleanup_measurement"]["observed_at"] = "2026-11-03T00:00:00+00:00"
        pin(self.manifest["criteria"]["S14-AC-04"], altered)
        with self.assertRaisesRegex(ValueError, "S14 tool cleanup differs"):
            evaluate()
        pin(self.manifest["criteria"]["S14-AC-04"], criterion)
        self.bindings["S14-AC-04"] = self.binding("unrelated-{run_id}-{run_attempt}")
        with self.assertRaisesRegex(ValueError, "dedicated finalized source artifact"):
            evaluate()

    def test_configured_providers_reach_cleanup_and_protected_closure(self):
        import infrastructure_source
        import provider_profile_source
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedCleanupTests
        from modules.insights.tests.devlake_poc.test_s14_tool_sources import ToolSourceLifecycleTest

        tools = ToolSourceLifecycleTest()
        tools.setUp()
        self.addCleanup(tools.doCleanups)
        fixture = SharedCleanupTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        tools.configure_providers()
        tools.config.update({key: fixture.record[key] for key in ("expires_at", "operator", "account", "region")})
        intent = tools.tools.plan(tools.config, fixture.record, tools.capacity)
        fixture.record["tool_sources"] = intent
        for resource in intent["resources"]:
            tools.create(tools.manifest(intent, resource))
        original_documents = copy.deepcopy(tools.provider_documents)
        client = type("ToolClient", (), {})()
        client.inspect, client.delete, client.empty = tools.inspect, tools.delete, lambda _: None
        with patch.object(tools.tools, "Kubernetes", return_value=client), \
                patch.object(tools.tools, "finalize", fixture.finalize):
            fixture.run_cleanup()
        self.assertEqual(tools.objects, {})
        self.assertEqual(tools.provider_documents, original_documents)
        self.assertEqual(len(tools.deleted), len(intent["resources"]))

        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        for criterion_id, artifact_id in (("S08-AC-03", "4998"), ("S14-AC-04", "4997")):
            self.manifest["criteria"][criterion_id]["ref"] = artifact_id
            self.bindings[criterion_id] = self.binding("devlake-infrastructure-" + criterion_id + "-{run_id}-{run_attempt}")

        def observe(readers, read):
            with patch.object(infrastructure_source.finalize, "revision", return_value=fixture.revision), \
                    patch.object(infrastructure_source.finalize, "aws", fixture.aws), \
                    patch.object(fixture.checkpoint_store, "Store", return_value=fixture.private), \
                    patch.object(tools.tools, "Kubernetes", return_value=client), \
                    patch.object(provider_profile_source, "read_json", side_effect=read):
                return infrastructure_source.collect({"source_revision": fixture.revision,
                    "tool_source_readers": readers, "optional_cleanup": {
                        "campaign_sources": str(Path(fixture.temporary.name) / "sources.json"),
                        "campaign_store": str(fixture.config)}}, fixture.revision, "finalized")

        def consume(measured, expected):
            raw = json.dumps(measured, sort_keys=True).encode()
            self.by_artifact["4999"] = raw
            self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
            for criterion_id, producer in (("S08-AC-03", infrastructure_source.cleanup_criterion),
                                          ("S14-AC-04", infrastructure_source.tool_cleanup_criterion)):
                criterion = producer(self.manifest, measured)
                self.assertEqual(criterion["outcome"], expected)
                raw = json.dumps(criterion, sort_keys=True).encode()
                reference = self.manifest["criteria"][criterion_id]
                self.by_artifact[reference["ref"]] = raw
                reference["sha256"] = hashlib.sha256(raw).hexdigest()
            receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
            self.assertEqual(receipt["criteria"]["S08-AC-03"]["outcome"], expected)
            self.assertEqual(receipt["criteria"]["S14-AC-04"]["outcome"], expected)
            self.assertEqual(receipt["status"], "incomplete")
            self.assertIn("accepted-pilot-verdict", receipt["missing_live_proof"])

        consume(observe(tools.provider_readers, tools.read_provider), "pass")
        consume(observe({}, tools.read_provider), "not-run")
        consume(observe(tools.provider_readers, OSError("native source unavailable")), "not-run")
        for provider in tools.tools.EXTERNAL:
            with self.subTest(provider=provider):
                tools.provider_documents[provider]["unrelated_change"] = True
                measured = observe(tools.provider_readers, tools.read_provider)
                self.assertEqual(measured["observations"]["cleanup"]["tool_sources"]["unverified_sources"], [provider])
                consume(measured, "not-run")
                tools.provider_documents = copy.deepcopy(original_documents)
        legacy = fixture.record["tool_sources"]["bindings"]["gitlab"].pop("preservation")
        consume(observe(tools.provider_readers, tools.read_provider), "not-run")
        fixture.record["tool_sources"]["bindings"]["gitlab"]["preservation"] = legacy
        resource = intent["resources"][0]
        tools.create(tools.manifest(intent, resource))
        with self.assertRaisesRegex(ValueError, "remains after finalization"):
            observe(tools.provider_readers, tools.read_provider)

    def test_complete_owned_absence_reaches_pinned_s08_criterion_without_pilot_acceptance(self):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedCleanupTests

        fixture = SharedCleanupTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.run_cleanup()
        measured = fixture.observed()
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")

        def bind(cleanup, outcome=None):
            raw = json.dumps(cleanup, sort_keys=True).encode()
            self.by_artifact["4999"] = raw
            self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
            criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
            raw = json.dumps({**criterion, **({"outcome": outcome} if outcome is not None else {})}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            return criterion

        self.assertEqual(bind(measured)["outcome"], "pass")
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual((receipt["status"], receipt["required_passed"], receipt["criteria"]["S08-AC-03"]["outcome"]),
                         ("incomplete", 1, "pass"))
        self.assertIn("accepted-pilot-verdict", receipt["missing_live_proof"])
        missing = copy.deepcopy(measured)
        del missing["observations"]["cleanup"]["untagged_digests"]
        self.assertEqual(bind(missing)["outcome"], "not-run")
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertIn("full-s08-cleanup", receipt["missing_live_proof"])
        bind(missing, "pass")
        with self.assertRaisesRegex(ValueError, "S08 cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_artifact_deletion_recovery_reaches_closure_without_earning_full_s08_pass(self):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_s09_cleanup import ArtifactRecoveryTest

        fixture = ArtifactRecoveryTest()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        with patch.object(fixture.finalize, "aws", fixture.rejected_delete), self.assertRaises(ValueError):
            fixture.artifacts.run("manual", "failure")
        fixture.artifacts.run("manual")
        observed = infrastructure_source.finalized_cleanup(fixture.revision, read=fixture.finalize.get_registered,
                                                            inspect=fixture.artifacts.inspect_image)
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"] = observed
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "not-run")
        self.assertEqual(observed["owned_inventory"]["artifacts"]["api"]["state"], "absent")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        for outcome in ("pass", "not-run"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome == "pass":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assert_incomplete_closure_cli_and_private_readback()
        for alteration in (
            lambda proof: proof["artifacts"].pop("api"),
            lambda proof: proof["artifacts"]["api"].update(state="held"),
            lambda proof: proof.update(optional_resources=[{"intent_sha256": "a" * 64,
                                                            "resources": {"iam_role": {}}, "outcome": "absent"}]),
        ):
            changed = copy.deepcopy(cleanup)
            alteration(changed["observations"]["cleanup"]["owned_inventory"])
            with self.assertRaisesRegex(ValueError, "owned cleanup inventory"):
                infrastructure_source.cleanup_criterion(self.manifest, changed)
            updated = json.dumps(changed, sort_keys=True).encode()
            self.by_artifact["4999"] = updated
            self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(updated).hexdigest()
            forged = {**criterion, "observations": {"cleanup_measurement": changed}}
            raw = json.dumps(forged, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            with self.assertRaisesRegex(ValueError, "owned cleanup inventory"):
                VERIFY.closure_document(self.manifest, self.plan, self.reader())
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        for field, value in (("failure_count", 0), ("failure_count", 3), ("failure_count", True),
                             ("recovered_components", ["api", "api"]), ("recovered_components", ["foreign"]),
                             ("pilot_id", "foreign"), ("account_id", "000000000001"), ("region", "us-west-2"),
                             ("evidence_sha256", "invalid")):
            changed = copy.deepcopy(cleanup)
            changed["observations"]["cleanup"]["artifact_deletion_recovery"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "recovery measurement"):
                infrastructure_source.cleanup_criterion(self.manifest, changed)
        raw = json.dumps({**criterion, "observations": {"cleanup_measurement": {
            **cleanup, "observed_at": "2026-11-03T00:00:00+00:00"}}}, sort_keys=True).encode()
        self.by_artifact["4998"] = raw
        self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_native_finalizer_executions_reach_closure_without_earning_full_s08_pass(self):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_finalizer_execution_source import FinalizerExecutionTests

        fixture = FinalizerExecutionTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.complete_cleanup()
        fixture.native_records()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"] = fixture.observed()
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "not-run")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        for outcome in ("pass", "not-run"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome == "pass":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assert_incomplete_closure_cli_and_private_readback()
        for field, value in (("status", "pass"), ("unknown_count", 1), ("missing_count", 1),
                             ("operation_count", 0), ("probe_modes", ["manual"]), ("cleanup_modes", []),
                             ("pilot_id", "foreign"), ("account_id", "000000000001"), ("region", "us-west-2"),
                             ("evidence_sha256", "invalid")):
            changed = copy.deepcopy(cleanup)
            changed["observations"]["cleanup"]["finalizer_execution"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "execution measurement"):
                infrastructure_source.cleanup_criterion(self.manifest, changed)

    def test_optional_removal_recovery_reaches_pinned_closure_and_restart(self):
        self.optional_removal_closure(failed_removal=True)

    def test_optional_removal_execution_reaches_pinned_closure_and_restart(self):
        self.optional_removal_closure(execution=True)

    def optional_removal_closure(self, failed_removal=False, execution=False):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_optional_resource_cleanup import OptionalResourceCampaignTests

        fixture = OptionalResourceCampaignTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"] = fixture.run_campaign(failed_removal=failed_removal, execution=execution)
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "not-run")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        for outcome in ("pass", "not-run"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome == "pass":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assert_incomplete_closure_cli_and_private_readback()
        for field, value in (("failed_attempts", -1), ("recovered_resources", 2), ("sha256", "invalid"),
                             ("observed_attempts", True), ("unknown_attempts", 99)):
            changed = copy.deepcopy(cleanup)
            histories = changed["observations"]["cleanup"]["optional_removal_recovery"]["histories"]
            next(iter(histories.values()))[field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "removal history"):
                infrastructure_source.cleanup_criterion(self.manifest, changed)
        changed = copy.deepcopy(criterion)
        histories = changed["observations"]["cleanup_measurement"]["observations"]["cleanup"]["optional_removal_recovery"]["histories"]
        next(iter(histories.values()))["sha256"] = "0" * 64
        raw = json.dumps(changed, sort_keys=True).encode()
        self.by_artifact["4998"] = raw
        self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_changed_shared_data_survives_pinned_criterion_and_closure_readback(self):
        import infrastructure_source

        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"]["shared_state"] = {
            "scope": "selected-shared-table-data", "selection_sha256": "a" * 64,
            "baseline_sha256": "b" * 64, "observed_sha256": "c" * 64,
            "status": "changed", "relation_count": 2}
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "fail")
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        for outcome in ("fail", "not-run", "pass"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome != "fail":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
                continue
            receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
            self.assertEqual(receipt["required_failed"], 1)
            self.assertEqual(receipt["criteria"]["S08-AC-03"]["outcome"], "fail")
            self.assertEqual(receipt["status"], "fail")

    def test_retained_access_violation_survives_pinned_closure_readback(self):
        self.retained_failure_closure(binding_loss=False)

    def test_retention_and_unknown_cost_cannot_be_forged_into_cleanup_closure(self):
        import infrastructure_source
        import shared_state_source
        from modules.insights.tests.devlake_poc.test_optional_retention_cleanup import RetentionTests

        fixture = RetentionTests()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        receipt = fixture.retire()
        self.assertEqual(receipt["retention"]["policy"]["remaining_cost"]["shared_database"], "unverified")
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        observation = cleanup["observations"]["cleanup"]
        observation["owned_inventory"] = {
            "scope": "independently-read-owned-inventory",
            "artifacts": {"api": {"repository_uri": "registry.example.test/api", "tag": "fixture",
                                  "digest": "sha256:" + "a" * 64, "state": "absent"}},
            "optional_resources": [receipt], "tool_resources": []}
        observation["optional_owned_resources"] = {
            "scope": "independent-owned-resource-disposition", "count": 1,
            "receipts_sha256": shared_state_source.digest([receipt]),
            "remaining_cost": "shared database cost unverified"}

        def bind(measurement, outcome="not-run"):
            raw = json.dumps(measurement, sort_keys=True).encode()
            self.by_artifact["4999"] = raw
            self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
            criterion = infrastructure_source.cleanup_criterion(self.manifest, measurement)
            self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
            self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()

        bind(cleanup)
        result = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assertEqual((result["status"], result["criteria"]["S08-AC-03"]["outcome"]),
                         ("incomplete", "not-run"))
        self.assert_incomplete_closure_cli_and_private_readback()
        bind(cleanup, outcome="pass")
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(self.manifest, self.plan, self.reader())
        for change in (
            lambda observed: observed["owned_inventory"]["optional_resources"][0]["retention"].update(acceptance={}),
            lambda observed: observed["owned_inventory"]["optional_resources"][0]["retention"]
                ["acceptance"].update(accepted_plan_version=0),
            lambda observed: observed["owned_inventory"]["optional_resources"][0]["retention"]
                ["policy"].update(namespace={"name": "foreign", "uid": "foreign"}),
            lambda observed: observed["owned_inventory"]["optional_resources"][0]["retention"]["policy"]
                ["remaining_cost"].update(shared_database="zero"),
            lambda observed: observed["optional_owned_resources"].update(remaining_cost="zero"),
            lambda observed: observed["optional_owned_resources"].pop("remaining_cost"),
        ):
            changed = copy.deepcopy(cleanup)
            changed_observation = changed["observations"]["cleanup"]
            change(changed_observation)
            changed_observation["optional_owned_resources"]["receipts_sha256"] = shared_state_source.digest(
                changed_observation["owned_inventory"]["optional_resources"])
            raw = json.dumps(changed, sort_keys=True).encode()
            self.by_artifact["4999"] = raw
            self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
            forged = {**infrastructure_source.cleanup_criterion(self.manifest, cleanup),
                      "observations": {"cleanup_measurement": changed}}
            raw = json.dumps(forged, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            with self.assertRaisesRegex(ValueError, "owned cleanup inventory"):
                VERIFY.closure_document(self.manifest, self.plan, self.reader())

    def test_shared_authorization_failure_survives_closure_cli_and_private_persistence(self):
        self.shared_state_failure_closure("authorization")

    def test_shared_definition_failure_survives_closure_cli_and_private_persistence(self):
        self.shared_state_failure_closure("definitions")

    def test_shared_sequence_failure_survives_closure_cli_and_private_persistence(self):
        self.shared_state_failure_closure("sequences")

    def test_shared_catalog_failure_survives_closure_cli_and_private_persistence(self):
        self.shared_state_failure_closure("catalog")

    def test_shared_program_failure_survives_closure_cli_and_private_persistence(self):
        self.shared_state_failure_closure("programs")

    def test_native_program_replacement_survives_restart_and_closure_consumption(self):
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedStatePostgresTests

        native = SharedStatePostgresTests("test_native_program_replacement_reaches_restarted_cleanup_observation")
        native.setUpClass()
        try:
            native.setUp()
            observed = native.program_replacement_through_cleanup()
            native.doCleanups()
            self.assert_shared_state_failure_closure(observed, "programs")
        finally:
            native.doCleanups()
            native.doClassCleanups()

    def test_native_unselected_table_replacement_survives_restart_and_closure_consumption(self):
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedStatePostgresTests

        native = SharedStatePostgresTests("test_native_unselected_table_replacement_reaches_restarted_cleanup_observation")
        native.setUpClass()
        try:
            native.setUp()
            observed = native.catalog_replacement_through_cleanup()
            native.doCleanups()
            self.assert_shared_state_failure_closure(observed, "catalog")
        finally:
            native.doCleanups()
            native.doClassCleanups()

    def test_native_uncalled_sequence_reset_survives_restart_and_closure_consumption(self):
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedStatePostgresTests

        native = SharedStatePostgresTests("test_native_uncalled_sequence_reset_reaches_restarted_cleanup_observation")
        native.setUpClass()
        try:
            native.setUp()
            with native.psycopg.connect(native.server.get_uri(), autocommit=True) as connection:
                connection.execute("ALTER TABLE public.shared_fixture ADD COLUMN id bigserial")
                connection.execute("SELECT setval('public.shared_fixture_id_seq', 3, false)")
            observed = native.check_native_change_through_cleanup(
                "SELECT setval('public.shared_fixture_id_seq', 1, false)", "sequences")
            native.doCleanups()
            self.assert_shared_state_failure_closure(observed, "sequences")
        finally:
            native.doCleanups()
            native.doClassCleanups()

    def shared_state_failure_closure(self, field):
        from modules.insights.tests.devlake_poc.test_shared_state_source import SharedCleanupTests

        fixture = SharedCleanupTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.run_cleanup()
        fixture.state[field]["sha256"] = "f" * 64
        observed = fixture.observed()["observations"]["cleanup"]["shared_state"]
        self.assert_shared_state_failure_closure(observed, field)

    def assert_shared_state_failure_closure(self, observed, field):
        import infrastructure_source

        self.assertEqual(observed[field + "_status"], "changed")
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"]["shared_state"] = observed
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "fail")
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        for outcome in ("not-run", "pass", "fail"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome != "fail":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
        self.assert_failed_closure_cli_and_private_readback("S08-AC-03")

    def test_lost_shared_binding_survives_closure_cli_and_private_persistence(self):
        self.retained_failure_closure(binding_loss=True)

    def retained_failure_closure(self, *, binding_loss):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_retained_read_source import RetainedReadTests

        fixture = RetainedReadTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        if binding_loss:
            fixture.select_binding_preservation()
        fixture.run_cleanup()
        if binding_loss:
            fixture.revoke()
            fixture.binding_entries.clear()
        else:
            fixture.profile_allowed["probe-user"] = False
        observed = fixture.observed()
        self.assertEqual(observed["retained_reads"]["status"], "changed" if binding_loss else "violation")
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"]["retained_reads"] = observed["retained_reads"]
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "fail")
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        for outcome in ("fail", "not-run", "pass"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome != "fail":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
                continue
            receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
            self.assertEqual(receipt["criteria"]["S08-AC-03"]["outcome"], "fail")
            self.assertEqual(receipt["status"], "fail")

        raw = json.dumps(criterion, sort_keys=True).encode()
        self.by_artifact["4998"] = raw
        self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.assert_failed_closure_cli_and_private_readback("S08-AC-03")

    def test_enabled_replica_failure_survives_closure_cli_and_private_persistence(self):
        import infrastructure_source
        from modules.insights.tests.devlake_poc.test_disabled_mode_source import DisabledModeTests

        fixture = DisabledModeTests()
        self.addCleanup(fixture.doCleanups)
        fixture.setUp()
        fixture.run_cleanup()
        fixture.pods[0]["spec"]["containers"][0]["env"][0]["value"] = "true"
        observed = fixture.observed()
        self.assertEqual(observed["disabled_mode"]["after"]["status"], "enabled")
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()
        ).hexdigest()
        cleanup = json.loads(self.by_artifact["4999"])
        cleanup["observations"]["cleanup"]["disabled_mode"] = observed["disabled_mode"]
        raw = json.dumps(cleanup, sort_keys=True).encode()
        self.by_artifact["4999"] = raw
        self.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        criterion = infrastructure_source.cleanup_criterion(self.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "fail")
        self.bindings["S08-AC-03"] = self.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        self.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        for outcome in ("not-run", "pass", "fail"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            self.by_artifact["4998"] = raw
            self.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome != "fail":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(self.manifest, self.plan, self.reader())
                continue
            receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
            self.assertEqual(receipt["criteria"]["S08-AC-03"]["outcome"], "fail")
            self.assertEqual(receipt["status"], "fail")
        self.assert_failed_closure_cli_and_private_readback("S08-AC-03")

    def test_finalized_cleanup_refuses_unqualified_states(self):
        original = json.loads(self.by_artifact["4999"])
        for field, value in (("phase", "active"), ("scope", "offline"),
                             ("observed_at", "2026-11-02T00:00:00"),
                             ("states", {"api": "not-run"}), ("pilot_id", "")):
            altered = json.loads(json.dumps(original))
            if field in ("states", "pilot_id"):
                altered["observations"]["cleanup"][field] = value
            else:
                altered[field] = value
            raw = json.dumps(altered).encode()
            self.by_artifact["4999"] = raw
            self.manifest["delivery_cleanup_receipt"]["sha256"] = VERIFY.hashlib.sha256(raw).hexdigest()
            with self.subTest(field=field), self.assertRaises(ValueError):
                VERIFY.closure_document(self.manifest, self.plan, self.reader())


    def test_native_rollups_preserve_original_outcomes_without_promoting_offline_receipts(self):
        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        outcomes = VERIFY.closure_epic_outcomes(receipt["criteria"], self.plan)
        self.assertEqual(set(outcomes), {f"EC-{index:02}" for index in range(1, 12)})
        self.assertTrue(all(value == {"outcome": "not-run"} for value in outcomes.values()))
        selected = {field: receipt[field] for field in ("source_revision", "definition_revision", "run_id", "run_attempt")}
        selected["dispatch_revision"] = "d" * 40
        with self.assertRaisesRegex(ValueError, "unverified native predicates"):
            VERIFY.native_closure_envelope(receipt, self.plan, selected, "devlake-closure-300-1")
        original = {key: {"outcome": "pass"} for key in receipt["criteria"]}
        original["S02-AC-01"] = {"outcome": "not-run"}
        rolled = VERIFY.closure_epic_outcomes(original, self.plan)
        self.assertEqual((rolled["EC-02"], rolled["EC-10"]),
                         ({"outcome": "not-run"}, {"outcome": "not-run"}))
        original["S02-AC-02"] = {"outcome": "fail"}
        rolled = VERIFY.closure_epic_outcomes(original, self.plan)
        self.assertEqual((rolled["EC-02"], rolled["EC-10"]),
                         ({"outcome": "fail"}, {"outcome": "fail"}))
        changed_plan = json.loads(json.dumps(self.plan))
        changed_plan["criteria"][0]["epic_criteria"] = ["EC-11", "EC-01"]
        with self.assertRaisesRegex(ValueError, "epic mapping"):
            VERIFY.closure_epic_outcomes(original, changed_plan)
        changed_plan = json.loads(json.dumps(self.plan))
        changed_plan["criteria"][-1]["epic_criteria"] = ["EC-08", "EC-09"]
        with self.assertRaisesRegex(ValueError, "epic mapping"):
            VERIFY.closure_epic_outcomes(original, changed_plan)
        original["S14-AC-04"] = {"outcome": "not-run"}
        self.assertEqual(VERIFY.closure_epic_outcomes(original, self.plan)["EC-11"],
                         {"outcome": "not-run"})

    def test_publish_requires_exact_sealed_pilot_pins_before_effects(self):
        import closure_receipt

        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        store = PrivateStore()
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            path = root / "receipt.json"
            path.write_text(json.dumps(receipt))
            path.chmod(0o600)
            with self.assertRaisesRegex(ValueError, "sealed pilot predecessor"):
                closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"], path)
            sealed = self.sealed_pilot(root)
            for field, value in (("run_id", "999"), ("definition_revision", "f" * 40),
                                 ("component_digests", {**self.pins["component_digests"], "gateway": "0" * 64})):
                changed = json.loads(json.dumps(receipt))
                changed["pilot"][field] = value
                path.write_text(json.dumps(changed))
                with self.subTest(field=field), self.assertRaisesRegex(ValueError, "sealed pilot predecessor"):
                    closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"], path)
                self.assertEqual(store.objects, {})
            path.write_text(json.dumps(receipt))
            sealed.write_text(json.dumps({"campaign_id": "foreign", **self.pins}))
            with self.assertRaisesRegex(ValueError, "sealed pilot predecessor"):
                closure_receipt.publish(store, root, "pilot-fixture", self.pins["source_revision"], path)
            self.assertEqual(store.objects, {})

    def test_private_closure_receipt_is_immutable_and_cli_verifies_same_digest(self):
        import closure_receipt

        receipt = VERIFY.closure_document(self.manifest, self.plan, self.reader())
        store = PrivateStore()
        revision = receipt["source_revision"]
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.sealed_pilot(root)
            path = root / "receipt.json"
            path.write_text(json.dumps(receipt))
            path.chmod(0o600)
            store.lose_ack = True
            digest = closure_receipt.publish(store, root, "pilot-fixture", revision, path)
            key = store._key("pilot-fixture", revision, "closure-incomplete")
            sealed = store.objects[key]
            self.assertEqual(digest, hashlib.sha256(sealed).hexdigest())
            self.assertEqual(closure_receipt.verify(store, root, "pilot-fixture", revision), (receipt, digest))
            fresh_store = PrivateStore()
            fresh_store.objects = store.objects
            with tempfile.TemporaryDirectory() as other_directory:
                other_root = Path(other_directory)
                with self.assertRaisesRegex(ValueError, "sealed pilot predecessor"):
                    closure_receipt.verify(fresh_store, other_root, "pilot-fixture", revision)
                self.sealed_pilot(other_root)
                self.assertEqual(closure_receipt.verify(fresh_store, Path(other_directory),
                                                        "pilot-fixture", revision), (receipt, digest))
            fresh_store.index_digest = "b" * 64
            with self.assertRaisesRegex(ValueError, "stored closure receipt differs"):
                closure_receipt.verify(fresh_store, root, "pilot-fixture", revision)
            self.assertEqual(closure_receipt.publish(store, root, "pilot-fixture", revision, path), digest)
            with patch.object(closure_receipt.checkpoint_store, "Store", return_value=store):
                results = []
                for action in ("publish", "verify"):
                    output = io.StringIO()
                    arguments = [action, "--config", str(path), "--root", str(root),
                                 "--campaign-id", "pilot-fixture", "--revision", revision]
                    if action == "publish":
                        arguments.extend(("--receipt", str(path)))
                    with redirect_stdout(output):
                        self.assertEqual(closure_receipt.main(arguments), 0)
                    results.append(json.loads(output.getvalue()))
                self.assertEqual(results, [{"scope": "incomplete-closure-readback", "sha256": digest}] * 2)
            store.objects[key] = sealed + b" "
            with self.assertRaisesRegex(ValueError, "stored closure receipt differs"):
                closure_receipt.verify(store, root, "pilot-fixture", revision)
            store.objects[key] = sealed
            store.index_digest = "b" * 64
            with self.assertRaisesRegex(ValueError, "stored closure receipt differs"):
                closure_receipt.verify(store, root, "pilot-fixture", revision)
            store.index_digest = "a" * 64
            path.write_text(json.dumps({**receipt, "status": "accepted"}))
            with self.assertRaisesRegex(ValueError, "only a pinned incomplete"):
                closure_receipt.publish(store, root, "pilot-fixture", revision, path)


    def test_protected_workflow_keeps_artifact_finalizer_separate_from_closure(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        publisher, consumer = workflow.split("\n  closure-verify:\n")
        self.assertIn("needs: closure-receipt", consumer)
        self.assertEqual(workflow.count("ref: ${{ github.sha }}"), 4)
        self.assertNotIn("actions/upload-artifact", publisher.split("\n  closure-receipt:\n")[1])
        self.assertNotIn("closure-receipt.json", consumer)
        self.assertIn("if: inputs.action != 'closure'", workflow)
        evaluator = workflow.split("  closure-receipt:\n", 1)[1]
        self.assertLess(evaluator.index("checkpoint_store.py verify-final-index"),
                        evaluator.index("--phase closure"))
        self.assertIn("name: devlake-closure-incomplete-${{ github.run_id }}-${{ github.run_attempt }}", workflow)
        self.assertNotIn("complete_campaign.py", workflow)
        self.assertIn("closure_receipt.py publish", workflow)
        self.assertIn("closure_receipt.py verify", workflow)
        self.assertIn("path: ${{ runner.temp }}/closure-ack.json", workflow)
        self.assertNotIn("path: ${{ runner.temp }}/closure-receipt.json", workflow)
        self.assertIn("Refuse unverified closure", workflow)
        self.assertIn("run: exit 1", consumer)
        self.assertLess(consumer.index("checkpoint_store.py restore-final"),
                        consumer.index("closure_receipt.py verify"))

    def test_fresh_runner_digest_comparison_rejects_foreign_or_missing_ack(self):
        workflow = (SOURCE.parents[4] / ".github/workflows/insights-poc-finalize.yml").read_text()
        consumer = workflow.split("\n  closure-verify:\n")[1]
        command = next(line for line in consumer.splitlines() if "ack=json.load(" in line)
        script = command.split("python3 -c '", 1)[1].split("' \\", 1)[0]
        with tempfile.TemporaryDirectory() as directory:
            ack = Path(directory) / "ack.json"
            for scope, expected, success in (
                ("incomplete-closure-readback", "a" * 64, True),
                ("incomplete-closure-readback", "b" * 64, False),
                ("incomplete-closure-readback", "", False),
                ("accepted-closure", "a" * 64, False),
            ):
                ack.write_text(json.dumps({"scope": scope, "sha256": "a" * 64}))
                result = subprocess.run([sys.executable, "-c", script, str(ack)],
                                        env={**os.environ, "EXPECTED_RECEIPT_SHA256": expected},
                                        capture_output=True, text=True, check=False)
                self.assertEqual(result.returncode == 0, success, result.stderr)

if __name__ == "__main__":
    unittest.main()
