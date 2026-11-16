#!/usr/bin/env python3
"""Preview/apply one independently proved historical v4 Task pre-send failure."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agentauth.task_budget import task_budget
from src.agentauth.task_model_pre_send_evidence import HistoricalV4Evidence
from src.agentauth.task_model_pre_send_recovery import reconcile_pre_send
from src.tasks.store import TaskStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, help="Private JSON file with exact account/Task/Kubernetes/log/table bindings; no secrets")
    parser.add_argument("--output", required=True, help="Private review/receipt JSON file")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-snapshot")
    args = parser.parse_args()
    config = json.loads(Path(args.request).read_text())
    required = {
        "account",
        "region",
        "requests_table",
        "authority_table",
        "validation_table",
        "task_id",
        "turn_id",
        "reason",
        "log_group",
        "kubeconfig",
        "namespace",
        "source_pod",
    }
    if set(config) != required or (args.apply and not args.expected_snapshot):
        parser.error("Exact request fields and an expected apply snapshot are required")
    aws = boto3.Session(region_name=config["region"])
    if aws.client("sts").get_caller_identity()["Account"] != config["account"]:
        raise ValueError("AWS account differs from the selected target")
    repository = TaskStore(
        table_name=config["requests_table"], authority_table_name=config["authority_table"], dynamodb_client=aws.client("dynamodb")
    )
    evidence = HistoricalV4Evidence(
        aws=aws, **{key: config[key] for key in ("account", "region", "log_group", "kubeconfig", "namespace", "source_pod")}
    )
    # Uses normal BG_REDIS_* deployment settings and the instance IAM role.
    budget = task_budget(repository)  # Never accepts a replacement meter namespace.

    async def run():
        try:
            return await reconcile_pre_send(
                repository,
                budget=budget,
                evidence=evidence,
                **{key: config[key] for key in ("task_id", "turn_id", "validation_table", "reason")},
                apply=args.apply,
                expected_snapshot=args.expected_snapshot,
            )
        finally:
            await budget.reservations.close()

    # The full original record contains private operation ownership data.
    # Reserve the receipt sink before any accounting or operation mutation.
    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as handle:
        result = asyncio.run(run())
        json.dump(result, handle, indent=2, sort_keys=True)
    print(json.dumps({key: result[key] for key in ("status", "snapshot", "task_resumed")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, **({"detail": str(error)} if isinstance(error, ValueError) else {})}), file=sys.stderr)
        raise SystemExit(1) from None
