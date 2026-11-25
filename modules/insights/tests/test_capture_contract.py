"""SCN-01/02/03: real mounted admission and independent persisted readback."""

import hashlib
import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import patch

import test_admission_contract as _admission

BASE = _admission.BASE
OTHER_PROJECT = _admission.OTHER_PROJECT
PRODUCT = _admission.PRODUCT
PROJECT = _admission.PROJECT
SOURCE = _admission.SOURCE
TENANT = _admission.TENANT


INSIGHTS = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(INSIGHTS.parent))
sys.path.insert(0, str(INSIGHTS / "schemas"))
from insights.adapters import ci_evidence, requirements
from insights.scripts import publish_ci_evidence as publisher
from insights.scripts.publish_ci_evidence import encoded, publish, run_tests
from validate import validate_record


SHA1 = "a" * 40
SHA2 = "b" * 40
TIME = "2026-10-10T10:00:00Z"
REPORT = {"artifact_id": "ci-report", "version_id": "1", "sha256": "c" * 64}
SNAPSHOT = {"artifact_id": "frozen-7299-export", "version_id": "R1", "sha256": "d" * 64}


def source(kind, revision):
    return {"schema_version": "source-evidence-v1", "kind": kind,
            "tenant_id": TENANT, "project_id": PROJECT, "source_connection_id": SOURCE,
            "source_revision": revision, "policy_revision": "policy-fixed-1", "produced_at": TIME}


def requirement(revision="R1"):
    return {**source("requirements", revision), "source_contract": "frozen-7299-fixture",
            "story": {"id": "issue-42", "title": "Sample story", "brief": "A bounded fixture",
                      "source_url": "https://example.org/issues/42", "updated_at": TIME,
                      "state": "open", "snapshot": {**SNAPSHOT, "version_id": revision}},
            "criteria": [{"key": "AC-01", "text": "Preserve the actual outcome",
                          "scenarios": [{"key": "SCN-01", "name": "Run CI", "action": "Run selected cases",
                                         "expected_result": "Actual results only"}]}]}


def ci(subject=SHA1, run_attempt=1):
    return {**source("ci", subject), "subject_sha": subject,
            "test_source_time": TIME,
            "run_id": "run-42", "run_attempt": run_attempt, "report": REPORT,
            "selection": ["t1", "t2", "t3"],
            "results": [{"test_id": "t1", "attempt": 1, "outcome": "failed"},
                        {"test_id": "t1", "attempt": 2, "outcome": "passed"},
                        {"test_id": "t2", "attempt": 1, "outcome": "passed"}],
            "coverage": {"covered": 8, "total": 10}}


class LocalClient:
    def __init__(self, fixture):
        self.fixture = fixture

    def post(self, path, json=None):
        return self.fixture.request("POST", path, json_body=json)

    def put(self, path, content):
        return self.fixture.request("PUT", path, content=content)

    def get(self, path):
        return self.fixture.request("GET", path)


