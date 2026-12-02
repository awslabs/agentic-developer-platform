"""Actual report bytes, scoped provenance, replay and safe parser boundaries."""

import copy
import hashlib
import json
import tempfile
import unittest
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import httpx

from insights.adapters import ci_evidence, report_evidence
from insights.scripts.publish_ci_evidence import publish, publish_report


SHA = "a" * 40
TIME = "2026-11-01T10:00:00Z"
EXPECTED = {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
            "subject_sha": SHA, "run_id": "run-42", "run_attempt": 2, "job_id": "job-tests"}
SCOPE = {key: EXPECTED[key] for key in report_evidence.IDENTITY[:3]}
JUNIT = b'<testsuite><testcase name="first"><failure/></testcase><testcase name="first"/><testcase name="second"><skipped/></testcase></testsuite>'


def context(kind, content, **changes):
    return {**EXPECTED, "source_revision": "revision-1", "policy_revision": "policy-1",
            "produced_at": TIME, "test_source_time": TIME, "selection": ["first", "second", "unrun"],
            "tool": {"name": "fixture-runner", "version": "1.2.3", "config_revision": "config-r7"},
            "report": {"format": kind, "artifact_id": "report-1", "version_id": "v1",
                       "sha256": hashlib.sha256(content).hexdigest()}, **changes}


