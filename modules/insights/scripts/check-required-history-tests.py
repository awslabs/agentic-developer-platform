"""Reject missing or skipped history scenarios from the Insights CI report."""

import json
import sys
from pathlib import Path


REQUIRED = {
    "test_history_revision_order",
    "test_history_preserves_non_string_optional_metadata",
    "test_daily_slots_keep_grants_and_evidence_times_separate",
    "test_denied_source_does_not_advance_pointer_or_expose_history",
    "test_history_rejects_admission_count_and_total_input_bytes",
    "test_history_recovers_on_both_sides_of_pointer_commit",
    "test_late_generation_and_damaged_history_cannot_replace_visible_pointer",
}
REQUIRED_TRACE = {
    "SCN-01": "test_historical_trace",
    "SCN-02": "test_updates_and_gaps",
    "SCN-03": "test_revocation",
    "SCN-04": "test_limits_and_recovery",
}
REQUIRED_REFRESH = {
    "SCN-CONT-01": {"test_ci_10_01_wake_publishes_every_page_and_preserves_history"},
    "SCN-CONT-02": {
        "test_ci_10_02_uncommitted_and_lost_index_write_repair",
        "test_ci_10_02_indexed_replay_and_bounded_pages",
        "test_ci_10_02_admitted_state_repairs_before_manifest_write",
        "test_ci_10_02_dataset_write_before_pointer_recovers_on_restart",
        "test_ci_10_02_pointer_write_before_ack_reconciles_on_restart",
    },
    "SCN-CONT-03": {
        "test_ci_10_03_revoked_source_cannot_publish_or_read_pending_counts",
        "test_ci_10_03_denied_tenant_and_disabled_consumer_release_no_records",
        "test_ci_10_03_competing_generation_wins_then_pending_work_recovers",
        "test_ci_10_03_byte_page_and_time_limits_preserve_pointer",
    },
}
REQUIRED_JIRA = {
    "SCN-CONT-01": {"test_ci_04_01_initial_and_updated_snapshots_reach_events"},
    "SCN-CONT-02": {"test_ci_04_02_old_and_duplicate_batches_keep_current_revision"},
    "SCN-CONT-03": {
        "test_ci_04_03_foreign_scope_and_revocation_release_no_records",
        "test_ci_04_03_missing_changelog_never_invents_history_or_links",
        "test_ci_04_03_source_dates_must_match_sealed_native_issue",
    },
}


REQUIRED_DORA = {
    "test_dora_incidents.DoraIncidentTest.test_both_ci_hooks_retain_bytes_through_admission_publication_and_metric_read",
    "test_dora_incidents.DoraIncidentTest.test_missing_or_partial_incident_population_never_becomes_zero",
    "test_dora_incidents.DoraIncidentTest.test_foreign_links_invalid_time_and_duplicate_incidents_are_gaps",
    "test_dora_incidents.DoraIncidentTest.test_admission_rejects_tampered_projection_or_missing_incident_artifact",
    "test_dora_collection.DoraCollectionTest.test_real_admission_and_publication_supply_frequency_and_commit_sample",
    "test_dora_collection.DoraCollectionTest.test_missing_or_partial_native_coverage_does_not_manufacture_population",
    "test_dora_collection.DoraCollectionTest.test_foreign_commit_cannot_reach_admission",
    "test_dora_runtime.DoraRuntimeTest.test_cross_project_repository_and_release_revocation_are_denied",
    "test_dora_runtime.DoraRuntimeTest.test_tampered_history_is_not_used",
}


def check(report):
    prefix = "test_story_trace_dataset.StoryTraceDatasetTest."
    expected = {prefix + name for name in REQUIRED}
    expected.update("test_story_trace_integration.StoryTraceIntegrationTest." + name
                    for name in REQUIRED_TRACE.values())
    expected.update("test_publication_refresh.CommittedIndexTest." + name
                    for names in REQUIRED_REFRESH.values() for name in names)
    expected.update("test_jira_snapshot.JiraSnapshotTest." + name
                    for names in REQUIRED_JIRA.values() for name in names)
    expected.update(REQUIRED_DORA)
    selection = set(report["selection"])
    passed = {item["test_id"] for item in report["results"] if item["outcome"] == "passed"}
    if not expected <= selection & passed:
        raise ValueError("required history scenarios missing, skipped or failed")


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
