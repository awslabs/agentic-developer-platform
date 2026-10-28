"""Offline checks that the qualification rollup refuses unverified evidence.

The rollup only transcribes an independent reader's observations into the
machine report. These checks pin the required record sets to the registered
proposal and prove that fabricated, stale, wrong-source, incomplete,
self-reported and cleanup-failed bundles never produce accepted evidence.
"""

import importlib.util
import json
import os
import subprocess
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest


ROOT = Path(__file__).resolve().parents[4]
SCRIPT = ROOT / "modules/L5-services/scripts/qualification-rollup.py"
SOURCE = "a" * 40
RUN_ID = "4242"
RUN_ATTEMPT = "1"


def rollup_module():
    specification = importlib.util.spec_from_file_location("qualification_rollup", SCRIPT)
    module = importlib.util.module_from_spec(specification)
    specification.loader.exec_module(module)
    return module


MODULE = rollup_module()


def complete_bundle():
    observed_at = datetime.now(UTC).isoformat()
    bundle = {
        "schema_version": 1,
        "run_id": RUN_ID,
        "run_attempt": RUN_ATTEMPT,
        "source_revision": SOURCE,
        "gateway_revision": SOURCE,
        "reader": {"identity": "independent-reader", "revision": "b" * 40},
        "target": {
            "connection_id": "connection-example",
            "resource_kind": "eks-namespace",
            "resource_id": "cluster-example/namespace-example",
        },
        "cleanup": {
            "outcome": "passed",
            "readback": ["private://owned-resource-readback"],
            "observed_at": observed_at,
        },
    }
    for section, identifiers in MODULE.expected_records().items():
        bundle[section] = [
            {
                "id": identifier,
                "outcome": "passed",
                "evidence_verified": True,
                "requirement_revision": "c" * 40,
                "source_revision": SOURCE,
                "runtime_revision": SOURCE,
                "run_id": RUN_ID,
                "run_attempt": RUN_ATTEMPT,
                "verification_layer": "independent-live",
                "evidence_ref": "private://evidence/" + identifier,
                "observed_at": observed_at,
                **({"observation": "independent-live"} if section == "live_checks" else {}),
            }
            for identifier in identifiers
        ]
    return bundle


def run_rollup(tmp_path, bundle, selection=()):
    observations = tmp_path / "independent-observations.json"
    observations.write_text("{ not json" if bundle is None else json.dumps(bundle))
    qualification = tmp_path / "l5-security-qualification/qualification.json"
    evidence = tmp_path / "delivery-evidence/delivery-evidence.json"
    completed = subprocess.run(
        [
            sys.executable, str(SCRIPT),
            *selection,
            "--observations", str(observations),
            "--source-revision", SOURCE,
            "--definition-revision", "d" * 40,
            "--qualification", str(qualification),
            "--delivery-evidence", str(evidence),
        ],
        capture_output=True, text=True,
        env={**os.environ, "GITHUB_RUN_ID": RUN_ID, "GITHUB_RUN_ATTEMPT": RUN_ATTEMPT},
    )
    report = json.loads(qualification.read_text()) if qualification.exists() else None
    delivery = json.loads(evidence.read_text()) if evidence.exists() else None
    return completed, report, delivery


def test_required_record_sets_come_from_the_registered_proposal():
    expected = MODULE.expected_records()
    assert expected["epic_criteria"] == ["EC-0%d" % number for number in range(1, 10)]
    assert len(expected["story_criteria"]) == 49
    assert expected["story_criteria"][0] == "SA01/AC-01"
    assert expected["story_criteria"][-1] == "SA16/AC-04"
    assert len(expected["scenarios"]) == 49
    assert expected["scenarios"][-1] == "SA16/SCN-04"
    assert "owned-cleanup" in expected["live_checks"]
    assert len(expected["live_checks"]) == 14


def test_shared_entrypoint_preserves_explicit_security_contract(tmp_path):
    completed, report, delivery = run_rollup(tmp_path, complete_bundle(), ("--service", "security"))
    assert completed.returncode == 0, completed.stderr
    assert report["component"] == "l5-security"
    assert report["unresolved"] == []
    assert delivery["qualification_artifact"] == "l5-security-qualification/qualification.json"


def test_complete_independent_evidence_satisfies_every_required_record(tmp_path):
    completed, report, delivery = run_rollup(tmp_path, complete_bundle())
    assert completed.returncode == 0, completed.stdout + completed.stderr
    expected = MODULE.expected_records()
    assert report["schema_version"] == 1
    assert report["unresolved"] == []
    assert report["cleanup"]["outcome"] == "passed"
    assert report["source_revision"] == SOURCE
    assert report["definition_revision"] == "d" * 40
    assert report["gateway_revision"] == SOURCE
    assert report["run_id"] == RUN_ID
    assert report["run_attempt"] == RUN_ATTEMPT
    assert report["job"] == "L5 release and live qualification"
    for section, identifiers in expected.items():
        records = report[section]
        assert [record["id"] for record in records] == identifiers
        assert all(record["outcome"] == "passed" for record in records)
        assert all(record["evidence_verified"] is True for record in records)
        assert all(record["evidence_ref"] for record in records)
    assert all(record["observation"] == "independent-live" for record in report["live_checks"])
    assert delivery["schema_version"] == 2
    assert [check["name"] for check in delivery["required_checks"]] == expected["live_checks"]
    assert delivery["cleanup"]["outcome"] == "passed"
    assert delivery["unresolved"] == []
    assert delivery["qualification_artifact"] == "l5-security-qualification/qualification.json"


@pytest.mark.parametrize(
    "fault",
    ["fabricated", "stale", "wrong-source", "wrong-run", "incomplete",
     "self-reported", "reader-unverified", "cleanup-failed", "cleanup-unread",
     "foreign-gateway", "unreadable"],
)
def test_rollup_refuses_unverified_or_incomplete_reports(tmp_path, fault):
    bundle = complete_bundle()
    if fault == "fabricated":
        bundle["live_checks"][0].pop("evidence_ref")
    elif fault == "stale":
        bundle["scenarios"][0]["observed_at"] = (
            datetime.now(UTC) - timedelta(days=2)).isoformat()
    elif fault == "wrong-source":
        bundle["story_criteria"][0]["source_revision"] = "e" * 40
    elif fault == "wrong-run":
        bundle["epic_criteria"][0]["run_attempt"] = "2"
    elif fault == "incomplete":
        bundle["epic_criteria"].pop()
    elif fault == "self-reported":
        bundle["live_checks"][1]["observation"] = "workflow-reported"
    elif fault == "reader-unverified":
        bundle["scenarios"][1]["evidence_verified"] = False
    elif fault == "cleanup-failed":
        bundle["cleanup"]["outcome"] = "failed"
    elif fault == "cleanup-unread":
        bundle["cleanup"]["readback"] = []
    elif fault == "foreign-gateway":
        bundle["gateway_revision"] = "f" * 40
    else:
        bundle = None

    completed, report, delivery = run_rollup(tmp_path, bundle)
    assert completed.returncode != 0
    assert report["unresolved"], report
    assert delivery["unresolved"] == report["unresolved"]
    if fault == "unreadable":
        assert "observations:unreadable" in report["unresolved"]
    if fault == "incomplete":
        assert "epic_criteria/EC-09:not-observed" in report["unresolved"]
    if fault == "cleanup-failed":
        assert report["cleanup"]["outcome"] == "failed"
    if fault == "foreign-gateway":
        assert "gateway_revision:not-the-qualified-candidate" in report["unresolved"]