class ReportEvidenceTests(unittest.TestCase):
    def capture(self, kind, content, **changes):
        return report_evidence.capture(context(kind, content, **changes), content, expected=EXPECTED)

    def test_junit_retains_failed_then_passed_attempt_and_unrun_selection(self):
        document, raw = self.capture("junit", JUNIT)
        self.assertEqual([(item["test_id"], item["attempt"], item["outcome"]) for item in document["results"]],
                         [("first", 1, "failed"), ("first", 2, "passed"), ("second", 1, "skipped")])
        records = ci_evidence.normalize(document, **SCOPE)
        view = ci_evidence.query(records, SHA, tenant_id=EXPECTED["tenant_id"], project_id=EXPECTED["project_id"])
        self.assertEqual([item["test_ref"]["record_id"] for item in view["unrun"]], ["unrun"])
        self.assertEqual(raw[1], JUNIT)
        self.assertEqual(records[-1]["report_details"]["tool"]["config_revision"], "config-r7")
        self.assertFalse(any(item["record_type"] == "acceptance_assessment" for item in records))

    def test_surefire_retains_embedded_retry_failures(self):
        data = b'<testsuite><testcase name="first"><flakyFailure/><rerunError/></testcase></testsuite>'
        document, _ = self.capture("junit", data)
        self.assertEqual([r["outcome"] for r in document["results"]], ["failed", "error", "passed"])

    def test_code_coverage_formats_preserve_counts_without_test_or_acceptance_claims(self):
        fixtures = {
            "cobertura": b'<coverage lines-covered="8" lines-valid="10"/>',
            "coverage.py": b'{"meta":{"version":"7.10"},"totals":{"covered_lines":8,"num_statements":10}}',
            "lcov": b'SF:src/a.py\nDA:1,3\nDA:2,0\nLF:2\nLH:1\nend_of_record\n',
        }
        for kind, data in fixtures.items():
            with self.subTest(kind=kind):
                document, raw = self.capture(kind, data, selection=[])
                self.assertEqual(document["coverage"], {"covered": 1, "total": 2} if kind == "lcov" else {"covered": 8, "total": 10})
                records = ci_evidence.normalize(document, **SCOPE)
                self.assertEqual([r["record_type"] for r in records], ["source_evidence"])
                self.assertEqual(raw[1], data)
                self.assertNotIn("requirements_coverage", records[0])

    def test_lcov_deduplicates_same_source_lines_across_records(self):
        data = b'SF:a.py\nDA:1,0\nDA:2,1\nend_of_record\nSF:a.py\nDA:1,2\nend_of_record\n'
        document, _ = self.capture("lcov", data)
        self.assertEqual(document["coverage"], {"covered": 2, "total": 2})

    def test_zero_denominator_is_explicitly_unknown(self):
        document, _ = self.capture("coverage.py", b'{"totals":{"covered_lines":0,"num_statements":0}}')
        self.assertEqual(document["coverage"], {"covered": 0, "total": 0})
        records = ci_evidence.normalize(document, **SCOPE)
        view = ci_evidence.query(records, SHA, tenant_id=EXPECTED["tenant_id"], project_id=EXPECTED["project_id"])
        self.assertIn("coverage_denominator_unknown", view["gaps"])

    def test_sarif_and_gate_preserve_observations_without_creating_acceptance(self):
        sarif = b'{"version":"2.1.0","runs":[{"results":[{"ruleId":"R1","level":"error"},{"ruleId":"R2","level":"warning"}]}]}'
        document, _ = self.capture("sarif", sarif)
        self.assertEqual(document["report_details"]["security_findings"], {"error": 1, "warning": 1})
        gate = json.dumps({key: EXPECTED[key] for key in ("subject_sha", "run_id", "run_attempt", "job_id")} |
                          {"gate_id": "quality", "decision": "waived"}).encode()
        document, _ = self.capture("gate-decision", gate)
        records = ci_evidence.normalize(document, **SCOPE)
        self.assertEqual(records[0]["report_details"]["gate"], {"gate_id": "quality", "decision": "waived"})
        self.assertEqual([r["record_type"] for r in records], ["source_evidence"])

    def test_foreign_scope_and_wrong_native_run_are_rejected_before_parsing(self):
        for key in EXPECTED:
            with self.subTest(key=key):
                expected = {**EXPECTED, key: 3 if key == "run_attempt" else "foreign"}
                with self.assertRaisesRegex(ValueError, "identity mismatch"):
                    report_evidence.capture(context("junit", JUNIT), JUNIT, expected=expected)

    def test_incomplete_scanner_execution_is_not_a_zero_finding_result(self):
        for run in [{}, {"results": [], "invocations": [{"executionSuccessful": False}]}]:
            document, raw = self.capture("sarif", json.dumps({"version": "2.1.0", "runs": [run]}).encode())
            self.assertEqual(document["report_details"]["gaps"], ["report_incomplete"])
            self.assertNotIn("security_findings", document["report_details"])
            self.assertIsNone(raw)

    def test_wrong_gate_subject_is_a_gap_without_evidence(self):
        data = json.dumps({**EXPECTED, "subject_sha": "b" * 40, "gate_id": "quality", "decision": "passed"}).encode()
        document, raw = self.capture("gate-decision", data)
        self.assertIsNone(raw)
        self.assertEqual(document["report_details"]["gaps"], ["report_subject_mismatch"])
        self.assertNotIn("gate", document["report_details"])

    def test_unusable_reports_are_named_gaps_never_zeros(self):
        unsafe = b'<!DOCTYPE testsuite [<!ENTITY secret SYSTEM "file:///etc/passwd">]><testsuite>&secret;</testsuite>'
        cases = [("junit", unsafe, "unsafe_report"),
                 ("junit", b'<testsuite><testcase name="foreign"/></testsuite>', "report_selection_mismatch"),
                 ("junit", b'PK\x03\x04archive', "malformed_report"),
                 ("coverage.py", b'{"totals":{"covered_lines":3,"num_statements":2}}', "malformed_report"),
                 ("unknown", b'opaque', "unsupported_report")]
        for kind, data, reason in cases:
            with self.subTest(reason=reason):
                document, raw = self.capture(kind, data)
                self.assertEqual(document["report_details"]["gaps"], [reason])
                self.assertIsNone(raw)
                self.assertEqual(document["results"], [])
                self.assertNotIn("coverage", document)

    def test_missing_expired_mismatched_and_oversized_bytes_are_not_admitted(self):
        ctx = context("junit", JUNIT)
        cases = [(ctx, None, "report_missing"), (ctx, b'changed', "report_digest_mismatch"),
                 ({**ctx, "expires_at": TIME}, JUNIT, "report_expired")]
        for metadata, data, reason in cases:
            document, raw = report_evidence.capture(metadata, data, expected=EXPECTED,
                                                   now=datetime(2026, 11, 2, tzinfo=UTC))
            self.assertEqual(document["report_details"]["gaps"], [reason])
            self.assertIsNone(raw)
        with patch.object(report_evidence, "MAX_BYTES", 4):
            document, raw = self.capture("junit", JUNIT)
            self.assertEqual(document["report_details"]["gaps"], ["report_limit_exceeded"])
            self.assertIsNone(raw)

    def test_report_revisions_and_jobs_keep_distinct_provenance(self):
        first, _ = self.capture("junit", JUNIT)
        second = copy.deepcopy(first)
        second["report"]["version_id"] = "v2"
        second["report_details"]["descriptor"]["version_id"] = "v2"
        a = ci_evidence.normalize(first, **SCOPE)
        b = ci_evidence.normalize(second, **SCOPE)
        self.assertNotEqual(a[-1]["record_revision"], b[-1]["record_revision"])
        self.assertEqual(a[-1]["report"]["version_id"], "v1")

    def test_descriptor_substitution_and_results_on_a_gap_are_rejected(self):
        document, _ = self.capture("junit", JUNIT)
        document["report"]["sha256"] = "f" * 64
        with self.assertRaisesRegex(ValueError, "descriptor does not match"):
            ci_evidence.normalize(document, **SCOPE)
        document, _ = report_evidence.capture(context("junit", JUNIT), None, expected=EXPECTED)
        document["results"] = [{"test_id": "first", "attempt": 1, "outcome": "passed"}]
        with self.assertRaisesRegex(ValueError, "unavailable report"):
            ci_evidence.normalize(document, **SCOPE)

    def test_typed_lineage_records_remain_valid(self):
        from insights.schemas.validate import validate_record
        document, _ = self.capture("junit", JUNIT)
        for record in ci_evidence.normalize(document, **SCOPE):
            if record["record_type"] != "source_evidence":
                with self.subTest(kind=record["record_type"]):
                    self.assertEqual(validate_record(record, record["record_type"], "v2"), [])

    def test_publisher_copies_exact_bytes_and_preserves_replay_identity(self):
        document, raw = self.capture("junit", JUNIT)
        uploads, declarations = {}, []
        prefix = "/engineering-insights/v2/projects/project-a"
        receipt = {"admission_id": "admit-1", "state": "committed"}
        def respond(request):
            if request.method == "POST" and request.url.path.endswith("/upload-sessions"):
                declarations.append(json.loads(request.content))
                return httpx.Response(201, json={"session_id": "session-1", "destinations": [
                    f"{prefix}/upload-sessions/session-1/objects/{i}" for i in range(2)]})
            if request.method == "PUT":
                uploads[request.url.path] = request.content
                return httpx.Response(200)
            return httpx.Response(200, json=receipt)
        with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(respond)) as client:
            for _ in range(2):
                self.assertEqual(publish(document, base_url="https://admission.example", token="fixture",
                                         product_id="product-a", client=client, report_object=raw), receipt)
        self.assertEqual(uploads[f"{prefix}/upload-sessions/session-1/objects/1"], JUNIT)
        self.assertEqual(declarations[0], declarations[1])
        self.assertEqual(declarations[0]["objects"][1]["report"], raw[0])
        self.assertEqual(declarations[0]["objects"][1]["record_count"], 0)

    def test_publish_report_keeps_local_artifact_when_admission_fails(self):
        environment = {"INSIGHTS_CI_TENANT_ID": EXPECTED["tenant_id"], "INSIGHTS_CI_PROJECT_ID": EXPECTED["project_id"],
                       "INSIGHTS_CI_SOURCE_CONNECTION_ID": EXPECTED["source_connection_id"],
                       "GITHUB_SHA": SHA, "GITHUB_RUN_ID": EXPECTED["run_id"], "GITHUB_RUN_ATTEMPT": "2",
                       "GITHUB_JOB": EXPECTED["job_id"], "INSIGHTS_CI_ADMISSION_URL": "https://admission.example",
                       "INSIGHTS_CI_TOKEN": "fixture", "INSIGHTS_CI_PRODUCT_ID": "product-a"}
        with tempfile.TemporaryDirectory() as directory:
            path, metadata = Path(directory) / "junit.xml", Path(directory) / "metadata.json"
            path.write_bytes(JUNIT)
            metadata.write_text(json.dumps(context("junit", JUNIT)))
            with httpx.Client(base_url="https://admission.example", transport=httpx.MockTransport(
                    lambda request: httpx.Response(403))) as client:
                with self.assertRaises(httpx.HTTPStatusError):
                    publish_report(path, metadata, environment=environment, client=client)
            self.assertEqual(path.read_bytes(), JUNIT)

    def test_ci_cli_qualifies_repository_from_runner_not_artifact(self):
        from unittest.mock import patch
        from insights.scripts.publish_ci_evidence import publish_ci

        environment = {"INSIGHTS_CI_TENANT_ID": EXPECTED["tenant_id"],
                       "INSIGHTS_CI_PROJECT_ID": EXPECTED["project_id"],
                       "INSIGHTS_CI_SOURCE_CONNECTION_ID": EXPECTED["source_connection_id"],
                       "INSIGHTS_CI_POLICY_REVISION": "policy-1", "INSIGHTS_CI_PRODUCT_ID": "product-a",
                       "INSIGHTS_CI_ADMISSION_URL": "https://admission.example", "INSIGHTS_CI_TOKEN": "fixture",
                       "GITHUB_SHA": SHA, "GITHUB_RUN_ID": EXPECTED["run_id"],
                       "GITHUB_RUN_ATTEMPT": "2", "GITHUB_REPOSITORY_ID": "42"}
        report = {"subject_sha": SHA, "produced_at": TIME, "test_source_time": TIME,
                  "selection": ["first"], "results": [{"test_id": "first", "attempt": 1, "outcome": "passed"}]}
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "ci.json"
            path.write_text(json.dumps(report))
            with patch("insights.scripts.publish_ci_evidence.publish") as publish_mock:
                publish_ci(path, environment=environment)
                document = publish_mock.call_args.args[0]
                records = ci_evidence.normalize(document, **SCOPE)
                self.assertEqual({(row["source_system"], row["source_scope"]) for row in records},
                                 {("github", "42")})
                publish_ci(path, environment={key: value for key, value in environment.items()
                                               if key != "GITHUB_REPOSITORY_ID"})
                self.assertNotIn("source_scope", publish_mock.call_args.args[0])

    def test_report_cli_uses_runner_repository_and_rejects_conflicting_metadata(self):
        from unittest.mock import patch

        environment = {"INSIGHTS_CI_TENANT_ID": EXPECTED["tenant_id"],
                       "INSIGHTS_CI_PROJECT_ID": EXPECTED["project_id"],
                       "INSIGHTS_CI_SOURCE_CONNECTION_ID": EXPECTED["source_connection_id"],
                       "INSIGHTS_CI_ADMISSION_URL": "https://admission.example",
                       "INSIGHTS_CI_PRODUCT_ID": "product-a", "INSIGHTS_CI_TOKEN": "fixture",
                       "GITHUB_SHA": SHA, "GITHUB_RUN_ID": EXPECTED["run_id"],
                       "GITHUB_RUN_ATTEMPT": "2", "GITHUB_JOB": EXPECTED["job_id"],
                       "GITHUB_REPOSITORY_ID": "42"}
        with tempfile.TemporaryDirectory() as directory:
            path, metadata = Path(directory) / "report.xml", Path(directory) / "metadata.json"
            path.write_bytes(JUNIT)
            metadata.write_text(json.dumps(context("junit", JUNIT)))
            with patch("insights.scripts.publish_ci_evidence.publish") as publish_mock:
                publish_report(path, metadata, environment=environment)
                self.assertEqual(publish_mock.call_args.args[0]["source_scope"], "42")
                metadata.write_text(json.dumps(context("junit", JUNIT, source_scope="43")))
                with self.assertRaisesRegex(ValueError, "repository identity mismatch"):
                    publish_report(path, metadata, environment=environment)


if __name__ == "__main__":
    unittest.main()
