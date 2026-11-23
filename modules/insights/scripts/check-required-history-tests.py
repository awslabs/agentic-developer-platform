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


def check(report):
    prefix = "test_story_trace_dataset.StoryTraceDatasetTest."
    expected = {prefix + name for name in REQUIRED}
    expected.update("test_story_trace_integration.StoryTraceIntegrationTest." + name
                    for name in REQUIRED_TRACE.values())
    selection = set(report["selection"])
    passed = {item["test_id"] for item in report["results"] if item["outcome"] == "passed"}
    if not expected <= selection & passed:
        raise ValueError("required history scenarios missing, skipped or failed")


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
