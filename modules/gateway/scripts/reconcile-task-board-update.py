#!/usr/bin/env python3
"""Preview/apply a historical board/artifact/validation-input no-effect audit; never resume."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agentauth.task_board_update_evidence import HistoricalBoardUpdateEvidence
from src.agentauth.task_board_update_recovery import reconcile_board_update
from src.tasks.store import TaskStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, help="Private exact account/table/Task/historical image bindings")
    parser.add_argument("--output", required=True, help="New private preview or receipt file")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-snapshot")
    args = parser.parse_args()
    config = json.loads(Path(args.request).read_text())
    provenance_keys = (
        "account",
        "region",
        "log_group",
        "gateway_request_id",
        "worker_namespace",
        "gateway_namespace",
        "worker_image",
        "gateway_image",
    )
    required = {"requests_table", "authority_table", "validation_table", "task_id", "reason", *provenance_keys}
    if set(config) != required or args.apply and not args.expected_snapshot:
        parser.error("Exact request fields and an expected apply snapshot are required")
    aws = boto3.Session(region_name=config["region"])
    if aws.client("sts").get_caller_identity()["Account"] != config["account"]:
        raise ValueError("AWS account differs from selected target")
    repository = TaskStore(
        table_name=config["requests_table"], authority_table_name=config["authority_table"], dynamodb_client=aws.client("dynamodb")
    )
    evidence = HistoricalBoardUpdateEvidence(aws=aws, **{key: config[key] for key in provenance_keys})
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        result = asyncio.run(
            reconcile_board_update(
                repository,
                evidence=evidence,
                **{key: config[key] for key in ("task_id", "validation_table", "reason")},
                apply=args.apply,
                expected_snapshot=args.expected_snapshot,
            )
        )
        json.dump(result, output, indent=2, sort_keys=True)
    print(json.dumps({key: result[key] for key in ("status", "snapshot", "task_resumed", "tool_output_available")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, **({"detail": str(error)} if isinstance(error, ValueError) else {})}), file=sys.stderr)
        raise SystemExit(1) from None
