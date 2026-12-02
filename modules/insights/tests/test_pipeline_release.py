"""Fixture-only tests for the product-stage release evidence checker."""

import copy
import importlib.util
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/verify_pipeline_release.py"
SPEC = importlib.util.spec_from_file_location("verify_pipeline_release", SCRIPT)
release = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(release)


def fixture():
    row = {field: None for field in release.ROW_FIELDS}
    row.update(provider="gitlab", native_id="101", source_name="repo", status="success",
               source_ref={"tenant_id": "example-tenant", "project_id": "example-project", "source_connection_id": "example-connection",
                           "record_type": "cicd_pipelines", "record_id": "101", "record_revision": "rev-1"})
    request = {"product_id": "example-product", "project_id": "example-project",
               "window": {"start": "2026-01-01T00:00:00Z", "end": "2026-01-02T00:00:00Z"}}
    sources = [{"provider": provider, "connection_id": f"{provider}-connection", "scope": "example-scope",
                "binding_id": f"{provider}-binding", "binding_generation": 1, "binding_revision": 1,
                "input_receipts": [{"content_digest": "digest-1", "batch_id": None}]}
               for provider in ("gitlab", "jenkins")]
    page = {"schema_version": "pipeline-history/1.0", "product_id": request["product_id"],
            "project_id": request["project_id"], "window": request["window"], "dataset_version": "v1",
            "as_of": "2026-01-02T00:00:00Z", "coverage": {"status": "complete", "reasons": [],
            "sources": sources, "refresh": None},
            "items": [row], "next_cursor": None}
    return {"request": request, "provider_oracle": {"origin": "independent_provider_read",
            "source_revisions": ["rev-1"], "expected_rows": [row],
            "missing_fields": [{"provider": "gitlab", "native_id": "101", "fields": ["duration_seconds"]}]},
            "job_receipt": {"content_digest": "digest-1"}, "dataset_rows": [row],
            "api_pages": [page], "browser_observation": {"refresh_clicked": True,
            "job_state": "published", "visible_rows": [row],
            "unavailable_fields": {"gitlab:101:duration_seconds": "Unavailable"}}}


class ProductJourneyTests(unittest.TestCase):
    def test_github_only_oracle_checks_attempt_provenance_and_preserves_legacy_contract(self):
        evidence = fixture()
        row = copy.deepcopy(evidence["dataset_rows"][0])
        row.update(provider="github", native_id="github:GithubRun:example-connection:42:91:2",
                   status="DONE", result="FAILURE", original_status="completed", original_result="failure")
        row["source_ref"].update(record_id=row["native_id"], run_id="91", run_attempt=2)
        evidence["provider_oracle"].update(expected_rows=[copy.deepcopy(row)], missing_fields=[])
        evidence["dataset_rows"] = [copy.deepcopy(row)]
        evidence["browser_observation"].update(visible_rows=[copy.deepcopy(row)], unavailable_fields={})
        evidence["api_pages"][0]["items"] = [copy.deepcopy(row)]
        evidence["api_pages"][0]["coverage"]["sources"] = [{
            **evidence["api_pages"][0]["coverage"]["sources"][0], "provider": "github",
            "connection_id": "example-connection", "scope": "42", "binding_id": "github-binding"}]
        self.assertEqual([check["status"] for check in release.verify_product_journey(evidence)],
                         ["pass", "pass", "pass"])
        evidence["api_pages"][0]["items"][0]["source_ref"]["run_attempt"] = 1
        with self.assertRaisesRegex(ValueError, "attempt provenance"):
            release.verify_product_journey(evidence)

    def test_independent_oracle_matches_all_observations(self):
        self.assertEqual([check["status"] for check in release.verify_product_journey(fixture())],
                         ["pass", "pass", "pass"])

    def test_detects_mismatched_values_even_when_counts_match(self):
        evidence = fixture()
        evidence["api_pages"][0]["items"][0] = copy.deepcopy(evidence["dataset_rows"][0])
        evidence["api_pages"][0]["items"][0]["status"] = "failed"
        self.assertEqual([check["status"] for check in release.verify_product_journey(evidence)],
                         ["pass", "fail", "pass"])

    def test_detects_changed_tenant_in_published_row(self):
        evidence = fixture()
        evidence["api_pages"][0]["items"][0] = copy.deepcopy(evidence["dataset_rows"][0])
        evidence["api_pages"][0]["items"][0]["source_ref"]["tenant_id"] = "other-tenant"
        self.assertEqual([check["status"] for check in release.verify_product_journey(evidence)],
                         ["pass", "fail", "pass"])

    def test_rejects_missing_tenant_in_source_lineage(self):
        evidence = fixture()
        del evidence["dataset_rows"][0]["source_ref"]["tenant_id"]
        with self.assertRaisesRegex(ValueError, "missing source lineage"):
            release.verify_product_journey(evidence)

    def test_requires_independent_oracle(self):
        evidence = fixture()
        evidence["provider_oracle"]["origin"] = "api_response"
        with self.assertRaisesRegex(ValueError, "independent provider oracle"):
            release.verify_product_journey(evidence)

    def test_rejects_incomplete_api_pagination(self):
        evidence = fixture()
        evidence["api_pages"][0]["next_cursor"] = "still-more"
        with self.assertRaisesRegex(ValueError, "terminate"):
            release.verify_product_journey(evidence)

    def test_requires_browser_refresh_observation(self):
        evidence = fixture()
        evidence["browser_observation"]["refresh_clicked"] = False
        with self.assertRaisesRegex(ValueError, "browser refresh"):
            release.verify_product_journey(evidence)

    def test_rejects_missing_published_source_receipt(self):
        evidence = fixture()
        evidence["api_pages"][0]["coverage"]["sources"][1]["input_receipts"] = []
        with self.assertRaisesRegex(ValueError, "published job receipt"):
            release.verify_product_journey(evidence)


