#!/usr/bin/env python3
"""Preview/apply exact Project scope repair for an already-measured Chat debit."""

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path

import boto3

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.agentauth.chat_project_accounting_recovery import ChatAccountingEvidence, reconcile_chat_project_receipt
from src.budget.enforcement_service import budget_enforcement_service
from src.shared.database import get_accounting_session_factory


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True, help="Private exact account, tenant, run and operation bindings")
    parser.add_argument("--output", required=True, help="New private preview/receipt file")
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-snapshot")
    args = parser.parse_args()
    config = json.loads(Path(args.request).read_text())
    if set(config) != {"account", "region", "authority_table", "tenant_id", "run_id", "operation_id", "reason"}:
        parser.error("Exact request fields are required; no cost or allocation override is accepted")
    if args.apply and not args.expected_snapshot:
        parser.error("Apply requires the reviewed preview snapshot")
    aws = boto3.Session(region_name=config["region"])
    identity = aws.client("sts").get_caller_identity()
    if identity["Account"] != config["account"] or config["authority_table"] != os.environ.get("AGENT_AUTHORITY_TABLE"):
        raise ValueError("Selected account/authority table differs from the configured runtime")
    store = budget_enforcement_service._get_reservations()

    async def run():
        try:
            return await reconcile_chat_project_receipt(
                get_accounting_session_factory(),
                ChatAccountingEvidence(aws.client("dynamodb"), config["authority_table"]),
                store,
                **{key: config[key] for key in ("tenant_id", "run_id", "operation_id", "reason")},
                actor_id=identity["Arn"].rsplit("/", 1)[0] if ":assumed-role/" in identity["Arn"] else identity["Arn"],
                apply=args.apply,
                expected_snapshot=args.expected_snapshot,
            )
        finally:
            await store.close()

    fd = os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(fd, "w") as output:
        result = asyncio.run(run())
        json.dump(result, output, indent=2, sort_keys=True)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, **({"detail": str(error)} if isinstance(error, ValueError) else {})}), file=sys.stderr)
        raise SystemExit(1) from None
