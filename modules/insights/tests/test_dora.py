"""DORA denominators, windows and causal joins on admitted source records."""

import copy
import unittest

from insights.datasets import dora

SUBJECT = {"source_connection_id": "connection-a", "source_scope": "42", "source_system": "github"}
WINDOW = {"start": "2026-11-01T00:00:00Z", "end": "2026-11-11T00:00:00Z", "as_of": "2026-11-20T00:00:00Z"}


def record(kind, identity, **fields):
    return {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a", **SUBJECT,
            "record_type": kind, "record_id": identity, "record_revision": "revision-a", **fields}


def ref(row):
    return {key: row[key] for key in dora.REFERENCE}


def fixture():
    commit = record("commit", "commit-a", committed_at="2026-11-01T00:00:00Z")
    first = record("deployment_attempt", "deployment-a", deployment_id="1", receipt_sha256="a" * 64,
        receipt_version_id="receipt-a", observed_at="2026-11-02T00:00:00Z", environment="production",
        classification="production", outcome="succeeded", commit_ref=ref(commit))
    second = record("deployment_attempt", "deployment-b", deployment_id="2", receipt_sha256="b" * 64,
        receipt_version_id="receipt-b", observed_at="2026-11-03T00:00:00Z", environment="production",
        classification="production", outcome="succeeded", commit_ref=ref(commit))
    incident = record("deployment_incident", "incident-a", incident_id="incident-a", evidence_ref="receipt-incident",
        caused_by_deployment_ref=ref(first), started_at="2026-11-02T01:00:00Z", restored_at="2026-11-02T03:00:00Z")
    return [commit, first, second, incident, *[record("delivery_coverage", feed, environment="production",
        feed=feed, start="2026-11-01T00:00:00Z", end="2026-11-20T00:00:00Z", complete=True,
        evidence_ref="coverage-" + feed) for feed in ("deployments", "incidents")]]


def measure(rows):
    return dora.report(rows, selected=SUBJECT, environment="production", **WINDOW)