class CaptureContractTests(unittest.TestCase):
    def setUp(self):
        self.fixture = _admission.AdmissionContractTests("test_native_sources_require_verified_registry_ingestion")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.client = LocalClient(self.fixture)

    def publish(self, document):
        receipt = publish(document, base_url="https://insights.example.org", token="accepted",
                          product_id=PRODUCT, client=self.client)
        manifest = self.fixture.manifest(receipt["admission_id"])[0]
        content = self.fixture.storage._file(manifest["objects"][0]["key"]).read_bytes()
        self.assertEqual(hashlib.sha256(content).hexdigest(), manifest["objects"][0]["sha256"])
        self.assertEqual(len(content.splitlines()), manifest["record_count"])
        self.assertEqual(manifest["source_revision"], document["source_revision"])
        self.assertEqual(manifest["policy_revision"], document["policy_revision"])
        return receipt, [json.loads(line) for line in content.splitlines()]

    def test_case_01(self):
        requirement_receipt, req_records = self.publish(requirement())
        ci_receipt, ci_records = self.publish(ci())
        self.assertNotEqual(requirement_receipt["admission_id"], ci_receipt["admission_id"])
        self.assertEqual({item["record_revision"] for item in req_records}, {"R1"})
        self.assertEqual({item["source_system"] for item in req_records}, {"frozen-7299-fixture"})
        self.assertEqual(next(item["source_revision"] for item in ci_records
                              if item["record_type"] == "test_run"), SHA1)
        self.assertEqual([item["outcome"] for item in ci_records
                          if item["record_type"] == "test_result"], ["failed", "passed", "passed"])
        self.assertEqual(len([item for item in ci_records if item["record_type"] == "run_test"]), 3)
        self.assertEqual(self.query(ci_records, SHA1)["coverage"], [{"covered": 8, "total": 10}])
        self.assertEqual([item["record_id"] for item in self.query(ci_records, SHA1)["unrun"]], ["run-42/1/t3"])
        self.assertEqual(len(self.query(ci_records, SHA1)["results"]), 3)
        self.assertIn("native_requirements_export_missing", self.query(ci_records, SHA1)["gaps"])
        self.assertNotIn("acceptance_assessment", [item["record_type"] for item in req_records + ci_records])
        for record in req_records + ci_records:
            if record["record_type"] != "source_evidence":
                self.assertEqual(validate_record(record, record["record_type"], "v2"), [], record)
        self.assertEqual(req_records[0]["source_snapshot"], SNAPSHOT)

    def test_case_02(self):
        _, original = self.publish(ci())
        absent = self.query(original, SHA2)
        self.assertEqual((absent["runs"], absent["results"], absent["coverage"]), ([], [], []))
        self.assertIsNone(absent["production_deployments"])
        self.assertIsNone(absent["restored_incidents"])
        self.assertIn("ci_producer_missing", absent["gaps"])
        _, mismatched = self.publish(ci(SHA2, run_attempt=2))
        self.assertEqual(len(self.query(original + mismatched, SHA1)["runs"]), 1)
        self.assertEqual(len(self.query(original + mismatched, SHA1)["results"]), 3)
        unreported = ci(SHA1, run_attempt=3)
        unreported["results"] = []
        repeated = ci_evidence.normalize(unreported, tenant_id=TENANT, project_id=PROJECT,
                                         source_connection_id=SOURCE)
        self.assertEqual(len(self.query(original + repeated, SHA1)["unrun"]), 4)
        self.assertTrue(all(result["record_revision"].startswith(SHA1 + "/")
                            for result in self.query(original + mismatched, SHA1)["results"]))
        self.assertEqual(self.query(original + mismatched, SHA2)["coverage"],
                         [{"covered": 8, "total": 10}])
        self.assertIn("incident_restoration_missing", self.query(original, SHA1)["gaps"])
        self.assertIn("deployment_missing", self.query(original, SHA1)["gaps"])
        self.assertIn("test_results_missing", self.query(original, SHA1)["gaps"])
        self.assertIsNone(self.query(original, SHA1)["production_deployments"])
        self.assertIsNone(self.query(original, SHA1)["restored_incidents"])
        self.assertIn("ci_producer_missing", self.query(original, "f" * 40)["gaps"])
        incomplete = ci()
        incomplete.pop("coverage")
        incomplete["deployment"] = {"environment": "development"}
        incomplete["incident"] = {"restored_at": None}
        self.assertIn("coverage_missing", self.query(ci_evidence.normalize(
            incomplete, tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE), SHA1)["gaps"])
        self.assertEqual(self.query(ci_evidence.normalize(
            incomplete, tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE), SHA1)["production_deployments"], 0)
        foreign_records = [{**item, "project_id": OTHER_PROJECT} for item in original]
        self.assertIn("ci_producer_missing", self.query(foreign_records, SHA1)["gaps"])

        forged = requirement()
        forged["project_id"] = OTHER_PROJECT
        with self.assertRaises(ValueError):
            requirements.normalize(forged, tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE)
        forged_records = ci_evidence.normalize(ci(), tenant_id=TENANT, project_id=PROJECT,
                                               source_connection_id=SOURCE)
        forged_records[0]["project_id"] = OTHER_PROJECT
        raw_forged = encoded(forged_records)
        forged_payload = _admission.declaration(raw_forged)
        forged_payload["idempotency_key"] = "forged-project"
        forged_session = self.fixture.start(raw_forged, payload=forged_payload)
        self.assertEqual(forged_session.status_code, 201)
        self.fixture.uploaded(forged_session, raw_forged)
        forged_session_id = forged_session.json()["session_id"]
        self.assertEqual(self.fixture.request("POST", BASE + f"/upload-sessions/{forged_session_id}/finalize").status_code, 403)
        self.assertIsNone(self.fixture.manifest(forged_session_id))
        foreign = ci_evidence.normalize(ci(), tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE)
        foreign[0]["references"] = [{"tenant_id": TENANT, "project_id": OTHER_PROJECT,
                                      "source_connection_id": SOURCE, "record_id": "foreign"}]
        raw = encoded(foreign)
        payload = _admission.declaration(raw)
        payload["idempotency_key"] = "foreign-nested"
        session = self.fixture.start(raw, payload=payload)
        self.assertEqual(session.status_code, 201)
        self.fixture.uploaded(session, raw)
        session_id = session.json()["session_id"]
        response = self.fixture.request("POST", BASE + f"/upload-sessions/{session_id}/finalize")
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.fixture.manifest(session_id))
        self.assertEqual(self.fixture.request("GET", BASE + f"/admissions/{session_id}").status_code, 404)
        self.assertEqual(self.fixture.request("GET", BASE + f"/admissions/{forged_session_id}").status_code, 404)

    def test_case_03(self):
        r1, old = self.publish(requirement())
        ci_receipt, attempts = self.publish(ci())
        self.assertEqual([item["attempt"] for item in attempts if item["record_type"] == "test_result"], [1, 2, 1])
        old_manifest = self.fixture.manifest(r1["admission_id"])[0]
        ci_manifest = self.fixture.manifest(ci_receipt["admission_id"])[0]
        expected_r1 = encoded(requirements.normalize(requirement(), tenant_id=TENANT,
                                                      project_id=PROJECT, source_connection_id=SOURCE))
        expected_ci = encoded(ci_evidence.normalize(ci(), tenant_id=TENANT,
                                                    project_id=PROJECT, source_connection_id=SOURCE))
        self.assertEqual(old_manifest["objects"][0]["sha256"], hashlib.sha256(expected_r1).hexdigest())
        self.assertEqual(ci_manifest["objects"][0]["sha256"], hashlib.sha256(expected_ci).hexdigest())
        def producer_key(document):
            identity = [document["kind"], SOURCE, document["source_revision"]]
            if document["kind"] == "ci":
                identity.extend([document["subject_sha"], document["run_id"], document["run_attempt"]])
            return hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()

        for document, receipt in ((requirement(), r1), (ci(), ci_receipt)):
            expected_session = hashlib.sha256(json.dumps([TENANT, PROJECT, "example-publisher", producer_key(document)],
                                                        separators=(",", ":")).encode()).hexdigest()
            self.assertEqual(receipt["admission_id"], expected_session)
        next_attempt = ci(run_attempt=2)

        class LostResponseClient(LocalClient):
            def post(self, path, json=None):
                response = super().post(path, json=json)
                if path.endswith("/finalize") and response.status_code == 201:
                    raise ConnectionError("finalize response lost after commit")
                return response

        with self.assertRaisesRegex(ConnectionError, "response lost"):
            publish(next_attempt, base_url="https://insights.example.org", token="accepted",
                    product_id=PRODUCT, client=LostResponseClient(self.fixture))
        lost_session = hashlib.sha256(json.dumps([TENANT, PROJECT, "example-publisher", producer_key(next_attempt)],
                                                 separators=(",", ":")).encode()).hexdigest()
        lost_manifest = self.fixture.manifest(lost_session)[0]
        self.assertEqual(lost_manifest["objects"][0]["sha256"], hashlib.sha256(encoded(
            ci_evidence.normalize(next_attempt, tenant_id=TENANT, project_id=PROJECT,
                                  source_connection_id=SOURCE))).hexdigest())
        self.fixture.restart()
        self.assertEqual(r1, self.publish(requirement())[0])
        self.assertEqual(ci_receipt, self.publish(ci())[0])
        self.assertEqual(self.publish(next_attempt)[0], lost_manifest["receipt"])
        self.assertEqual(self.fixture.manifest(lost_session)[0], lost_manifest)
        r2, newer = self.publish(requirement("R2"))
        self.assertNotEqual(r1["admission_id"], r2["admission_id"])
        self.assertNotEqual(old_manifest["objects"][0]["sha256"],
                            self.fixture.manifest(r2["admission_id"])[0]["objects"][0]["sha256"])
        self.assertEqual(self.fixture.manifest(r1["admission_id"])[0]["record_count"], len(old))
        self.assertEqual(self.fixture.manifest(ci_receipt["admission_id"])[0]["record_count"], len(attempts))
        self.assertEqual(self.fixture.storage._file(ci_manifest["objects"][0]["key"]).read_bytes(), expected_ci)
        self.assertEqual(self.fixture.storage._file(old_manifest["objects"][0]["key"]).read_bytes(), expected_r1)
        self.assertEqual(self.fixture.manifest(r1["admission_id"])[0], old_manifest)
        self.assertEqual(self.fixture.manifest(ci_receipt["admission_id"])[0], ci_manifest)
        r2_manifest = self.fixture.manifest(r2["admission_id"])[0]
        self.assertEqual(self.fixture.storage._file(r2_manifest["objects"][0]["key"]).read_bytes(), encoded(
            requirements.normalize(requirement("R2"), tenant_id=TENANT,
                                   project_id=PROJECT, source_connection_id=SOURCE)))
        self.assertEqual({item["record_revision"] for item in newer}, {"R2"})
        conflict = requirement()
        conflict["criteria"][0]["text"] = "Changed without a new revision"
        with self.assertRaises(Exception):
            self.publish(conflict)
        self.assertEqual(self.fixture.manifest(r1["admission_id"])[0]["receipt"], r1)

    def test_ci_producer_pins_report_bytes_run_and_attempt(self):
        with tempfile.TemporaryDirectory() as directory:
            report_path = Path(directory) / "ci-report.json"
            data = {"produced_at": TIME, "subject_sha": SHA1, "test_source_time": TIME, "selection": ["t1", "t2"],
                    "fixture_results": [{"fixture_id": "setUpClass (Example)", "outcome": "error"}],
                    "results": [{"test_id": "t1", "attempt": 1, "outcome": "failed"}]}
            report_path.write_text(json.dumps(data))
            environment = {"GITHUB_SHA": SHA1, "GITHUB_RUN_ID": "run-42", "GITHUB_RUN_ATTEMPT": "2",
                           "INSIGHTS_CI_TENANT_ID": TENANT, "INSIGHTS_CI_PROJECT_ID": PROJECT,
                           "INSIGHTS_CI_SOURCE_CONNECTION_ID": SOURCE, "INSIGHTS_CI_POLICY_REVISION": "policy-fixed-1",
                           "INSIGHTS_CI_ADMISSION_URL": "https://insights.example.org",
                           "INSIGHTS_CI_TOKEN": "accepted", "INSIGHTS_CI_PRODUCT_ID": PRODUCT}
            with patch.object(publisher, "publish", return_value={"admission_id": "fixed"}) as call:
                self.assertEqual(publisher.publish_ci(report_path, environment=environment)["admission_id"], "fixed")
            produced = call.call_args.args[0]
            self.assertEqual((produced["run_id"], produced["run_attempt"], produced["subject_sha"]),
                             ("run-42", 2, SHA1))
            self.assertEqual(produced["report"]["sha256"], hashlib.sha256(report_path.read_bytes()).hexdigest())
            self.assertEqual(produced["results"], data["results"])
            self.assertEqual(produced["selection"], data["selection"])
            self.assertEqual(produced["test_source_time"], TIME)
            self.assertEqual(produced["fixture_results"], data["fixture_results"])
            with self.assertRaisesRegex(ValueError, "subject does not match"), patch.object(publisher, "publish") as call:
                publisher.publish_ci(report_path, environment={**environment, "GITHUB_SHA": SHA2})
            call.assert_not_called()
            workflow = Path(__file__).resolve().parents[3] / ".github/workflows/insights-ci.yml"
            text = workflow.read_text()
            self.assertIn('publish_ci_evidence.py run-tests "$RUNNER_TEMP/insights-tests.json"', text)
            self.assertIn('publish_ci_evidence.py publish "$RUNNER_TEMP/insights-tests.json"', text)
            self.assertIn('uses: ./.github/actions/upload-ci-evidence-s3', text)
            self.assertLess(text.index('publish_ci_evidence.py run-tests'),
                            text.index('uses: ./.github/actions/upload-ci-evidence-s3'))
            self.assertLess(text.index('uses: ./.github/actions/upload-ci-evidence-s3'),
                            text.index('publish_ci_evidence.py publish'))
            self.assertIn("vars.INSIGHTS_CI_PUBLISH_ENABLED == 'true'", text)

    def test_ci_runner_records_actual_failure_and_selection(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "report.json"
            class Failing(unittest.TestCase):
                def test_failure(self):
                    self.fail("measured failure")

            with patch.object(publisher, "REQUIRED_SOURCE_SCENARIOS", {}), patch.object(unittest.defaultTestLoader, "discover", return_value=unittest.defaultTestLoader.loadTestsFromTestCase(Failing)), redirect_stderr(io.StringIO()):
                self.assertFalse(run_tests(destination))
            report = json.loads(destination.read_text())
            self.assertEqual(report["results"][0]["outcome"], "failed")
            self.assertEqual(report["selection"], [report["results"][0]["test_id"]])

    def test_ci_requires_discovered_and_passing_deployment_scenarios(self):
        expected = {
            "SCN-01": "test_deployment_evidence.DeploymentEvidenceTests.test_observed_attempts",
            "SCN-02": "test_deployment_evidence.DeploymentEvidenceTests.test_incomplete_evidence",
            "SCN-03": "test_deployment_evidence.DeploymentEvidenceTests.test_denied_evidence",
            "SCN-04": "test_deployment_evidence.DeploymentEvidenceTests.test_replay_correction",
        }
        self.assertEqual(publisher.REQUIRED_DEPLOYMENT_SCENARIOS, expected)

        class SelectedDeploymentCases(unittest.TestCase):
            def test_observed_attempts(self):
                pass

            def test_incomplete_evidence(self):
                pass

            def test_denied_evidence(self):
                pass

            def test_replay_correction(self):
                pass

        selected = unittest.defaultTestLoader.getTestCaseNames(SelectedDeploymentCases)
        scenarios = {key: SelectedDeploymentCases(name).id()
                     for key, name in zip(expected, ("test_observed_attempts", "test_incomplete_evidence",
                                                     "test_denied_evidence", "test_replay_correction"))}
        selection = list(scenarios.values())
        outcomes = dict.fromkeys(selection, "passed")
        with patch.object(publisher, "REQUIRED_DEPLOYMENT_SCENARIOS", scenarios):
            self.assertTrue(publisher.deployment_scenarios_pass(selection, outcomes))
            for test_id in selection:
                self.assertFalse(publisher.deployment_scenarios_pass(
                    [case for case in selection if case != test_id], outcomes))
                self.assertFalse(publisher.deployment_scenarios_pass(
                    selection, {**outcomes, test_id: "skipped"}))

            with tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "report.json"
                with patch.object(publisher, "REQUIRED_SOURCE_SCENARIOS", {}):
                    for test_id in selection:
                        suite = unittest.TestSuite(SelectedDeploymentCases(name) for name in selected
                                                   if SelectedDeploymentCases(name).id() != test_id)
                        with patch.object(unittest.defaultTestLoader, "discover", return_value=suite):
                            with self.assertRaisesRegex(ValueError, "required deployment scenarios not discovered"):
                                run_tests(destination, require_deployment_scenarios=True)

                    with patch.object(SelectedDeploymentCases, "test_denied_evidence",
                                      unittest.skip("unavailable")(SelectedDeploymentCases.test_denied_evidence)):
                        suite = unittest.defaultTestLoader.loadTestsFromTestCase(SelectedDeploymentCases)
                        with patch.object(unittest.defaultTestLoader, "discover", return_value=suite), redirect_stderr(io.StringIO()):
                            self.assertFalse(run_tests(destination, require_deployment_scenarios=True))
                    report = json.loads(destination.read_text())
                    self.assertEqual(next(row["outcome"] for row in report["results"]
                                          if row["test_id"] == scenarios["SCN-03"]), "skipped")

    def test_cli_requires_report_and_deployment_contracts_together(self):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "report.json"
            for successful, expected_exit in ((True, 0), (False, 1)):
                with self.subTest(successful=successful), patch.object(
                        publisher, "run_tests", return_value=successful) as runner, patch.object(
                        sys, "argv", ["publish_ci_evidence.py", "run-tests", str(destination)]):
                    self.assertEqual(publisher.main(), expected_exit)
                    runner.assert_called_once_with(destination, require_report_scenario=True,
                                                   require_report_contracts=True,
                                                   require_deployment_scenarios=True,
                                                   require_native_scenarios=True)

    def test_source_collision_does_not_complete_another_sources_selection(self):
        completed = {**ci(), "selection": ["t1"],
                     "results": [{"test_id": "t1", "attempt": 1, "outcome": "passed"}]}
        unrun = {**completed, "source_connection_id": "another-ci-source", "results": []}
        records = []
        for document in (completed, unrun):
            records.extend(ci_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT,
                                                source_connection_id=document["source_connection_id"]))
        result = self.query(records, SHA1)
        self.assertEqual([item["source_connection_id"] for item in result["unrun"]], ["another-ci-source"])
        self.assertIn("test_results_missing", result["gaps"])

    def test_definitions_are_byte_identical_across_runs_and_report_times(self):
        _, first = self.publish(ci())
        later = {**ci(run_attempt=2), "produced_at": "2026-10-11T12:00:00Z"}
        _, second = self.publish(later)
        later_run = {**later, "run_id": "run-43", "produced_at": "2026-10-12T12:00:00Z"}
        _, third = self.publish(later_run)
        definitions = [encoded([item for item in records if item["record_type"] == "test_definition"])
                       for records in (first, second, third)]
        self.assertEqual(definitions[0], definitions[1])
        self.assertEqual(definitions[0], definitions[2])
        for records, document in ((second, later), (third, later_run)):
            for record in records:
                expected_time = TIME if record["record_type"] == "test_definition" else document["produced_at"]
                self.assertEqual(record["event_time"], expected_time)
                self.assertEqual(record["ingested_at"], expected_time)

    def test_workflow_attempts_have_distinct_logical_execution_identities(self):
        records = []
        for attempt, outcome in ((1, "failed"), (2, "passed")):
            document = {**ci(run_attempt=attempt), "selection": ["t1"],
                        "results": [{"test_id": "t1", "attempt": 1, "outcome": outcome}]}
            _, admitted = self.publish(document)
            records.extend(admitted)
        for record_type in ("test_run", "run_test", "test_result", "source_evidence"):
            identities = {(item["tenant_id"], item["project_id"], item["source_connection_id"],
                           item["record_type"], item["record_id"]): item
                          for item in records if item["record_type"] == record_type}
            self.assertEqual(len(identities), 2, record_type)
        result = self.query(records, SHA1)
        self.assertEqual([item["source_run_id"] for item in result["runs"]], ["run-42", "run-42"])
        self.assertEqual([item["source_attempt"] for item in result["runs"]], [1, 2])
        self.assertEqual([item["outcome"] for item in result["results"]], ["failed", "passed"])
        self.assertEqual(result["unrun"], [])

    def run_and_admit(self, suite):
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "report.json"
            with patch.object(publisher, "REQUIRED_SOURCE_SCENARIOS", {}), patch.object(unittest.defaultTestLoader, "discover", return_value=suite), redirect_stderr(io.StringIO()):
                successful = run_tests(destination)
            report = json.loads(destination.read_text())
            _, records = self.publish({**ci(), **report})
        return successful, report, records

    def test_runner_preserves_class_fixture_error_without_executed_tests(self):
        class FixtureError(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise RuntimeError("fixture unavailable")

            def test_unrun(self):
                self.fail("must not run")

        successful, report, records = self.run_and_admit(unittest.defaultTestLoader.loadTestsFromTestCase(FixtureError))
        self.assertFalse(successful)
        self.assertEqual(report["results"], [])
        self.assertEqual(report["fixture_results"][0]["outcome"], "error")
        self.assertIn("setUpClass", report["fixture_results"][0]["fixture_id"])
        self.assertEqual(next(item["fixture_results"] for item in records
                              if item["record_type"] == "source_evidence"), report["fixture_results"])
        result = self.query(records, report.get("subject_sha", SHA1))
        self.assertEqual(len(result["unrun"]), 1)
        self.assertIn("test_results_missing", result["gaps"])

    def test_runner_aggregates_subtests_under_planned_test_identity(self):
        class Subtests(unittest.TestCase):
            def test_failed(self):
                with self.subTest(case="failed"):
                    self.fail("measured failure")
                with self.subTest(case="skipped"):
                    self.skipTest("not available")

            def test_skipped(self):
                with self.subTest(case="skipped"):
                    self.skipTest("not available")
                with self.subTest(case="passed"):
                    self.assertTrue(True)

            def test_error(self):
                with self.subTest(case="error"):
                    raise RuntimeError("measured error")
                with self.subTest(case="failed"):
                    self.fail("measured failure")

            def test_passed(self):
                with self.subTest(case="passed"):
                    self.assertTrue(True)

        successful, report, records = self.run_and_admit(unittest.defaultTestLoader.loadTestsFromTestCase(Subtests))
        self.assertFalse(successful)
        self.assertEqual({item["test_id"] for item in report["results"]}, set(report["selection"]))
        self.assertEqual({item["test_id"].rsplit(".", 1)[-1]: item["outcome"] for item in report["results"]},
                         {"test_failed": "failed", "test_skipped": "skipped", "test_error": "error", "test_passed": "passed"})
        self.assertEqual(report["fixture_results"], [])
        self.assertEqual(self.query(records, report.get("subject_sha", SHA1))["unrun"], [])

    def test_runner_preserves_expected_failure_after_passing_subtest(self):
        class ExpectedFailures(unittest.TestCase):
            @unittest.expectedFailure
            def test_failed(self):
                with self.subTest(case="passed"):
                    self.assertTrue(True)
                with self.subTest(case="failed"):
                    self.fail("expected assertion failure")

            @unittest.expectedFailure
            def test_error(self):
                with self.subTest(case="passed"):
                    self.assertTrue(True)
                with self.subTest(case="error"):
                    raise RuntimeError("expected runtime error")

        successful, report, records = self.run_and_admit(unittest.defaultTestLoader.loadTestsFromTestCase(ExpectedFailures))
        self.assertTrue(successful)
        self.assertEqual({item["test_id"] for item in report["results"]}, set(report["selection"]))
        self.assertEqual({item["test_id"].rsplit(".", 1)[-1]: item["outcome"] for item in report["results"]},
                         {"test_failed": "failed", "test_error": "error"})
        self.assertEqual(report["fixture_results"], [])
        self.assertEqual([item["outcome"] for item in records if item["record_type"] == "test_result"],
                         ["error", "failed"])
        self.assertEqual(self.query(records, report["subject_sha"])["unrun"], [])
        self.assertNotIn("acceptance_assessment", [item["record_type"] for item in records])

    def test_runner_preserves_fixture_skip_and_teardown_error(self):
        class FixtureSkip(unittest.TestCase):
            @classmethod
            def setUpClass(cls):
                raise unittest.SkipTest("fixture unavailable")

            def test_unrun(self):
                self.fail("must not run")

        class TeardownError(unittest.TestCase):
            @classmethod
            def tearDownClass(cls):
                raise RuntimeError("fixture cleanup failed")

            def test_passed(self):
                self.assertTrue(True)

        suite = unittest.TestSuite(unittest.defaultTestLoader.loadTestsFromTestCase(case)
                                   for case in (FixtureSkip, TeardownError))
        successful, report, records = self.run_and_admit(suite)
        self.assertFalse(successful)
        self.assertEqual([item["outcome"] for item in report["fixture_results"]], ["skipped", "error"])
        self.assertEqual([item["outcome"] for item in report["results"]], ["passed"])
        self.assertEqual(len(self.query(records, report["subject_sha"])["unrun"]), 1)

    def test_runner_records_immutable_git_source_metadata(self):
        class Passing(unittest.TestCase):
            def test_passed(self):
                self.assertTrue(True)

        with patch.object(publisher.subprocess, "check_output", return_value=f"{SHA1}\n0\n") as call:
            successful, report, _ = self.run_and_admit(unittest.defaultTestLoader.loadTestsFromTestCase(Passing))
        self.assertTrue(successful)
        self.assertEqual(report["subject_sha"], SHA1)
        self.assertEqual(report["test_source_time"], "1970-01-01T00:00:00Z")
        call.assert_called_once_with(["git", "show", "-s", "--format=%H%n%ct", "HEAD"], cwd=INSIGHTS, text=True)

    def test_ci_requires_immutable_test_source_time(self):
        document = ci()
        document.pop("test_source_time")
        with self.assertRaisesRegex(ValueError, "invalid source evidence"):
            ci_evidence.normalize(document, tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE)

    def query(self, records, subject):
        return ci_evidence.query(records, subject, tenant_id=TENANT, project_id=PROJECT)


if __name__ == "__main__":
    unittest.main()
