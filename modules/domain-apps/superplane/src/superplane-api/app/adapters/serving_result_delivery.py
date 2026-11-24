"""Retry publication independently of paid execution and its expired leases."""

import asyncio
import json
import logging
import re

from superplane_contracts.registered_request import is_registered_aws_request

logger = logging.getLogger(__name__)


class ServingResultDelivery:
    def __init__(self, domain_connect, transport, *, operation_connect):
        self.domain_connect = domain_connect
        self.transport = transport
        self.operation_connect = operation_connect
        self.cursor = ""

    async def enqueue(self):
        from harness_jobs.identity import decode_payload, payload_digest

        async with self.operation_connect() as connection:
            rows = await connection.fetch(
                "SELECT o.operation_id,o.org_id,o.workspace_id,o.plan_digest,o.request_payload "
                "FROM harness_operations o JOIN harness_approval_consumption a USING(operation_id) "
                "WHERE o.operation_id>$1 AND a.org_id=o.org_id AND a.workspace_id=o.workspace_id "
                "AND a.plan_digest=o.plan_digest "
                "AND o.request_payload::jsonb->'parameters'->>'registered_spot' IN ('true','false') "
                "AND o.request_payload::jsonb->'parameters'->>'product_run_id' IS NOT NULL "
                "ORDER BY o.operation_id LIMIT 100",
                self.cursor,
            )
        async with self.domain_connect() as connection:
            for row in rows:
                request = decode_payload(row["request_payload"])
                if payload_digest(request) != row["plan_digest"]:
                    raise ValueError("original report request changed")
                if not is_registered_aws_request(request.parameters):
                    continue
                await connection.execute(
                    "INSERT INTO controller_operation_reports "
                    "(operation_id,org_id,workspace_id,plan_digest,product_run_id) "
                    "VALUES($1,$2::text::uuid,$3::text::uuid,$4,$5) ON CONFLICT(operation_id) DO NOTHING",
                    row["operation_id"],
                    row["org_id"],
                    row["workspace_id"],
                    row["plan_digest"],
                    request.parameters["product_run_id"],
                )
        self.cursor = rows[-1]["operation_id"] if len(rows) == 100 else ""

    async def drain_once(self):
        await self.enqueue()
        async with self.domain_connect() as connection:
            rows = await connection.fetch(
                "SELECT operation_id,org_id::text,workspace_id::text,plan_digest AS sha256 "
                "FROM controller_operation_reports WHERE "
                "COALESCE(delivery_receipt_json::jsonb->>'final','false') <> 'true' "
                "AND delivery_after<=now() "
                "ORDER BY delivery_after,operation_id LIMIT 25"
            )
        delivered = []
        for row in rows:
            try:
                receipt = await self.transport.post(
                    "/serving-result", {"domain": "superplane", **dict(row)}
                )
                if (
                    receipt.get("operation_id") != row["operation_id"]
                    or receipt.get("sha256") != row["sha256"]
                    or not receipt.get("comment_id")
                    or type(receipt.get("final")) is not bool
                    or not receipt.get("report_sha256")
                ):
                    raise ValueError("serving delivery receipt differs")
                async with self.domain_connect() as connection:
                    await connection.execute(
                        "UPDATE controller_operation_reports SET delivery_receipt_json=$2, "
                        "delivery_error=NULL, delivery_after=now()+interval '30 seconds' "
                        "WHERE operation_id=$1 AND plan_digest=$3 "
                        "AND (delivery_receipt_json IS NULL OR delivery_receipt_json=$2)",
                        row["operation_id"],
                        json.dumps(receipt, sort_keys=True, separators=(",", ":")),
                        row["sha256"],
                    )
                delivered.append(row["operation_id"])
            except asyncio.CancelledError:
                raise
            except Exception as error:
                async with self.domain_connect() as connection:
                    await connection.execute(
                        "UPDATE controller_operation_reports SET "
                        "delivery_attempts=delivery_attempts+1, "
                        "delivery_error='publication_deferred', "
                        "delivery_after=now()+interval '30 seconds' "
                        "WHERE operation_id=$1 "
                        "AND COALESCE(delivery_receipt_json::jsonb->>'final','false') <> 'true'",
                        row["operation_id"],
                    )
                operation_id = str(row["operation_id"])
                logger.warning(
                    "Serving result publication deferred operation_id=%s exception_type=%s",
                    operation_id
                    if re.fullmatch(
                        r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", operation_id
                    )
                    else "unavailable",
                    type(error).__name__,
                    exc_info=False,
                )
        return tuple(delivered)