class DoraTest(unittest.TestCase):
    def test_reimport_metadata_does_not_duplicate_or_contradict_deployment(self):
        rows = fixture()
        first = rows[1]
        first.update(ingested_at="2026-11-02T01:00:00Z", event_time="2026-11-02T01:00:00Z",
                     source_document={"produced_at": "2026-11-02T01:00:00Z", "policy_revision": "import-a"})
        replay = copy.deepcopy(first)
        replay.update(ingested_at="2026-11-02T02:00:00Z", event_time="2026-11-02T02:00:00Z")
        replay["source_document"].update(produced_at="2026-11-02T02:00:00Z", policy_revision="import-b")
        self.assertEqual(measure(rows + [replay]), measure(rows))
        for changes in ({"outcome": "failed"}, {"receipt_sha256": "c" * 64},
                        {"observed_at": "2026-11-03T00:00:00Z"}, {"event_time": "2026-11-02T03:00:00Z"}):
            with self.subTest(changes=changes), self.assertRaisesRegex(ValueError, "conflicting immutable evidence"):
                measure(rows + [replay | changes])

    def test_numeric_measures_use_unique_deployments_commits_and_incidents(self):
        rows = fixture()
        answer = measure(rows + copy.deepcopy(rows))
        metrics = answer["metrics"]
        self.assertEqual(metrics["deployment_frequency"]["value"], 0.2)
        self.assertEqual(metrics["lead_time_for_changes"]["value"], 86400)
        self.assertEqual(metrics["lead_time_for_changes"]["sample_size"], 1)
        self.assertEqual(metrics["change_failure_rate"]["value"], 0.5)
        self.assertEqual(metrics["failed_deployment_recovery_time"]["value"], 7200)
        self.assertEqual(answer["observed_deployments"], 2)
        self.assertTrue(answer["production_qualified"])

    def test_missing_coverage_is_not_zero(self):
        answer = measure([row for row in fixture() if row["record_type"] != "delivery_coverage"])
        self.assertEqual(answer["observed_deployments"], 2)
        self.assertTrue(all(metric["value"] is None for metric in answer["metrics"].values()))
        covered_empty = measure([row for row in fixture() if row["record_type"] == "delivery_coverage"])
        self.assertEqual(covered_empty["metrics"]["deployment_frequency"]["value"], 0)
        self.assertIsNone(covered_empty["metrics"]["change_failure_rate"]["value"])

    def test_pr_merge_is_not_commit_lead_time(self):
        rows = fixture()
        rows[0] = record("story_merge", "commit-a", merged_at="2026-11-01T00:00:00Z")
        result = measure(rows)["metrics"]["lead_time_for_changes"]
        self.assertIsNone(result["value"])
        self.assertIn("commit_to_deployment_link_missing", result["reasons"])

    def test_failure_requires_causal_incident_not_pipeline_status(self):
        rows = [row for row in fixture() if row["record_type"] != "deployment_incident"]
        rows.append(record("pipeline", "failed-build", outcome="failed", environment="production"))
        result = measure(rows)["metrics"]
        self.assertEqual(result["change_failure_rate"]["value"], 0)
        self.assertIsNone(result["failed_deployment_recovery_time"]["value"])

    def test_window_is_half_open_and_failure_window_must_mature(self):
        rows = fixture()
        rows[1]["observed_at"] = WINDOW["end"]
        answer = measure(rows)
        self.assertEqual(answer["observed_deployments"], 1)
        for row in rows:
            if row["record_type"] == "deployment_attempt":
                row["observed_at"] = "2026-11-10T00:00:00Z"
        result = dora.report(rows, selected=SUBJECT, environment="production", **(WINDOW | {"as_of": "2026-11-11T00:00:00Z"}))
        self.assertIsNone(result["metrics"]["change_failure_rate"]["value"])

    def test_other_repository_environment_and_future_records_are_excluded(self):
        rows = fixture()
        for changes in ({"source_scope": "43"}, {"environment": "staging"}, {"observed_at": "2026-11-21T00:00:00Z"}):
            rows.append(rows[1] | changes | {"record_id": str(changes), "deployment_id": str(changes)})
        self.assertEqual(measure(rows)["observed_deployments"], 2)

    def test_unresolved_incident_does_not_become_zero_recovery(self):
        rows = fixture()
        rows[3]["restored_at"] = None
        result = measure(rows)["metrics"]
        self.assertEqual(result["change_failure_rate"]["value"], 0.5)
        self.assertIsNone(result["failed_deployment_recovery_time"]["value"])

    def test_cross_source_causal_link_is_not_counted(self):
        rows = fixture()
        rows[3]["caused_by_deployment_ref"]["source_connection_id"] = "other-source"
        self.assertEqual(measure(rows)["metrics"]["change_failure_rate"]["value"], 0)

    def test_repeated_success_keeps_first_delivery_in_original_window(self):
        rows = fixture()
        rows.append(rows[1] | {"record_id": "later-status", "record_revision": "later",
                               "observed_at": "2026-11-12T00:00:00Z"})
        self.assertEqual(measure(rows)["successful_deployments"], 2)

    def test_previously_delivered_commit_does_not_count_again(self):
        rows = fixture()
        rows.append(rows[1] | {"record_id": "prior-deployment", "deployment_id": "0",
                               "observed_at": "2026-10-31T23:00:00Z"})
        result = measure(rows)["metrics"]["lead_time_for_changes"]
        self.assertIsNone(result["value"])
        self.assertEqual(result["sample_size"], 0)

    def test_enriched_status_keeps_commit_evidence_regardless_of_admission_order(self):
        rows = fixture()
        old = rows[1] | {"record_id": "earlier-unenriched-observation", "commit_ref": None}
        for records in ([old, *rows], [*rows, old]):
            result = measure(records)["metrics"]["lead_time_for_changes"]
            self.assertEqual(result["value"], 86400)
            self.assertEqual(result["sample_size"], 1)

    def test_conflicting_immutable_evidence_fails(self):
        rows = fixture()
        rows.append(rows[1] | {"outcome": "failed"})
        with self.assertRaises(ValueError):
            measure(rows)

    def test_bad_or_unbounded_window_fails(self):
        for change in ({"start": "2026-09-01T00:00:00Z"}, {"end": "2026-11-01T00:00:00Z"}, {"start": "2026-11-01T00:00:00"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                dora.report(fixture(), selected=SUBJECT, environment="production", **(WINDOW | change))


if __name__ == "__main__":
    unittest.main()