class ContractTests(unittest.TestCase):
    def test_complete_contract_and_missing_field(self):
        self.assertEqual(release.verify_product_contract(fixture())["status"], "pass")

    def test_missing_key_wrong_type_and_fixture_only_field(self):
        evidence = fixture()
        page = evidence["api_pages"][0]
        del page["as_of"]
        page["items"][0]["duration_seconds"] = "12"
        page["items"][0]["fixture_metric"] = 5
        result = release.verify_product_contract(evidence)
        self.assertEqual(result["status"], "fail")
        self.assertTrue(any("as_of" in error for error in result["errors"]))
        self.assertTrue(any("duration_seconds" in error for error in result["errors"]))
        self.assertTrue(any("fixture_metric" in error for error in result["errors"]))

    def test_rejects_invented_unavailable_source_value(self):
        evidence = fixture()
        evidence["api_pages"][0]["items"][0]["duration_seconds"] = 10
        self.assertIn("API invented source value", str(release.verify_product_contract(evidence)["errors"]))

    def test_rejects_browser_that_hides_missing_value(self):
        evidence = fixture()
        evidence["browser_observation"]["unavailable_fields"]["gitlab:101:duration_seconds"] = "10 seconds"
        self.assertIn("browser did not show Unavailable", str(release.verify_product_contract(evidence)["errors"]))

    def test_requires_missing_field_check(self):
        evidence = fixture()
        evidence["provider_oracle"]["missing_fields"] = []
        self.assertEqual(release.verify_product_contract(evidence)["status"], "fail")


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.evidence = fixture()
        baseline = {"request_key": "request-1", "job_id": "job-1", "content_digest": "digest-1",
                    "batch_id": "batch-1", "dataset_version": "dataset-1", "snapshot_pointer": "pointer-1",
                    "rows": copy.deepcopy(self.evidence["dataset_rows"])}
        self.evidence["recovery"] = {phase: copy.deepcopy(baseline) for phase in (
            "before", "replay", "after_restart")}

    def test_stable_replay_and_restart(self):
        self.assertEqual([check["status"] for check in release.verify_product_recovery(self.evidence)],
                         ["pass", "pass"])

    def test_detects_replay_with_changed_receipt(self):
        self.evidence["recovery"]["replay"]["content_digest"] = "different"
        self.assertEqual([check["status"] for check in release.verify_product_recovery(self.evidence)],
                         ["fail", "pass"])

    def test_detects_duplicate_after_restart(self):
        after = self.evidence["recovery"]["after_restart"]
        after["rows"].append(copy.deepcopy(after["rows"][0]))
        checks = release.verify_product_recovery(self.evidence)
        self.assertEqual(checks[1]["status"], "fail")
        self.assertEqual(checks[1]["observed_count"], 2)

    def test_detects_lost_record_or_changed_pointer(self):
        self.evidence["recovery"]["replay"]["rows"] = []
        self.evidence["recovery"]["after_restart"]["snapshot_pointer"] = "different"
        self.assertEqual([check["status"] for check in release.verify_product_recovery(self.evidence)],
                         ["fail", "fail"])

    def test_requires_pinned_boundary(self):
        self.evidence["recovery"]["before"]["snapshot_pointer"] = ""
        with self.assertRaisesRegex(ValueError, "snapshot_pointer"):
            release.verify_product_recovery(self.evidence)


