#!/usr/bin/env python3
"""Preview/apply operator-reviewed not-sent evidence for an exact legacy search."""

import argparse
import asyncio
import hashlib
import json
import os
import sys
from pathlib import Path

import boto3
from boto3.dynamodb.conditions import Key
from boto3.dynamodb.types import TypeDeserializer

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.activity.service import ActivityService
from src.budget.enforcement_service import budget_enforcement_service
from src.knowledge.search_connect_recovery import recover
from src.shared.database import get_accounting_session_factory


class EvidenceActivity(ActivityService):
    def read(self, request_id):
        rows = self._table.query(KeyConditionExpression=Key("event_id").eq(f"tool#{request_id}"), ConsistentRead=True, Limit=2).get("Items", [])
        if len(rows) != 1:
            raise ValueError("One original activity receipt is required")
        return rows[0]


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--request", required=True)
    parser.add_argument("--transport-log", required=True, help="Privately retained original Gateway pod logs, independently reviewed by the operator")
    parser.add_argument("--reviewed-transport-sha256", required=True)
    parser.add_argument("--output", required=True)
    parser.add_argument("--apply", action="store_true")
    parser.add_argument("--expected-snapshot")
    args = parser.parse_args()
    request = json.loads(Path(args.request).read_text())
    if set(request) != {
        "account",
        "region",
        "authority_table",
        "tenant_id",
        "run_id",
        "request_id",
        "gateway_request_id",
        "project_id",
        "original_fields",
        "reason",
    }:
        parser.error("Exact request fields are required; no charge override is accepted")
    raw = Path(args.transport_log).read_bytes()
    if hashlib.sha256(raw).hexdigest() != args.reviewed_transport_sha256:
        raise ValueError("Original reviewed transport log changed")
    records = []
    for line in raw.decode().splitlines():
        try:
            record = json.loads(line[line.index("{") :])
        except (ValueError, json.JSONDecodeError):
            continue
        if record.get("request_id") == request["gateway_request_id"] and record.get("module") != "opentelemetry.trace.span":
            records.append(record)
    request["transport_log_sha256"] = args.reviewed_transport_sha256
    aws = boto3.Session(region_name=request["region"])
    identity = aws.client("sts").get_caller_identity()
    if identity["Account"] != request["account"] or request["authority_table"] != os.environ.get("AGENT_AUTHORITY_TABLE"):
        raise ValueError("Target account or protected authority table differs")
    client = aws.client("dynamodb")
    source = {}
    for name, pk, sk in (
        ("launch", f"CHAT-LAUNCH#{request['run_id']}", "LAUNCH"),
        ("teardown", f"CHAT-LAUNCH#{request['run_id']}", "TEARDOWN"),
        ("terminal", f"CHAT-DELIVERY#{request['run_id']}", "TERMINAL"),
    ):
        item = client.get_item(TableName=request["authority_table"], Key={"pk": {"S": pk}, "sk": {"S": sk}}, ConsistentRead=True).get("Item")
        if not item:
            raise ValueError("Original protected run evidence is missing")
        decoded = {k: TypeDeserializer().deserialize(v) for k, v in item.items()}
        source[name] = json.loads(decoded["document"]) if "document" in decoded else decoded
    store = budget_enforcement_service._get_reservations()

    async def run():
        try:
            return await recover(
                get_accounting_session_factory(),
                store,
                EvidenceActivity(),
                request=request,
                records=records,
                source=source,
                actor_id=identity["Arn"].rsplit("/", 1)[0] if ":assumed-role/" in identity["Arn"] else identity["Arn"],
                apply=args.apply,
                expected_snapshot=args.expected_snapshot,
            )
        finally:
            await store.close()

    with os.fdopen(os.open(args.output, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as output:
        result = asyncio.run(run())
        json.dump(result, output, indent=2, sort_keys=True)
    print(json.dumps(result))


if __name__ == "__main__":
    try:
        main()
    except Exception as error:
        print(json.dumps({"error": type(error).__name__, **({"detail": str(error)} if isinstance(error, ValueError) else {})}), file=sys.stderr)
        raise SystemExit(1) from None
