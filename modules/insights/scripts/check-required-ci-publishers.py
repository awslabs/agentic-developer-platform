"""Reject absent, skipped or failed CI-05 publisher scenarios."""

import json
import sys
from pathlib import Path


REQUIRED = {
    "SCN-CONT-01": {"test_ci_05_01_publisher_retains_native_identity_and_exact_bytes",
                    "test_ci_05_01_both_template_entrypoints_accept_a_local_manifest",
                    "test_ci_05_01_each_hook_admits_all_retained_reports_from_one_manifest",
                    "test_ci_05_01_both_hooks_publish_coverage_security_and_gate_bytes",
                    "test_ci_05_01_github_completion_hook_uses_retained_report",
                    "test_ci_05_01_gitlab_completion_hook_preserves_coverage_and_job"},
    "SCN-CONT-02": {"test_ci_05_02_failed_job_replays_lost_acknowledgement"},
    "SCN-CONT-03": {"test_ci_05_03_rejects_foreign_source_and_subject",
                    "test_ci_05_03_missing_report_is_a_gap",
                    "test_ci_05_03_revoked_delegation_denies_publication"},
}


def check(report):
    prefix = "test_ci_publishers.CIPublisherTests."
    expected = {prefix + case for cases in REQUIRED.values() for case in cases}
    selection = set(report["selection"])
    passed = {item["test_id"] for item in report["results"] if item["outcome"] == "passed"}
    if not expected <= selection & passed:
        raise ValueError("required CI publisher scenarios missing, skipped or failed")


if __name__ == "__main__":
    check(json.loads(Path(sys.argv[1]).read_text()))