class DenialTests(unittest.TestCase):
    def setUp(self):
        denied = {"status_code": 404, "body": '{"error":"not_found"}', "items": []}
        browser = {"state": "unavailable", "refresh_available": False, "visible_rows": [],
                   "text": "Pipeline history and collection are unavailable"}
        self.evidence = {"denial": {"protected_marker": "private-run-101",
            "cross_project": {**{layer: copy.deepcopy(denied) for layer in ("source", "dataset", "api")},
                              "browser": copy.deepcopy(browser)},
            "revoked": {**{layer: copy.deepcopy(denied) for layer in ("source", "dataset", "api")},
                        "browser": copy.deepcopy(browser)},
            "feature_disabled": {**{layer: copy.deepcopy(denied) for layer in ("dataset", "api")},
                                 "browser": {**browser, "state": "disabled"}}}}

    def test_all_readbacks_are_denied(self):
        checks = release.verify_product_denial(self.evidence)
        self.assertEqual(len(checks), 11)
        self.assertTrue(all(check["status"] == "pass" for check in checks))

    def test_rejects_leaked_response_body(self):
        self.evidence["denial"]["revoked"]["api"]["body"] = "private-run-101"
        checks = release.verify_product_denial(self.evidence)
        self.assertEqual(next(check["status"] for check in checks if check["check"] == "revoked.api"), "fail")

    def test_rejects_stale_browser_rows_and_enabled_refresh(self):
        browser = self.evidence["denial"]["cross_project"]["browser"]
        browser["visible_rows"] = [{"native_id": "private-run-101"}]
        browser["refresh_available"] = True
        checks = release.verify_product_denial(self.evidence)
        self.assertEqual(next(check["status"] for check in checks if check["check"] == "cross_project.browser"), "fail")

    def test_rejects_successful_disabled_dataset_read(self):
        self.evidence["denial"]["feature_disabled"]["dataset"]["status_code"] = 200
        checks = release.verify_product_denial(self.evidence)
        self.assertEqual(next(check["status"] for check in checks if check["check"] == "feature_disabled.dataset"), "fail")

    def test_missing_required_readback_cannot_pass(self):
        del self.evidence["denial"]["revoked"]["source"]
        with self.assertRaises(KeyError):
            release.verify_product_denial(self.evidence)


