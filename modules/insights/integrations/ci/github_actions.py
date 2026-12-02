"""GitHub Actions completion hook for locally retained CI reports."""

import argparse
import hashlib
import json
import os
import sys
from datetime import UTC, datetime
from pathlib import Path
from xml.etree import ElementTree

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from insights.adapters import report_evidence
from insights.integrations.ci.manifest import publish_manifest
from insights.scripts.publish_ci_evidence import publish_report, report_runner_identity


def prepare_junit(report_path, metadata_path, *, environment=os.environ):
    if environment.get("GITHUB_ACTIONS") != "true" or not environment.get("GITHUB_REPOSITORY_ID"):
        raise ValueError("GitHub Actions runner identity is required")
    with report_path.open("rb") as handle:
        content = handle.read(report_evidence.MAX_BYTES + 1)
    if len(content) > report_evidence.MAX_BYTES:
        raise ValueError("report exceeds publication limit")
    root = report_evidence.xml(content)
    if root.tag not in ("testsuite", "testsuites"):
        raise ValueError("JUnit report is required")
    suite = root if root.tag == "testsuite" else root.find("testsuite")
    timestamp = suite.get("timestamp") if suite is not None else None
    try:
        produced_at = datetime.fromisoformat(timestamp)
    except (TypeError, ValueError) as error:
        raise ValueError("JUnit report requires a stable timestamp") from error
    if produced_at.tzinfo is None:
        raise ValueError("JUnit report requires a timezone-aware timestamp")
    selection = list(dict.fromkeys(
        f'{case.get("classname")}.{case.get("name")}' if case.get("classname") else case.get("name")
        for case in root.iter("testcase")))
    if not selection or None in selection:
        raise ValueError("JUnit report has no named tests")
    identity = report_runner_identity({**environment, "INSIGHTS_CI_PROVIDER": "github"})
    source_time = produced_at.astimezone(UTC).isoformat().replace("+00:00", "Z")
    digest = hashlib.sha256(content).hexdigest()
    metadata = {"tenant_id": environment["INSIGHTS_CI_TENANT_ID"],
                "project_id": environment["INSIGHTS_CI_PROJECT_ID"],
                "source_connection_id": environment["INSIGHTS_CI_SOURCE_CONNECTION_ID"],
                "source_revision": identity["subject_sha"],
                "policy_revision": environment["INSIGHTS_CI_POLICY_REVISION"],
                "produced_at": source_time, "test_source_time": source_time, "selection": selection,
                "tool": {"name": "pytest", "version": "9.0.3", "config_revision": identity["subject_sha"]},
                "report": {"format": "junit", "artifact_id": report_path.name, "version_id": digest,
                           "sha256": digest}, **identity}
    metadata_path.write_text(json.dumps(metadata, sort_keys=True))
    return metadata


def publish_retained(report_path, metadata_path, *, environment=os.environ, client=None):
    if (environment.get("GITHUB_ACTIONS") != "true" or not environment.get("GITHUB_REPOSITORY_ID")
            or environment.get("INSIGHTS_CI_PROVIDER", "github") != "github"):
        raise ValueError("GitHub Actions runner identity is required")
    return publish_report(report_path, metadata_path,
                          environment={**environment, "INSIGHTS_CI_PROVIDER": "github"}, client=client)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--prepare-junit", action="store_true")
    parser.add_argument("report", nargs="?", type=Path)
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
    if args.prepare_junit:
        if args.report is None or args.metadata is None or args.manifest is not None:
            parser.error("preparation requires one report and its metadata path")
        prepare_junit(args.report, args.metadata)
        return
    if args.manifest is not None:
        if args.report is not None or args.metadata is not None:
            parser.error("manifest publication cannot mix single-report arguments")
        receipts = publish_manifest(args.manifest, publish_retained)
    else:
        if args.report is None or args.metadata is None:
            parser.error("publication requires a report and its metadata")
        receipts = [publish_retained(args.report, args.metadata)]
    for receipt in receipts:
        print(json.dumps({"admission_id": receipt["admission_id"], "state": receipt["state"]}))


if __name__ == "__main__":
    main()
