"""Protected finalizer execution records and independent native job readback."""

import copy
import datetime
import importlib
import json
import os
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


class FinalizerExecutionTests(CleanupFixture):
    def context(self, run_id, mode="manual"):
        return mock.patch.dict(os.environ, {
            "ADP_DEVLAKE_RECORD_EXECUTION": "true", "GITHUB_ACTIONS": "true",
            "GITHUB_RUN_ID": run_id, "GITHUB_RUN_ATTEMPT": "1", "GITHUB_JOB": "probe",
            "GITHUB_SHA": "c" * 40, "GITHUB_WORKFLOW_SHA": "c" * 40,
            "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/insights-poc-finalize.yml@refs/heads/main",
            "GITHUB_EVENT_NAME": "schedule" if mode == "scheduled" else "workflow_dispatch",
        })

    def complete_cleanup(self):
        with self.context("101"):
            self.finalize.probe("manual")
        with self.context("102", "scheduled"):
            self.finalize.probe("scheduled")
        self.denied = 1
        with self.context("103"), self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        self.record = copy.deepcopy(self.record)
        with self.context("104"):
            self.artifacts.run("manual")

    def test_protected_probes_and_cleanup_attempts_keep_execution_identity(self):
        self.complete_cleanup()
        for mode, run_id in (("manual", "101"), ("scheduled", "102")):
            context = self.record["probes"][mode].get("execution")
            self.assertIsNotNone(context, "protected finalizer job identity was discarded")
            self.assertEqual((context["run_id"], context["mode"]), (run_id, mode))
        history = self.record["artifacts"]["api"]["cleanup"]["executions"]
        self.assertEqual([entry["execution"]["run_id"] for entry in history], ["103", "104"])
        self.assertEqual([entry["outcome"] for entry in history], ["error", "absent"])
        self.assertEqual([entry["attempt"] for entry in history], [1, 2])

    def native_records(self):
        source = importlib.import_module("finalizer_execution")
        entries, _ = source.observations(self.record, datetime.datetime.now(datetime.timezone.utc))
        self.responses = {}
        for entry in entries:
            context = entry["execution"]
            started = source.instant(entry["started_at"]) - datetime.timedelta(seconds=1)
            finished = entry["finished_at"] or entry["started_at"]
            base = f"repos/aws-e/adp/actions/runs/{context['run_id']}/attempts/{context['run_attempt']}"
            self.responses[base] = {
                "id": int(context["run_id"]), "run_attempt": int(context["run_attempt"]),
                "head_sha": context["dispatch_revision"], "status": "completed",
                "repository": {"full_name": "aws-e/adp"}, "actor": {"login": context["actor"]},
                "event": "schedule" if context["mode"] == "scheduled" else "workflow_dispatch",
                "path": context["workflow"] + "@refs/heads/main",
            }
            self.responses[base + "/jobs?per_page=100"] = {"total_count": 1, "jobs": [{
                "id": int(context["run_id"]) + 1000, "run_id": int(context["run_id"]),
                "head_sha": context["dispatch_revision"], "status": "completed", "name": context["job"],
                "conclusion": "failure" if entry["outcome"] == "error" else "success",
                "runner_name": "controlled-runner", "started_at": started.isoformat(), "completed_at": finished,
            }]}

    def native_read(self, path):
        self.assertIn(path, self.responses)
        return json.dumps(self.responses[path], sort_keys=True).encode()

    def observed(self):
        source = importlib.import_module("infrastructure_source")
        return source.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                        inspect=self.artifacts.inspect_image, execution_request=self.native_read)

    def test_native_job_readback_reaches_cleanup_without_qualifying_s08(self):
        self.complete_cleanup()
        self.native_records()
        measured = self.observed()
        proof = measured["finalizer_execution"]
        self.assertEqual((proof["status"], proof["operation_count"], proof["missing_count"], proof["unknown_count"]),
                         ("complete", 4, 0, 0))
        self.assertEqual(proof["probe_modes"], ["manual", "scheduled"])
        self.assertEqual(proof["cleanup_modes"], ["manual"])
        self.assertEqual(importlib.import_module("shared_state_source").cleanup_outcome(measured), "not-run")
        self.assertEqual(self.observed(), measured)
        self.assertEqual(len(self.deletions), 2)
        self.assertNotIn("deletion_failures", self.record["artifacts"]["api"]["cleanup"])

    def test_native_foreign_or_unfinished_workflow_cannot_qualify_execution(self):
        self.complete_cleanup()
        self.native_records()
        baseline = copy.deepcopy(self.responses)
        key = "repos/aws-e/adp/actions/runs/104/attempts/1"
        for field, value in (("id", 999), ("run_attempt", 2), ("head_sha", "f" * 40),
                             ("status", "in_progress"), ("event", "push"),
                             ("repository", {"full_name": "foreign/repository"}),
                             ("repository", None), ("actor", None),
                             ("actor", {"login": "foreign"}), ("path", ".github/workflows/foreign.yml")):
            with self.subTest(field=field):
                self.responses = copy.deepcopy(baseline)
                self.responses[key][field] = value
                with self.assertRaisesRegex(ValueError, "native finalizer workflow"):
                    self.observed()

    def test_native_job_identity_interval_skip_and_truncation_are_rejected(self):
        self.complete_cleanup()
        self.native_records()
        baseline = copy.deepcopy(self.responses)
        key = "repos/aws-e/adp/actions/runs/104/attempts/1/jobs?per_page=100"
        for field, value in (("run_id", 999), ("head_sha", "f" * 40), ("name", "foreign"),
                             ("runner_name", None), ("conclusion", "skipped"), ("status", "queued"),
                             ("started_at", "2099-01-01T00:00:00Z"),
                             ("completed_at", "2000-01-01T00:00:00Z")):
            with self.subTest(field=field):
                self.responses = copy.deepcopy(baseline)
                self.responses[key]["jobs"][0][field] = value
                with self.assertRaisesRegex(ValueError, "native finalizer job"):
                    self.observed()
        self.responses = copy.deepcopy(baseline)
        self.responses[key]["total_count"] = 2
        with self.assertRaisesRegex(ValueError, "native finalizer workflow"):
            self.observed()
        self.responses[key]["jobs"] *= 2
        with self.assertRaisesRegex(ValueError, "native finalizer job"):
            self.observed()

    def test_changed_native_readback_is_refused(self):
        self.complete_cleanup()
        self.native_records()
        counts = {}

        def changed(path):
            counts[path] = counts.get(path, 0) + 1
            if counts[path] > 1:
                self.responses[path]["changed"] = True
            return self.native_read(path)

        with self.assertRaisesRegex(ValueError, "changed during readback"):
            importlib.import_module("finalizer_execution").observe(self.record, request=changed)

    def test_native_second_precision_does_not_reject_subsecond_completion(self):
        self.complete_cleanup()
        self.native_records()
        for path, response in self.responses.items():
            if "/jobs?" in path:
                job = response["jobs"][0]
                job["completed_at"] = datetime.datetime.fromisoformat(job["completed_at"]).replace(
                    microsecond=0).isoformat()
        self.assertEqual(self.observed()["finalizer_execution"]["status"], "complete")
        job = self.responses["repos/aws-e/adp/actions/runs/104/attempts/1/jobs?per_page=100"]["jobs"][0]
        job["completed_at"] = (datetime.datetime.fromisoformat(job["completed_at"]) -
                               datetime.timedelta(seconds=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "native finalizer job"):
            self.observed()

    def test_job_failure_does_not_erase_an_independently_verified_cleanup(self):
        self.complete_cleanup()
        self.native_records()
        self.responses["repos/aws-e/adp/actions/runs/104/attempts/1/jobs?per_page=100"]["jobs"][0]["conclusion"] = "failure"
        measured = self.observed()
        self.assertEqual(measured["states"], {"api": "absent"})
        self.assertEqual(importlib.import_module("shared_state_source").cleanup_outcome(measured), "not-run")

    def test_missing_legacy_or_unknown_attempts_never_become_complete(self):
        self.complete_cleanup()
        baseline = copy.deepcopy(self.record)
        self.record["probes"]["manual"].pop("execution")
        self.native_records()
        proof = self.observed()["finalizer_execution"]
        self.assertEqual((proof["status"], proof["missing_count"]), ("incomplete", 1))
        self.record = copy.deepcopy(baseline)
        self.record["artifacts"]["api"]["cleanup"]["executions"].pop(0)
        self.native_records()
        self.assertEqual(self.observed()["finalizer_execution"]["missing_count"], 1)
        self.record = copy.deepcopy(baseline)
        first = self.record["artifacts"]["api"]["cleanup"]["executions"][0]
        first.update(outcome="unknown", finished_at=None)
        self.native_records()
        proof = self.observed()["finalizer_execution"]
        self.assertEqual((proof["status"], proof["unknown_count"]), ("incomplete", 1))
        for probe in self.record["probes"].values():
            probe.pop("execution")
        self.record["artifacts"]["api"]["cleanup"].pop("executions")
        self.assertNotIn("finalizer_execution", self.observed())

    def test_saved_context_and_terminal_outcome_must_match_cleanup(self):
        self.complete_cleanup()
        baseline = copy.deepcopy(self.record)
        for field, value in (("source_revision", "f" * 40), ("mode", "invalid"), ("job", "foreign")):
            self.record = copy.deepcopy(baseline)
            self.record["artifacts"]["api"]["cleanup"]["executions"][-1]["execution"][field] = value
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "execution identity"):
                self.finalize.get_registered("finalizer", allow_expired=True)
        for field, value in (("attempt", 1), ("finished_at", None), ("outcome", "retained"),
                             ("started_at", "2000-01-01T00:00:00Z")):
            self.record = copy.deepcopy(baseline)
            self.record["artifacts"]["api"]["cleanup"]["executions"][-1][field] = value
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.finalize.get_registered("finalizer", allow_expired=True)

    def test_missing_protected_job_context_refuses_before_effects(self):
        for field, value in (("GITHUB_RUN_ID", ""), ("GITHUB_JOB", "foreign"),
                             ("GITHUB_WORKFLOW_SHA", "f" * 40), ("GITHUB_ACTIONS", "false")):
            with self.context("103"), mock.patch.dict(os.environ, {field: value}), self.assertRaises(ValueError):
                self.artifacts.run("manual", "failure")
            self.assertNotIn("finalization_requested", self.record)
            self.assertEqual(self.deletions, [])

    def test_lost_completion_acknowledgement_does_not_repeat_cleanup_or_execution(self):
        with self.context("101"):
            self.finalize.probe("manual")
        with self.context("102", "scheduled"):
            self.finalize.probe("scheduled")
        saved = self.finalize.save

        def lost_ack(scope, previous, record):
            saved(scope, previous, record)
            if record["artifacts"]["api"].get("receipt"):
                raise ValueError("completion acknowledgement lost")

        with self.context("103"), mock.patch.object(self.finalize, "save", side_effect=lost_ack), \
                self.assertRaisesRegex(ValueError, "acknowledgement lost"):
            self.artifacts.run("manual", "failure")
        self.assertNotIn("finalization_complete", self.record)
        with self.context("104"):
            self.artifacts.run("manual")
        history = self.record["artifacts"]["api"]["cleanup"]["executions"]
        self.assertEqual([(entry["attempt"], entry["execution"]["run_id"], entry["outcome"])
                          for entry in history], [(1, "103", "absent")])
        self.assertEqual(self.deletions, [("api", self.revision + "-api")])
        self.native_records()
        self.assertEqual(self.observed()["finalizer_execution"]["status"], "complete")

    def test_publication_failure_job_has_its_own_native_execution_identity(self):
        with self.context("101"):
            self.finalize.probe("manual")
        with self.context("102", "scheduled"):
            self.finalize.probe("scheduled")
        with self.context("103"), mock.patch.dict(os.environ, {
                "GITHUB_WORKFLOW_REF": "aws-e/adp/.github/workflows/devlake-poc.yml@refs/heads/main",
                "GITHUB_JOB": "finalize-on-publish-failure"}):
            self.artifacts.run("manual", "failure")
        self.native_records()
        self.assertEqual(self.observed()["finalizer_execution"]["cleanup_modes"], ["manual"])
        context = self.record["artifacts"]["api"]["cleanup"]["executions"][0]["execution"]
        self.assertEqual((context["workflow"], context["job"]),
                         (".github/workflows/devlake-poc.yml", "finalize-on-publish-failure"))

    def test_real_restart_retains_failed_attempt_and_records_new_job(self):
        with self.context("101"):
            self.finalize.probe("manual")
        with self.context("102", "scheduled"):
            self.finalize.probe("scheduled")
        self.denied = 1
        with self.context("103"), self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "state.json"
            path.write_text(json.dumps({"record": self.record, "images": self.images}))
            result = subprocess.run([sys.executable, "-c", textwrap.dedent("""
                import json
                import sys
                from pathlib import Path
                from modules.insights.tests.devlake_poc.test_finalizer_execution_source import FinalizerExecutionTests
                fixture = FinalizerExecutionTests()
                fixture.setUp()
                try:
                    state = json.loads(Path(sys.argv[1]).read_text())
                    fixture.record, fixture.images = state['record'], state['images']
                    with fixture.context('104'):
                        fixture.artifacts.run('manual')
                    fixture.native_records()
                    print(json.dumps({'record': fixture.record, 'measurement': fixture.observed()}))
                finally:
                    fixture.doCleanups()
                """), str(path)], capture_output=True, text=True, timeout=30,
                cwd=Path(__file__).resolve().parents[4])
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = json.loads(result.stdout)
        self.assertEqual(restored["measurement"]["finalizer_execution"]["status"], "complete")
        history = restored["record"]["artifacts"]["api"]["cleanup"]["executions"]
        self.assertEqual([(entry["attempt"], entry["execution"]["run_id"], entry["outcome"]) for entry in history],
                         [(1, "103", "error"), (2, "104", "absent")])

    def test_workflows_opt_in_without_changing_finalizer_authority(self):
        root = Path(__file__).resolve().parents[4]
        for workflow in ("insights-poc-finalize.yml", "devlake-poc.yml"):
            text = (root / ".github/workflows" / workflow).read_text()
            self.assertIn("ADP_DEVLAKE_RECORD_EXECUTION: 'true'", text)
            self.assertIn("environment: adp-devlake-finalizer", text)
        self.assertIn("python -m unittest modules.insights.tests.devlake_poc.test_finalizer_execution_source -v",
                      (root / ".github/workflows/devlake-poc.yml").read_text())