class ReportTests(unittest.TestCase):
    def setUp(self):
        self.evidence = fixture()
        baseline = {"request_key": "key", "job_id": "job", "content_digest": "digest",
                    "batch_id": "batch", "dataset_version": "version", "snapshot_pointer": "pointer",
                    "rows": self.evidence["dataset_rows"]}
        self.evidence["recovery"] = {key: copy.deepcopy(baseline) for key in (
            "before", "replay", "after_restart")}
        response = {"status_code": 404, "body": "not_found", "items": []}
        unavailable = {"state": "unavailable", "refresh_available": False,
                       "visible_rows": [], "text": "unavailable"}
        self.evidence["denial"] = {"protected_marker": "private-record-101"}
        for scenario, layers in (("cross_project", ("source", "dataset", "api")),
                                 ("revoked", ("source", "dataset", "api")),
                                 ("feature_disabled", ("dataset", "api"))):
            self.evidence["denial"][scenario] = {**{key: copy.deepcopy(response) for key in layers},
                "browser": {**unavailable, "state": "disabled" if scenario == "feature_disabled" else "unavailable"}}
        self.evidence["cleanup"] = {"initial_retained": ["native-connection"],
                                    "initial_owned": ["temporary-source"],
                                    "final_resources": ["native-connection"],
                                    "retained_owned_reasons": {}, "override_restored": True,
                                    "final_feature_state": "enabled"}
        self.evidence["evidence_kind"] = "fixture"
        self.evidence["revisions"] = {key: "fixture-revision" for key in (
            "source", "image", "schema", "requirements")}
        self.evidence["artifact_digests"] = {"fixture": "digest"}

    def test_reconciles_owned_cleanup_and_reports_fixture_only(self):
        report = release.report_product(self.evidence)
        self.assertEqual(report["status"], "fixture-pass")
        self.assertFalse(report["live_accepted"])
        self.assertEqual(set(report["criteria"]), {f"AC-0{index}" for index in range(1, 6)})
        self.assertEqual(set(report["scenarios"]), {"SCN-01", "SCN-02", "SCN-03"})
        self.assertTrue(all(item == "pass" for item in report["scenarios"].values()))

    def test_cleanup_rejects_orphan_and_preserves_native_connection(self):
        self.evidence["cleanup"]["final_resources"] = ["temporary-source"]
        self.assertEqual(release.report_product(self.evidence)["criteria"]["AC-05"]["status"], "fail")

    def test_retention_exception_requires_owned_resource_and_reason(self):
        self.evidence["cleanup"]["retained_owned_reasons"] = {"native-connection": "keep"}
        self.assertEqual(release.report_product(self.evidence)["criteria"]["AC-05"]["status"], "fail")

    def test_missing_evidence_cannot_be_reported_as_pass(self):
        del self.evidence["denial"]
        del self.evidence["revisions"]["image"]
        report = release.report_product(self.evidence)
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(report["criteria"]["AC-03"]["status"], "not-run")
        self.assertEqual(report["criteria"]["AC-05"]["status"], "fail")

    def test_cli_reports_malformed_api_containers(self):
        cases = (
            (("api_pages",), {}, "api_pages: expected array"),
            (("api_pages", 0), [], "api_pages[0]: expected object"),
            (("api_pages", 0, "coverage"), [], "api_pages[0].coverage: expected object"),
            (("api_pages", 0, "coverage", "refresh"), [],
             "api_pages[0].coverage.refresh: expected object"),
            (("api_pages", 0, "items"), {}, "api_pages[0].items: expected array"),
            (("api_pages", 0, "items", 0), [], "api_pages[0].items[0]: expected object"),
            (("api_pages", 0, "items", 0, "source_ref"), [],
             "api_pages[0].items[0].source_ref: expected object"),
        )
        for path, value, expected_error in cases:
            with self.subTest(path=path), tempfile.TemporaryDirectory() as directory:
                evidence = copy.deepcopy(self.evidence)
                container = evidence
                for key in path[:-1]:
                    container = container[key]
                container[path[-1]] = value
                config = Path(directory) / "private.json"
                output = Path(directory) / "reports"
                config.write_text(json.dumps(evidence))
                result = subprocess.run(
                    [sys.executable, str(SCRIPT), "--stage", "product", "--config", str(config),
                     "--output", str(output)], capture_output=True, text=True)
                self.assertEqual(result.returncode, 1)
                self.assertEqual(result.stderr, "")
                report = json.loads((output / "pipeline-product-report.json").read_text())
                self.assertEqual(report["status"], "incomplete")
                self.assertFalse(report["live_accepted"])
                self.assertEqual({key: value["status"] for key, value in report["criteria"].items()},
                                 {"AC-01": "fail", "AC-02": "pass", "AC-03": "pass",
                                  "AC-04": "fail", "AC-05": "pass"})
                self.assertEqual(report["scenarios"],
                                 {"SCN-01": "fail", "SCN-02": "pass", "SCN-03": "pass"})
                self.assertIn(expected_error, report["criteria"]["AC-04"]["assertions"][0]["errors"])

    def test_cli_writes_private_report_and_returns_nonzero_on_failure(self):
        with tempfile.TemporaryDirectory() as directory:
            config = Path(directory) / "private.json"
            output = Path(directory) / "reports"
            config.write_text(json.dumps(self.evidence))
            command = [sys.executable, str(SCRIPT), "--stage", "product", "--config", str(config),
                       "--output", str(output)]
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 0)
            self.assertEqual(json.loads((output / "pipeline-product-report.json").read_text())["status"], "fixture-pass")
            self.assertEqual(os.stat(output / "pipeline-product-report.json").st_mode & 0o777, 0o600)
            del self.evidence["cleanup"]
            config.write_text(json.dumps(self.evidence))
            self.assertEqual(subprocess.run(command, capture_output=True).returncode, 1)


if __name__ == "__main__":
    unittest.main()
