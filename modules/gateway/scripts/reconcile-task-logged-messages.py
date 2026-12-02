#!/usr/bin/env python3
"""Preview/apply original AWS Messages usage after metadata or refusal rejection."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3
from botocore.exceptions import ClientError
from sqlalchemy import text

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agentauth.task_budget import task_budget
from src.agentauth.task_historical_usage import HistoricalTaskUsageWriter
from src.agentauth.task_logged_response_evidence import AwsLoggedMessagesEvidence
from src.agentauth.task_logged_response_recovery import reconcile_logged_response
from src.budget.pricing_decisions import price_completed_usage
from src.proxy.pricing_capture import PricingCapture
from src.shared.database import get_accounting_session_factory
from src.tasks.store import TaskStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--output", required=True)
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
        "input_bucket",
        "provider_request_id",
    }
    if set(config) != required or (args.apply and not args.expected_snapshot):
        parser.error("Exact request fields and an expected apply snapshot are required")
    for field, variable in (
        ("requests_table", "WEBHOOK_EVENTS_TABLE"),
        ("authority_table", "AGENT_AUTHORITY_TABLE"),
        ("validation_table", "ADP_VALIDATION_TABLE"),
    ):
        if os.environ.get(variable) != config[field]:
            raise ValueError("Recovery tables must match the ordinary deployed bindings")
    aws = boto3.Session(region_name=config["region"])
    if aws.client("sts").get_caller_identity()["Account"] != config["account"]:
        raise ValueError("AWS account differs from selected target")
    repository = TaskStore(
        table_name=config["requests_table"], authority_table_name=config["authority_table"], dynamodb_client=aws.client("dynamodb")
    )
    budget = task_budget(repository)
    evidence = AwsLoggedMessagesEvidence(aws, **{k: config[k] for k in ("account", "region", "log_group", "input_bucket", "provider_request_id")})

    async def price(proof):
        # The route and usage below come from the independently read AWS log.
        # Constructing this client reads endpoint metadata; no invoke is made.
        capture = PricingCapture(request_id=config["turn_id"], original_model=proof["model_id"])
        capture.forwarded(aws.client("bedrock-runtime"), proof["forwarded_model_id"])
        capture.response(proof["response"], {"ResponseMetadata": {"RequestId": proof["provider_request_id"]}})
        operation = repository._get("TASK_OPS#" + config["task_id"], "MODEL#" + config["turn_id"])
        decision = await price_completed_usage(
            request_id=config["turn_id"],
            org_id=operation["scope"]["tenant"],
            raw_usage=capture.raw_usage,
            evidence=capture.routing,
            api_format="anthropic",
        )
        return decision.to_dict()

    async def run():
        try:
            async with get_accounting_session_factory()() as db:
                if not args.apply and db.bind.dialect.name == "postgresql":
                    await db.execute(text("SET TRANSACTION READ ONLY"))
                return await reconcile_logged_response(
                    repository,
                    budget=budget,
                    writer=HistoricalTaskUsageWriter(db),
                    evidence=evidence,
                    price=price,
                    **{k: config[k] for k in ("task_id", "turn_id", "validation_table", "reason")},
                    apply=args.apply,
                    expected_snapshot=args.expected_snapshot,
                )
        finally:
            await budget.reservations.close()

    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        result = asyncio.run(run())
        json.dump(result, output, indent=2, sort_keys=True)
    print(json.dumps({key: result[key] for key in ("status", "snapshot", "actual_usd", "task_resumed")}))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        detail = {"detail": str(error)} if isinstance(error, ValueError) else {}
        if isinstance(error, ClientError):
            detail = {"operation": error.operation_name, "aws_error": error.response.get("Error", {})}
        print(json.dumps({"error": type(error).__name__, **detail}), file=sys.stderr)
        raise SystemExit(1) from None
