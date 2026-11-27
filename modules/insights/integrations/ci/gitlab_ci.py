"""GitLab CI completion hook for locally retained CI reports."""

import argparse
import json
import os
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[3]))

from insights.scripts.publish_ci_evidence import publish_report
from insights.integrations.ci.manifest import publish_manifest


def publish_retained(report_path, metadata_path, *, environment=os.environ, client=None):
    if environment.get("GITLAB_CI") != "true" or environment.get("INSIGHTS_CI_PROVIDER", "gitlab") != "gitlab":
        raise ValueError("GitLab CI runner identity is required")
    return publish_report(report_path, metadata_path,
                          environment={**environment, "INSIGHTS_CI_PROVIDER": "gitlab"}, client=client)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("report", nargs="?", type=Path)
    parser.add_argument("--metadata", type=Path)
    parser.add_argument("--manifest", type=Path)
    args = parser.parse_args()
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
