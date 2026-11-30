"""Activity service — DynamoDB query logic for agent invocations.

Reads from the `webhook-events` table (owned by agent-factory) via its GSIs:
- `user-index` (PK=user_id, SK=arrived_at)
- `tenant-index` (PK=tenant_id, SK=arrived_at)
- `root-human-index` (PK=root_human_id, SK=arrived_at) — sparse, chain-attributed
- `correlation-index` (PK=correlation_id, SK=arrived_at) — chain assembly

Also queries the base table directly (PK=event_id, SK=arrived_at) for O(1)
single-invocation lookups.

Key design decisions:
- Table name resolved from env var WEBHOOK_EVENTS_TABLE (set via SSM in prod).
- Missing GSI/table → returns empty result with a warning log, never 500.
- Cursor is base64(json(LastEvaluatedKey)), opaque to client.

Phase 6 additions (issue #1461):
- Lineage enrichment: map parent_invocation_id, trigger_kind, root_human_id,
  is_human_rooted from DynamoDB item fields (written by webhook-ingress).
- Chain query: retrieve all invocations sharing a correlation_id, build a tree
  by parent_invocation_id, with depth cap and user/tenant scoping.
"""

import base64
import csv
import io
import json
import logging
import os
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Attr, Key
from botocore.exceptions import BotoCoreError, ClientError

from src.activity.liveness import OBSERVED_TERMINAL_STATUSES, compute_liveness
from src.activity.records import activity_record, current_activity_time, invocation_filter, invocation_record, invocation_topic
from src.activity.schemas import (
    TOOL_ORIGINS,
    ChainListResponse,
    ChainSummary,
    InvocationChainItem,
    InvocationChainResponse,
    InvocationItem,
    InvocationListResponse,
    ToolOrigin,
    TriggerKind,
)

logger = logging.getLogger("bedrockgateway.activity")

# Default table name; overridden via env or constructor arg for testability.
_DEFAULT_TABLE_NAME = "adp-dev-webhook-events"

# Maximum number of items to retrieve for a chain view (prevents unbounded reads).
_CHAIN_DEPTH_CAP = 50

# Statuses that represent a delivery which produced NO agent run. Hidden from the
# board and from chain descendants unless the caller asks for them
# (include_non_triggering / the "Show all events" toggle — issues #1658, #3708).
#
# Issue #4020 added `blocked` (loop/validation guard stopped the spawn) and
# `skipped` (worker deduplicated a redelivery). Both are non-runs and belong in
# the same bucket as no_op — the smoke test in #4020 expects them under
# "Show all events". This list was previously duplicated at four call sites;
# it is defined once so the set cannot drift between the flat list, the chain
# view, and the descendant fetch.
NON_TRIGGERING_STATUSES = ["no_op", "webhook_received", "blocked", "skipped", "tool_denied"]


def _get_table_name() -> str:
    return os.environ.get("WEBHOOK_EVENTS_TABLE", _DEFAULT_TABLE_NAME)


def _encode_cursor(last_evaluated_key: dict) -> str:
    """Encode DynamoDB LastEvaluatedKey as an opaque base64 cursor."""
    return base64.urlsafe_b64encode(json.dumps(last_evaluated_key).encode()).decode()


def _decode_cursor(cursor: str) -> dict:
    """Decode an opaque base64 cursor back to DynamoDB ExclusiveStartKey.

    Raises ValueError on malformed input.
    """
    try:
        raw = base64.urlsafe_b64decode(cursor.encode())
        key = json.loads(raw)
        if not isinstance(key, dict):
            raise ValueError("Cursor must decode to a JSON object")
        return key
    except (json.JSONDecodeError, UnicodeDecodeError, Exception) as exc:
        raise ValueError(f"Invalid cursor: {exc}") from exc


@dataclass(frozen=True)
class WorkActivityPage:
    items: list[InvocationItem]
    direct_cursor: str | None
    descendant_cursor: str | None
    coverage: list[dict[str, str]] = field(default_factory=list)


class ActivitySourceUnavailableError(Exception):
    """The chat query cannot establish that this Activity index was readable."""


class ActivityService:
    """Service for querying agent invocation records from DynamoDB."""

    def __init__(self, table_name: str | None = None, dynamodb_resource=None):
        """Initialize the activity service.

        Args:
            table_name: Override DynamoDB table name (for testing).
            dynamodb_resource: Override boto3 DynamoDB resource (for testing).
        """
        self._table_name = table_name or _get_table_name()
        self._dynamodb = dynamodb_resource or boto3.resource("dynamodb", region_name=os.environ.get("AWS_REGION", "us-east-1"))
        self._table = self._dynamodb.Table(self._table_name)

    def record_tool_call(
        self,
        *,
        receipt_id: str,
        user_id: str,
        tenant_id: str,
        tool: str,
        estimated_cost_usd: Decimal,
        run_id: str | None,
        task_id: str | None = None,
        story_id: str | None = None,
        team_id: str | None = None,
        request_id: str | None = None,
        execution_id: str | None = None,
        consent_source: str | None = None,
        origin: ToolOrigin | None = None,
    ) -> None:
        item = {
            "event_id": f"tool#{receipt_id}",
            "arrived_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            "user_id": user_id,
            "tenant_id": tenant_id,
            "channel": "tool",
            "status": "tool_authorized",
            "topic": tool.replace("___", ".", 1),
            "tool_name": tool,
            "receipt_id": receipt_id,
            "call_id": receipt_id,
            "estimated_cost_usd": estimated_cost_usd,
            "settled_cost_usd": None,
            "accounting_status": "estimate_only",
            "observed_usage_status": "not_observed",
            "reservation_status": "estimated_hold",
        }
        if request_id:
            item["request_id"] = request_id
        if origin is not None:
            if origin not in TOOL_ORIGINS:
                raise ValueError("invalid tool origin")
            item["origin"] = origin
        if execution_id:
            item["execution_id"] = execution_id
        if run_id:
            item["run_id"] = run_id
        if team_id:
            item["team_id"] = team_id
        if task_id:
            item["task_id"] = task_id
        if story_id:
            item["story_id"] = story_id
        if consent_source:
            # #8387: whether the owner ticked the tool ("explicit") or the tenant posture granted it ("default").
            item["consent_source"] = consent_source
        self._table.put_item(Item=item, ConditionExpression="attribute_not_exists(event_id)")

    def record_tool_denial(self, **identity):
        from src.activity.tool_calls import record_tool_denial

        record_tool_denial(self._table, **identity)

    def record_tool_outcome(
        self,
        *,
        receipt_id: str,
        tenant_id: str,
        user_id: str,
        team_id: str,
        run_id: str | None,
        tool: str,
        request_id: str,
        execution_id: str,
        result_status: str,
        cleanup_status: str | None = None,
    ) -> None:
        response = self._table.query(
            KeyConditionExpression=Key("event_id").eq(f"tool#{receipt_id}"),
            ConsistentRead=True,
            Limit=2,
        )
        items = response.get("Items", [])
        if len(items) != 1:
            raise ValueError("tool activity not found")
        item = items[0]
        identity = {
            "channel": "tool",
            "status": "tool_authorized",
            "receipt_id": receipt_id,
            "tenant_id": tenant_id,
            "user_id": user_id,
            "team_id": team_id,
            "run_id": run_id,
            "tool_name": tool,
            "request_id": request_id,
        }
        if any(item.get(key) != value for key, value in identity.items()):
            raise ValueError("tool activity not found")
        if item.get("execution_id") not in (None, execution_id):
            raise ValueError("tool activity not found")

        previous_result = item.get("result_status")
        previous_cleanup = item.get("cleanup_status")
        terminal = {"confirmed", "failed"}
        if previous_result in terminal and result_status != previous_result:
            result_status = previous_result
        if previous_cleanup == "confirmed":
            cleanup_status = "confirmed"
        if cleanup_status is None:
            cleanup_status = previous_cleanup
        condition = Attr("event_id").exists()
        for key, value in identity.items():
            condition &= Attr(key).eq(value) if value is not None else Attr(key).not_exists()
        condition &= Attr("execution_id").eq(execution_id) if item.get("execution_id") else Attr("execution_id").not_exists()
        for key, value in (("result_status", previous_result), ("cleanup_status", previous_cleanup)):
            condition &= Attr(key).eq(value) if value is not None else Attr(key).not_exists()

        updates = {"execution_id": execution_id, "result_status": result_status}
        if cleanup_status is not None:
            updates["cleanup_status"] = cleanup_status
        try:
            self._table.update_item(
                Key={"event_id": item["event_id"], "arrived_at": item["arrived_at"]},
                UpdateExpression="SET " + ", ".join(f"#{key} = :{key}" for key in updates),
                ExpressionAttributeNames={f"#{key}": key for key in updates},
                ExpressionAttributeValues={f":{key}": value for key, value in updates.items()},
                ConditionExpression=condition,
            )
        except ClientError as exc:
            if exc.response.get("Error", {}).get("Code") == "ConditionalCheckFailedException":
                raise ValueError("tool activity changed") from None
            raise

    def record_tool_accounting(self, *, receipt_id, tenant_id, user_id, tool, status, decision=None):
        """Attach trusted usage settlement; uncertain calls keep their original bound.

        This is an internal writer, never a client-provided outcome. The normal
        SQL usage transaction must commit before a caller reports settlement.
        """
        if status not in {"pending", "settled", "not_started"}:
            raise ValueError("invalid accounting status")
        items = self._table.query(KeyConditionExpression=Key("event_id").eq(f"tool#{receipt_id}"), ConsistentRead=True, Limit=2).get("Items", [])
        identity = {"receipt_id": receipt_id, "tenant_id": tenant_id, "user_id": user_id, "tool_name": tool, "channel": "tool"}
        if len(items) != 1 or any(items[0].get(key) != value for key, value in identity.items()):
            raise ValueError("tool activity not found")
        item = items[0]
        if item.get("accounting_status") in {"settled", "not_started"}:
            return
        updates = {"accounting_status": status, "observed_usage_status": "unknown", "reservation_status": "estimated_hold"}
        if status != "pending":
            if not isinstance(decision, dict) or decision.get("request_id") != receipt_id or decision.get("org_id") != tenant_id:
                raise ValueError("tool settlement identity mismatch")
            amount = Decimal(decision["ledger_cost_usd"])
            if not amount.is_finite() or amount < 0 or (status == "not_started" and amount != 0):
                raise ValueError("invalid tool settlement")
            updates.update(
                settled_cost_usd=amount,
                observed_usage_status="provider_reported" if status == "settled" else "not_started",
                reservation_status="settled_overlap" if status == "settled" else "released",
                pricing_decision=decision,
            )
        condition = Attr("accounting_status").eq(item["accounting_status"])
        for key, value in identity.items():
            condition &= Attr(key).eq(value)
        self._table.update_item(
            Key={"event_id": item["event_id"], "arrived_at": item["arrived_at"]},
            UpdateExpression="SET " + ", ".join(f"#{key} = :{key}" for key in updates),
            ExpressionAttributeNames={f"#{key}": key for key in updates},
            ExpressionAttributeValues={f":{key}": value for key, value in updates.items()},
            ConditionExpression=condition,
        )

    def export_tool_calls(self, *, tenant_id: str, since: date, until: date, format: str) -> bytes:
        if until < since:
            raise ValueError("end date precedes start date")
        if format not in {"csv", "parquet"}:
            raise ValueError("unsupported export format")
        fields = (
            "call_id",
            "task_id",
            "story_id",
            "tenant_id",
            "user_id",
            "team_id",
            "tool",
            "estimated_cost_usd",
            "receipt_id",
            "run_id",
            "occurred_at",
            "decision",
            "settled_cost_usd",
            "accounting_status",
            "observed_usage_status",
            "reservation_status",
            "request_id",
            "execution_id",
            "result_status",
            "cleanup_status",
        )
        rows = []
        query = {
            "IndexName": "tenant-index",
            "KeyConditionExpression": Key("tenant_id").eq(tenant_id)
            & Key("arrived_at").between(
                f"{since.isoformat()}T00:00:00.000Z",
                f"{until.isoformat()}T23:59:59.999Z",
            ),
            "FilterExpression": Attr("channel").eq("tool") & Attr("status").eq("tool_authorized"),
        }
        while True:
            page = self._table.query(**query)
            for item in page.get("Items", []):
                rows.append(
                    {
                        "call_id": item.get("call_id") or item.get("receipt_id"),
                        "task_id": item.get("task_id"),
                        "story_id": item.get("story_id"),
                        "tenant_id": item["tenant_id"],
                        "user_id": item["user_id"],
                        "team_id": item.get("team_id"),
                        "tool": item["tool_name"],
                        "estimated_cost_usd": item.get("estimated_cost_usd"),
                        "settled_cost_usd": item.get("settled_cost_usd"),
                        "accounting_status": item.get("accounting_status", "unknown"),
                        "observed_usage_status": item.get("observed_usage_status", "unknown"),
                        "reservation_status": item.get("reservation_status", "unknown"),
                        "request_id": item.get("request_id"),
                        "execution_id": item.get("execution_id"),
                        "result_status": item.get("result_status", "unknown"),
                        "cleanup_status": item.get("cleanup_status", "unknown"),
                        "receipt_id": item["receipt_id"],
                        "run_id": item.get("run_id"),
                        "occurred_at": item["arrived_at"],
                        "decision": "allow",
                    }
                )
            if "LastEvaluatedKey" not in page:
                break
            query["ExclusiveStartKey"] = page["LastEvaluatedKey"]

        if format == "csv":
            stream = io.StringIO(newline="")
            writer = csv.DictWriter(stream, fieldnames=fields)
            writer.writeheader()
            writer.writerows(rows)
            return stream.getvalue().encode("utf-8")

        import pyarrow as pa
        import pyarrow.parquet as pq

        schema = pa.schema(
            [pa.field(name, pa.decimal128(20, 10) if name in {"estimated_cost_usd", "settled_cost_usd"} else pa.string()) for name in fields]
        )
        stream = io.BytesIO()
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), stream)
        return stream.getvalue()

    def query_by_user(
        self,
        user_id: str,
        *,
        tenant_id: str | None = None,
        page_size: int = 20,
        last_key: str | None = None,
        status: str | None = None,
        channel: str | None = None,
        persona: str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_non_triggering: bool = False,
    ) -> InvocationListResponse:
        """Query invocations for a specific user via user-index + root-human-index.

        Issue #3705: Queries BOTH user-index (direct runs) and root-human-index
        (chain runs attributed to this user via root_human_id) for list-parity
        with the stats dashboard. Merges with dedup on event_id. Falls back to
        user-index-only if root-human-index is missing.

        Args:
            user_id: The user's ID (from token, never from request param).
            page_size: Max items to read from DDB before filtering.
            last_key: Opaque pagination cursor.
            status: Optional filter on invocation status.
            channel: Optional filter on channel.
            persona: Optional filter on persona.
            since: ISO 8601 lower-bound on arrived_at (inclusive).
            until: ISO 8601 upper-bound on arrived_at (inclusive).
            include_non_triggering: If False (default), exclude no_op and
                webhook_received rows. Ignored when an explicit status filter
                is provided.

        Returns:
            InvocationListResponse with items, count, and optional next cursor.
        """
        # Primary query: direct runs (user_id = caller)
        primary = self._execute_query(
            index_name="user-index",
            partition_key_name="user_id",
            partition_key_value=user_id,
            extra_filter_tenant_id=tenant_id,
            page_size=page_size,
            last_key=last_key,
            status=status,
            channel=channel,
            persona=persona,
            since=since,
            until=until,
            include_non_triggering=include_non_triggering,
        )

        # Secondary query: chain runs attributed via root_human_id
        # Only fetch if we have no cursor (first page) or cursor belongs to user-index.
        # On paginated calls, root-human-index items are already merged from page 1;
        # we fetch them again to ensure completeness but dedup handles overlap.
        secondary = self._execute_query(
            index_name="root-human-index",
            partition_key_name="root_human_id",
            partition_key_value=user_id,
            extra_filter_tenant_id=tenant_id,
            page_size=page_size,
            last_key=None,  # root-human-index has its own key space
            status=status,
            channel=channel,
            persona=persona,
            since=since,
            until=until,
            include_non_triggering=include_non_triggering,
        )

        # If secondary returned nothing (GSI missing or no chain runs), return primary as-is
        if not secondary.items:
            return primary

        # Merge with dedup on invocation_id, sorted by invoked_at descending
        seen_ids: set[str] = set()
        merged: list[InvocationItem] = []

        for item in primary.items:
            if item.invocation_id not in seen_ids:
                seen_ids.add(item.invocation_id)
                merged.append(item)

        for item in secondary.items:
            if item.invocation_id not in seen_ids:
                seen_ids.add(item.invocation_id)
                merged.append(item)

        # Sort merged by invoked_at descending (newest first)
        merged.sort(key=lambda x: x.invoked_at or "", reverse=True)

        # Trim to page_size
        trimmed = merged[:page_size]

        # Preserve the primary cursor for pagination (user-index drives pagination)
        return InvocationListResponse(
            items=trimmed,
            count=len(trimmed),
            last_key=primary.last_key,
        )

    def query_work_by_user(
        self,
        user_id: str,
        *,
        tenant_id: str,
        page_size: int,
        since: str,
        until: str,
        direct_cursor: str | None = None,
        descendant_cursor: str | None = None,
        first_page: bool = True,
    ) -> WorkActivityPage:
        """Page direct and root-attributed indexes independently for chat reads.

        A missing cursor after page one means that index is exhausted, rather
        than a request to reread its first page. The tenant filter applies to
        both indexes even when an opaque index cursor is supplied.
        Query whole boundary seconds so mixed timestamp precision cannot omit
        records; the chat projection applies the exact half-open datetime filter.
        """
        index_since = datetime.fromisoformat(since.replace("Z", "+00:00")).astimezone(UTC).isoformat(timespec="seconds").removesuffix("+00:00")
        index_until = datetime.fromisoformat(until.replace("Z", "+00:00")).astimezone(UTC).isoformat(timespec="seconds").replace("+00:00", "Z")
        coverage: list[dict[str, str]] = []

        def page(index_name: str, partition_key_name: str, cursor: str | None) -> InvocationListResponse:
            source = "activity_direct" if index_name == "user-index" else "activity_descendants"
            if not first_page and cursor is None:
                return InvocationListResponse(items=[], count=0, last_key=None)
            try:
                response = self._execute_query(
                    index_name=index_name,
                    partition_key_name=partition_key_name,
                    partition_key_value=user_id,
                    extra_filter_tenant_id=tenant_id,
                    page_size=page_size,
                    last_key=cursor,
                    status=None,
                    channel=None,
                    persona=None,
                    since=index_since,
                    until=index_until,
                    strict_missing=True,
                )
            except ActivitySourceUnavailableError:
                coverage.append({"source": source, "status": "unavailable", "reason": "index_missing"})
                return InvocationListResponse(items=[], count=0, last_key=None)
            except (ClientError, BotoCoreError):
                coverage.append({"source": source, "status": "unavailable", "reason": "provider_failure"})
                return InvocationListResponse(items=[], count=0, last_key=None)
            coverage.append({"source": source, "status": "available", "reason": "queried"})
            return response

        direct = page("user-index", "user_id", direct_cursor)
        descendants = page("root-human-index", "root_human_id", descendant_cursor)
        return WorkActivityPage(
            items=direct.items + descendants.items,
            direct_cursor=direct.last_key,
            descendant_cursor=descendants.last_key,
            coverage=coverage,
        )

    def query_by_tenant(
        self,
        tenant_id: str,
        *,
        page_size: int = 20,
        last_key: str | None = None,
        status: str | None = None,
        channel: str | None = None,
        persona: str | None = None,
        since: str | None = None,
        until: str | None = None,
        user_id: str | None = None,
        include_non_triggering: bool = False,
    ) -> InvocationListResponse:
        """Query invocations for a tenant via tenant-index GSI.

        Args:
            tenant_id: The tenant/org ID (from token for org admins).
            page_size: Max items to read from DDB before filtering.
            last_key: Opaque pagination cursor.
            status: Optional filter on invocation status.
            channel: Optional filter on channel.
            persona: Optional filter on persona.
            since: ISO 8601 lower-bound on arrived_at (inclusive).
            until: ISO 8601 upper-bound on arrived_at (inclusive).
            user_id: Optional admin filter to a single user within tenant.
            include_non_triggering: If False (default), exclude no_op and
                webhook_received rows. Ignored when an explicit status filter
                is provided.

        Returns:
            InvocationListResponse with items, count, and optional next cursor.
        """
        return self._execute_query(
            index_name="tenant-index",
            partition_key_name="tenant_id",
            partition_key_value=tenant_id,
            page_size=page_size,
            last_key=last_key,
            status=status,
            channel=channel,
            persona=persona,
            since=since,
            until=until,
            extra_filter_user_id=user_id,
            include_non_triggering=include_non_triggering,
        )

    def _execute_query(
        self,
        *,
        index_name: str,
        partition_key_name: str,
        partition_key_value: str,
        page_size: int,
        last_key: str | None,
        status: str | None,
        channel: str | None,
        persona: str | None,
        since: str | None,
        until: str | None,
        extra_filter_user_id: str | None = None,
        extra_filter_tenant_id: str | None = None,
        include_non_triggering: bool = False,
        strict_missing: bool = False,
    ) -> InvocationListResponse:
        """Execute a DynamoDB Query with shared logic for both endpoints.

        Handles:
        - KeyConditionExpression on PK + optional SK range (since/until)
        - FilterExpression for status, channel, persona, user_id
        - Pagination via ExclusiveStartKey / LastEvaluatedKey
        - Missing GSI/table → empty result (deploy-order-independent)
        """
        # Build KeyConditionExpression
        key_condition = Key(partition_key_name).eq(partition_key_value)

        # An unbounded lexical sort puts UUID-keyed accounting receipts ahead
        # of timestamp-keyed runs, potentially exhausting every bounded page.
        until = until or current_activity_time()
        # Preserve explicit date bounds; ordinary activity ends at the present.
        if since and until:
            key_condition = key_condition & Key("arrived_at").between(since, until)
        elif since:
            key_condition = key_condition & Key("arrived_at").gte(since)
        elif until:
            key_condition = key_condition & Key("arrived_at").lte(until)

        # Build FilterExpression
        filter_expression = invocation_filter()
        if status:
            filter_expression &= Attr("status").eq(status)
        elif not include_non_triggering:
            # Default: exclude non-triggering statuses so the board shows only
            # actual agent runs. An explicit status filter takes precedence (the
            # user chose to see that specific status).
            cond = ~Attr("status").is_in(NON_TRIGGERING_STATUSES)
            filter_expression &= cond
        if extra_filter_tenant_id is not None:
            cond = Attr("tenant_id").eq(extra_filter_tenant_id)
            filter_expression = (filter_expression & cond) if filter_expression else cond
        if channel:
            cond = Attr("channel").eq(channel)
            filter_expression = (filter_expression & cond) if filter_expression else cond
        if persona:
            cond = Attr("persona").eq(persona)
            filter_expression = (filter_expression & cond) if filter_expression else cond
        if extra_filter_user_id:
            cond = Attr("user_id").eq(extra_filter_user_id)
            filter_expression = (filter_expression & cond) if filter_expression else cond

        # Build query kwargs
        query_kwargs: dict = {
            "IndexName": index_name,
            "KeyConditionExpression": key_condition,
            "ScanIndexForward": False,  # newest first
            "Limit": page_size,
        }
        if filter_expression:
            query_kwargs["FilterExpression"] = filter_expression
        if last_key:
            query_kwargs["ExclusiveStartKey"] = _decode_cursor(last_key)

        # Issue #1757: DynamoDB applies `Limit` to rows read BEFORE the
        # FilterExpression. The webhook-events table is dominated by no_op rows
        # (bot status-comment events), so a single page of `page_size` rows
        # typically yields only 1-2 triggering runs after filtering — even though
        # many more exist on later pages (LastEvaluatedKey set). The board then
        # showed "far fewer runs than expected". Fix: accumulate across pages
        # until we have page_size POST-FILTER items or the index is exhausted,
        # bounded by a max-page cap so a pathological all-no_op chain can't loop
        # unboundedly.
        items: list[InvocationItem] = []
        next_cursor: str | None = None
        max_pages = 20  # backstop: read at most max_pages * page_size raw rows
        pages = 0
        try:
            while True:
                pages += 1
                response = self._table.query(**query_kwargs)
                items.extend(self._map_item(it) for it in response.get("Items", []) if activity_record(it))
                lek = response.get("LastEvaluatedKey")
                # Stop when we have enough POST-FILTER items, the index is
                # exhausted, or we hit the page-read backstop. The next cursor is
                # DDB's own LastEvaluatedKey (no synthetic cursor — keeps resume
                # correct against the GSI key schema). We may return slightly more
                # than page_size filtered items from the final raw page; that's
                # harmless and avoids fragile cursor reconstruction.
                if len(items) >= page_size or lek is None or pages >= max_pages:
                    if lek is not None:
                        next_cursor = _encode_cursor(lek)
                    break
                query_kwargs["ExclusiveStartKey"] = lek
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in ("ValidationException", "ResourceNotFoundException"):
                if strict_missing:
                    raise ActivitySourceUnavailableError("activity index unavailable") from None
                # Missing GSI or table — deploy-order gap; return empty.
                logger.warning(
                    "DynamoDB query failed (likely missing GSI/table) — returning empty",
                    extra={
                        "index_name": index_name,
                        "error_code": error_code,
                        "error_message": str(exc),
                    },
                )
                return InvocationListResponse(items=[], count=0, last_key=None)
            raise

        return InvocationListResponse(items=items, count=len(items), last_key=next_cursor)

    @staticmethod
    def _map_item(item: dict) -> InvocationItem:
        """Map a raw DynamoDB item to the InvocationItem schema."""
        # Issue #1653: Derive completed_at from status_updated_at for terminal statuses
        status = item.get("status")
        arrived_at = item.get("arrived_at", "")
        # Issue #4020: `blocked` (guard stopped the spawn) and `skipped` (worker
        # deduplicated a redelivery) are terminal too — the row will never be
        # updated again, so completed_at should be derived for them as well.
        #
        # Issue #4176: this set used to be an inline literal here. It now lives in
        # liveness.py as OBSERVED_TERMINAL_STATUSES and is imported back, so the
        # completed_at derivation and the liveness verdict cannot disagree about
        # which statuses represent a positively-observed exit.
        # Pending GitLab cancellations persist their exact completion time with
        # the durable receipt. Older rows lack the last-transition attribute (or
        # still carry its queued value); read that recorded completion without
        # rewriting the row or replaying cancellation. A timestamp alone never
        # makes a nonterminal status terminal.
        completed_at = (item.get("completed_at") or item.get("status_updated_at")) if status in OBSERVED_TERMINAL_STATUSES else None

        return InvocationItem(
            # Issue #1756: the DDB webhook-events row keys the invocation by
            # `event_id` (the message_id). There is NO `invocation_id`/`pk`
            # attribute, so the old `.get("invocation_id", .get("pk"))` always
            # fell through to "" — leaving invocation_id BLANK on every item,
            # which broke the cost-join (cost_map.get("")) so per-run cost never
            # rendered. Fall back to event_id.
            invocation_id=item.get("invocation_id") or item.get("pk") or item.get("event_id", ""),
            invoked_at=arrived_at,
            channel=item.get("channel"),
            product_id=item.get("product_id"),
            project_id=item.get("project_id"),
            status=status,
            tool_name=item.get("tool_name") if item.get("channel") == "tool" else None,
            receipt_id=item.get("receipt_id") if item.get("channel") == "tool" else None,
            estimated_cost_usd=item.get("estimated_cost_usd") if item.get("channel") == "tool" else None,
            settled_cost_usd=item.get("settled_cost_usd") if item.get("channel") == "tool" else None,
            accounting_status=item.get("accounting_status", "unknown") if item.get("channel") == "tool" else None,
            observed_usage_status=item.get("observed_usage_status", "unknown") if item.get("channel") == "tool" else None,
            reservation_status=item.get("reservation_status", "unknown") if item.get("channel") == "tool" else None,
            request_id=item.get("request_id") if item.get("channel") == "tool" else None,
            execution_id=item.get("execution_id") if item.get("channel") == "tool" else None,
            result_status=item.get("result_status", "unknown") if item.get("channel") == "tool" else None,
            cleanup_status=item.get("cleanup_status", "unknown") if item.get("channel") == "tool" else None,
            # Issue #4176: derived, not stored. "unverifiable" means we could not
            # learn whether this run is alive — it is NOT a claim that it exited.
            # Issue #4235: dated from `status_updated_at` (last signal) so a
            # healthy multi-day run is not called unverifiable for its age alone.
            liveness=None
            if item.get("channel") == "tool"
            else compute_liveness(
                status,
                arrived_at,
                datetime.now(UTC),
                status_updated_at=item.get("status_updated_at"),
            ),
            status_updated_at=item.get("status_updated_at"),
            topic=invocation_topic(item),
            persona=item.get("persona"),
            summary=item.get("summary"),
            source_url=item.get("source_url"),
            repo=item.get("repo"),
            issue_number=_safe_int(item.get("issue_number")),
            correlation_id=item.get("correlation_id"),
            run_id=item.get("run_id"),
            # Issue #1653: error_message, completed_at, run_log_url
            error_message=item.get("error_message"),
            # Issue #4020: why a no_op/blocked/skipped delivery produced no run
            skip_reason=item.get("skip_reason"),
            # Issue #4187: why a spend cap stopped a budget_stopped run
            stop_reason=item.get("stop_reason"),
            completed_at=completed_at,
            run_log_url=item.get("check_run_url"),
            # Issue #3069: S3 transcript key
            transcript_key=item.get("transcript_key"),
            # Phase 6 lineage fields (#1461)
            trigger_kind=_derive_trigger_kind(item),
            triggered_by_invocation_id=item.get("parent_invocation_id"),
            triggered_by_topic=item.get("parent_topic"),
            root_human_id=item.get("root_human_id"),
            is_human_rooted=item.get("is_human_rooted", True),
        )

    def get_chain_bounded(
        self,
        correlation_id: str,
        *,
        tenant_id: str,
        deadline: float,
        cancelled: Callable[[], bool],
    ) -> InvocationChainResponse:
        return self.get_chain(
            correlation_id,
            tenant_id=tenant_id,
            deadline=deadline,
            cancelled=cancelled,
            page_cap=20,
            preserve_errors=True,
        )

    def get_chain(
        self,
        correlation_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
        depth_cap: int = _CHAIN_DEPTH_CAP,
        include_non_triggering: bool = False,
        deadline: float | None = None,
        cancelled: Callable[[], bool] | None = None,
        page_cap: int | None = 20,
        preserve_errors: bool = False,
    ) -> InvocationChainResponse:
        """Retrieve all invocations sharing a correlation_id and build a tree.

        Authorization (#5668): every returned row must match the requested tenant
        and, for self reads, user_id or root_human_id. A shared correlation ID is
        not ownership proof. Sparse historical rows lacking owner proof are omitted;
        the tree may show an authorized descendant as an orphaned root.
        Admin callers supply tenant only after their cross-user permission check.

        Issue #3708: When include_non_triggering is False (default), excludes
        no_op and webhook_received statuses — the same convention as the flat
        list endpoints (Issue #1658). This prevents webhook echoes from
        appearing as phantom child runs in the chain view. The depth_cap is
        applied AFTER filtering, so cap budget is not wasted on echoes.

        Depth cap: returns at most `depth_cap` items. If more exist, sets
        `depth_capped=True` in the response.

        Tree construction: builds by parent_invocation_id. Items without a
        parent are roots. Falls back to flat date-ordered list if no parent
        edges exist (pre-feature rows).
        """
        if not user_id and not tenant_id:
            return InvocationChainResponse(
                correlation_id=correlation_id,
                items=[],
                total_count=0,
                depth_capped=False,
            )

        # Query all items sharing this correlation_id via the correlation-index
        # GSI (PK=correlation_id, SK=arrived_at). A Query is bounded and cheap.
        # Apply visibility per row; correlation membership cannot confer authority.
        status_filter = None
        if not include_non_triggering:
            status_filter = ~Attr("status").is_in(NON_TRIGGERING_STATUSES)

        # Tenant scoping is still applied as a FilterExpression (tenant_id is
        # always present on every row, so it's safe as a per-row filter).
        filter_expr = None
        if tenant_id is not None:
            filter_expr = Attr("tenant_id").eq(tenant_id)
            if status_filter:
                filter_expr = filter_expr & status_filter
        elif status_filter:
            filter_expr = status_filter

        if user_id is not None:
            owner_filter = Attr("user_id").eq(user_id) | Attr("root_human_id").eq(user_id)
            filter_expr = (filter_expr & owner_filter) if filter_expr is not None else owner_filter
        filter_expr = invocation_filter() & filter_expr if filter_expr is not None else invocation_filter()

        all_items: list[dict] = []
        depth_capped = False

        try:
            query_kwargs: dict = {
                "IndexName": "correlation-index",
                "KeyConditionExpression": Key("correlation_id").eq(correlation_id),
                "ScanIndexForward": True,  # ascending arrived_at = chain order
            }
            if filter_expr is not None:
                query_kwargs["FilterExpression"] = filter_expr

            pages_read = 0
            while True:
                if cancelled is not None and cancelled():
                    raise TimeoutError("chain read cancelled")
                if deadline is not None and time.monotonic() + 2 >= deadline:
                    raise TimeoutError("chain read deadline exceeded")
                response = self._table.query(**query_kwargs)
                pages_read += 1
                if cancelled is not None and cancelled():
                    raise TimeoutError("chain read cancelled")
                if deadline is not None and time.monotonic() >= deadline:
                    raise TimeoutError("chain read deadline exceeded")
                all_items.extend(item for item in response.get("Items", []) if _row_in_read_scope(item, user_id=user_id, tenant_id=tenant_id))

                if len(all_items) >= depth_cap:
                    all_items = all_items[:depth_cap]
                    depth_capped = True
                    break

                if "LastEvaluatedKey" not in response:
                    break
                if page_cap is not None and pages_read >= page_cap:
                    depth_capped = True
                    break
                query_kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

        except ClientError as exc:
            if preserve_errors:
                raise
            error_code = exc.response.get("Error", {}).get("Code", "")
            # Degrade gracefully on any access/availability error (GSI missing
            # before the migration applies, IAM gap, etc.) — never surface a 500
            # to the chain view; show an empty chain and log for operators.
            if error_code in (
                "ValidationException",
                "ResourceNotFoundException",
                "AccessDeniedException",
            ):
                logger.warning(
                    "DynamoDB query failed (chain) — returning empty",
                    extra={"correlation_id": correlation_id, "error_code": error_code},
                )
                return InvocationChainResponse(
                    correlation_id=correlation_id,
                    items=[],
                    total_count=0,
                    depth_capped=False,
                )
            raise

        # Sort by arrived_at ascending (chain order)
        all_items.sort(key=lambda x: x.get("arrived_at", ""))

        # Determine root_human_id and is_human_rooted from first item with those fields
        root_human_id = None
        is_human_rooted = True
        for item in all_items:
            if item.get("root_human_id"):
                root_human_id = item["root_human_id"]
                is_human_rooted = item.get("is_human_rooted", True)
                break

        # Build tree
        chain_items = _build_chain_tree(all_items)

        return InvocationChainResponse(
            correlation_id=correlation_id,
            root_human_id=root_human_id,
            is_human_rooted=is_human_rooted,
            items=chain_items,
            total_count=len(all_items),
            depth_capped=depth_capped,
        )

    def query_chains_by_user(
        self,
        user_id: str,
        *,
        tenant_id: str | None = None,
        page_size: int = 20,
        last_key: str | None = None,
        status: str | None = None,
        channel: str | None = None,
        persona: str | None = None,
        since: str | None = None,
        until: str | None = None,
        include_non_triggering: bool = False,
    ) -> ChainListResponse:
        """Query chains for a specific user via user-index + root-human-index.

        Issue #1662: Chain-grouped board view.
        Issue #3723: Merged fetch — queries BOTH user-index (direct runs) and
        root-human-index (bot-attributed runs where root_human_id = caller) for
        parity with query_by_user and the stats dashboard. Merges with dedup on
        invocation_id. Falls back to user-index-only if root-human-index is
        missing.

        Steps:
        1. Query user-index + root-human-index, merge with dedup (same pattern
           as query_by_user).
        2. For each root with a correlation_id, fetch chain members via
           correlation-index GSI (exclude non-triggering statuses from
           descendants by default).
        3. Assemble ChainSummary objects (root + descendants).

        Cost enrichment is handled at the route layer (batched Postgres query).
        """
        # Step 1: Get the page of roots via merged fetch (user-index + root-human-index)
        primary = self._execute_query(
            index_name="user-index",
            partition_key_name="user_id",
            partition_key_value=user_id,
            extra_filter_tenant_id=tenant_id,
            page_size=page_size,
            last_key=last_key,
            status=status,
            channel=channel,
            persona=persona,
            since=since,
            until=until,
            include_non_triggering=include_non_triggering,
        )

        # Issue #3723: Secondary query — bot-attributed roots via root-human-index
        secondary = self._execute_query(
            index_name="root-human-index",
            partition_key_name="root_human_id",
            partition_key_value=user_id,
            extra_filter_tenant_id=tenant_id,
            page_size=page_size,
            last_key=None,  # root-human-index has its own key space
            status=status,
            channel=channel,
            persona=persona,
            since=since,
            until=until,
            include_non_triggering=include_non_triggering,
        )

        # Merge with dedup on invocation_id (same pattern as query_by_user)
        if secondary.items:
            seen_ids: set[str] = set()
            merged: list[InvocationItem] = []
            for item in primary.items:
                if item.invocation_id not in seen_ids:
                    seen_ids.add(item.invocation_id)
                    merged.append(item)
            for item in secondary.items:
                if item.invocation_id not in seen_ids:
                    seen_ids.add(item.invocation_id)
                    merged.append(item)
            # Sort merged by invoked_at descending (newest first)
            merged.sort(key=lambda x: x.invoked_at or "", reverse=True)
            # Trim to page_size
            merged = merged[:page_size]
            flat_result = InvocationListResponse(
                items=merged,
                count=len(merged),
                last_key=primary.last_key,
            )
        else:
            flat_result = primary

        # Step 2: For each TRUE root, fetch descendants from correlation-index.
        #
        # Issue #2058: the old code assumed "every user-index hit IS a chain root"
        # (humans always start a new correlation_id). That assumption broke with
        # #2042 — agent-spawned runs are now also attributed to the human's
        # user_id (so they appear in /me), but they are NOT roots: they have a
        # parent_invocation_id and share their correlation_id with the human run.
        # The old loop therefore emitted one top-level chain row PER RUN, so a
        # single chain (one correlation_id) showed up as many duplicate rows, and
        # agent-triggered child runs appeared as top-level "roots". Fix: emit one
        # row per correlation_id, rooted at the actual root run (no parent), with
        # everything else nested as descendants.
        # Issue #3949: TWO-PASS emission. The page is ordered newest-first, so a
        # descendant is frequently visited BEFORE its own root. A single pass
        # would then fire a backfill query for a chain whose root is already on
        # the page, and anchor the row on the backfilled copy instead of the
        # on-page root — and if that backfill query degrades (TTL/IAM error), the
        # chain would be dropped entirely even though its root was right there.
        # Pass 1 emits every true root; pass 2 backfills only chains pass 1 did
        # not cover. This makes the cost bound (≤ page_size extra queries) and
        # the "root + child on one page → zero backfills" guarantee hold
        # independent of page order.
        chains: list[ChainSummary] = []
        _seen_correlations: set[str] = set()
        _pending_backfill: list[str] = []

        # ---- Pass 1: emit true roots (and singletons) in page order ----
        for root_item in flat_result.items:
            correlation_id = root_item.correlation_id

            # A run WITH a parent is not a chain root — defer it to pass 2, which
            # backfills the real root only if no root for this chain is on-page.
            if correlation_id and root_item.triggered_by_invocation_id:
                _pending_backfill.append(correlation_id)
                continue

            if not correlation_id:
                # No correlation_id → singleton chain (no descendants possible)
                chains.append(
                    ChainSummary(
                        chain_id=root_item.invocation_id,
                        root=root_item,
                        descendant_count=0,
                        descendants=[],
                    )
                )
                continue

            # One top-level row per chain: if we've already emitted this chain
            # (from its true root), don't add it again.
            if correlation_id in _seen_correlations:
                continue
            _seen_correlations.add(correlation_id)

            # Fetch chain members via correlation-index
            descendants = self._fetch_chain_descendants(
                correlation_id=correlation_id,
                tenant_id=tenant_id,
                user_id=user_id,
                root_invocation_id=root_item.invocation_id,
                include_non_triggering=include_non_triggering,
            )

            chains.append(
                ChainSummary(
                    chain_id=correlation_id,
                    root=root_item,
                    descendant_count=len(descendants),
                    descendants=descendants,
                )
            )

        # ---- Pass 2: backfill roots for chains with no root on this page ----
        # Cost bound: at most one correlation-index root fetch per DISTINCT
        # un-emitted correlation_id, so ≤ page_size extra queries per page, and
        # zero in the common case where every chain's root is on-page.
        for correlation_id in _pending_backfill:
            if correlation_id in _seen_correlations:
                continue
            _seen_correlations.add(correlation_id)

            backfilled_root = self._backfill_chain_root(correlation_id, tenant_id=tenant_id, user_id=user_id)
            if backfilled_root is None:
                # Root fetch degraded (query error, or the whole chain expired) —
                # skip rather than emitting a rootless chain row.
                continue

            descendants = self._fetch_chain_descendants(
                correlation_id=correlation_id,
                tenant_id=tenant_id,
                user_id=user_id,
                root_invocation_id=backfilled_root.invocation_id,
                include_non_triggering=include_non_triggering,
            )
            chains.append(
                ChainSummary(
                    chain_id=correlation_id,
                    root=backfilled_root,
                    descendant_count=len(descendants),
                    descendants=descendants,
                )
            )

        return ChainListResponse(
            chains=chains,
            count=len(chains),
            last_key=flat_result.last_key,
        )

    def _fetch_chain_descendants(
        self,
        correlation_id: str,
        root_invocation_id: str,
        *,
        tenant_id: str | None = None,
        user_id: str | None = None,
        include_non_triggering: bool = False,
        depth_cap: int = _CHAIN_DEPTH_CAP,
    ) -> list[InvocationChainItem]:
        """Fetch chain descendants (non-root members) for a correlation_id.

        Issue #1662: Uses correlation-index GSI. Excludes the root itself
        (already shown as the chain row). Filters out no_op/webhook_received
        descendants by default (consistent with #1658 behavior).

        Issue #3723: Filter non-triggering statuses INSIDE the accumulation loop
        so that depth_cap counts only REAL descendants. Previously, depth_cap was
        applied to raw items before filtering, so a noisy chain (many no_op
        echoes) would fill the cap with noise and silently truncate real
        descendants beyond item 50. The max-page cap (20) remains as a runaway-
        protection backstop against unbounded DDB reads.
        """
        # Non-triggering statuses to exclude from descendants
        _non_triggering_statuses = set(NON_TRIGGERING_STATUSES)

        # Issue #3723: Accumulate filtered descendants directly, applying
        # depth_cap to the POST-FILTER count so noise doesn't consume budget.
        descendants: list[InvocationChainItem] = []
        max_pages = 20  # backstop: max raw DDB pages to read (runaway protection)
        pages = 0
        try:
            query_kwargs: dict = {
                "IndexName": "correlation-index",
                "KeyConditionExpression": Key("correlation_id").eq(correlation_id),
                "ScanIndexForward": True,  # ascending arrived_at = chain order
                "FilterExpression": invocation_filter(),
            }

            while True:
                pages += 1
                response = self._table.query(**query_kwargs)

                for item in response.get("Items", []):
                    if not _row_in_read_scope(item, user_id=user_id, tenant_id=tenant_id):
                        continue
                    # Issue #1756: fall back to event_id (the real DDB key)
                    inv_id = item.get("invocation_id") or item.get("pk") or item.get("event_id", "")
                    if inv_id == root_invocation_id:
                        continue  # Skip the root itself

                    # Filter non-triggering statuses inside the loop
                    item_status = item.get("status")
                    if not include_non_triggering and item_status in _non_triggering_statuses:
                        continue

                    item_arrived_at = item.get("arrived_at", "")
                    descendants.append(
                        InvocationChainItem(
                            invocation_id=inv_id,
                            invoked_at=item_arrived_at,
                            channel=item.get("channel"),
                            status=item_status,
                            stop_reason=item.get("stop_reason"),
                            model_admission_status=item.get("model_admission_status"),
                            model_admission_updated_at=item.get("model_admission_updated_at"),
                            # Issue #4176: derived liveness verdict. Issue #4235:
                            # dated from the last signal, not the start time.
                            liveness=compute_liveness(
                                item_status,
                                item_arrived_at,
                                datetime.now(UTC),
                                status_updated_at=item.get("status_updated_at"),
                            ),
                            topic=invocation_topic(item),
                            persona=item.get("persona"),
                            parent_invocation_id=item.get("parent_invocation_id"),
                            children=[],
                            transcript_key=item.get("transcript_key"),
                        )
                    )

                    # depth_cap counts REAL descendants only
                    if len(descendants) >= depth_cap:
                        return descendants

                if "LastEvaluatedKey" not in response or pages >= max_pages:
                    break
                query_kwargs["ExclusiveStartKey"] = response["LastEvaluatedKey"]

        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in ("ValidationException", "ResourceNotFoundException", "AccessDeniedException"):
                logger.warning(
                    "DynamoDB query failed (chain descendants) — returning empty",
                    extra={"correlation_id": correlation_id, "error_code": error_code},
                )
                return []
            raise

        return descendants

    def _backfill_chain_root(self, correlation_id: str, *, tenant_id: str | None = None, user_id: str | None = None) -> InvocationItem | None:
        """Fetch the chain root for a correlation_id via correlation-index.

        Issue #3949: When page 1 of query_chains_by_user contains only descendants
        (all have parent_invocation_id), the emission loop has no root to anchor
        the chain. This helper fetches the earliest item in the correlation (the
        root, which has no parent_invocation_id) and returns it as an InvocationItem.

        Unproven/other-owner historical rows are omitted. If the true root is TTL-expired or missing (all items have
        parent_invocation_id), falls back to the earliest member as the chain
        representative — a chain row anchored on a surviving descendant beats an
        empty view.

        Returns None if:
        - correlation-index query fails (graceful degradation)
        - no items found at all (chain fully expired)

        Follow empty filtered pages, bounded to 20 reads, so internal records
        cannot hide an otherwise visible root on the next page.
        """
        try:
            query_kwargs = {
                "IndexName": "correlation-index",
                "KeyConditionExpression": Key("correlation_id").eq(correlation_id),
                "ScanIndexForward": True,  # ascending arrived_at → root is first
                "FilterExpression": invocation_filter(),
            }
            for _ in range(20):
                response = self._table.query(**query_kwargs)
                items = [item for item in response.get("Items", []) if _row_in_read_scope(item, user_id=user_id, tenant_id=tenant_id)]
                # Find the true root (no parent_invocation_id)
                for item in items:
                    if not item.get("parent_invocation_id"):
                        return self._map_item(item)
                # TTL-expired root: fall back to the earliest visible member.
                if items:
                    return self._map_item(items[0])
                lek = response.get("LastEvaluatedKey")
                if not lek:
                    break
                query_kwargs["ExclusiveStartKey"] = lek
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in ("ValidationException", "ResourceNotFoundException", "AccessDeniedException"):
                logger.warning(
                    "DynamoDB query failed (backfill chain root) — skipping",
                    extra={"correlation_id": correlation_id, "error_code": error_code},
                )
                return None
            raise

        return None

    def get_chain_member(self, invocation_id: str, *, tenant_id: str, correlation_id: str) -> InvocationChainItem | None:
        """Read one server-bound continuation without expanding its correlation."""
        if not tenant_id or not invocation_id or not correlation_id:
            return None
        response = self._table.query(
            KeyConditionExpression=Key("event_id").eq(invocation_id),
            ScanIndexForward=False,
            Limit=1,
            ConsistentRead=True,
        )
        rows = response.get("Items", [])
        if not rows:
            return None
        row = rows[0]
        if not invocation_record(row) or row.get("tenant_id") != tenant_id or row.get("correlation_id") != correlation_id:
            return None
        members = _build_chain_tree([row])
        return members[0] if len(members) == 1 and members[0].invocation_id == invocation_id else None

    def get_invocation(
        self,
        invocation_id: str,
        *,
        user_id: str | None = None,
        tenant_id: str | None = None,
        activity_only: bool = False,
    ) -> InvocationItem | None:
        """Fetch a single invocation by event_id, with authorize-after-fetch.

        Issue #3949: Uses a base-table Query on event_id (the DDB hash key) for
        an O(1) lookup — strictly cheaper than the previous GSI-based approach
        and eliminates false-404s for items beyond a pagination cap.

        Authorization (post-fetch):
        - user_id provided: allow if item.user_id == caller OR
          item.root_human_id == caller. This covers both direct runs and
          chain-attributed runs (bot user_id, human root_human_id).
        - tenant_id provided: additionally require item.tenant_id == caller_tenant.
        - Neither provided: return None (safety).

        Returns None if not found or not authorized (existence-hiding 404).
        Product list projections opt into activity_only; direct identity and
        detail readers retain genuine Dev Box runs while ledger rows never map.
        """
        if not user_id and not tenant_id:
            return None

        try:
            response = self._table.query(
                KeyConditionExpression=Key("event_id").eq(invocation_id),
                ScanIndexForward=False,
            )
        except ClientError as exc:
            error_code = exc.response.get("Error", {}).get("Code", "")
            if error_code in ("ValidationException", "ResourceNotFoundException", "AccessDeniedException"):
                logger.warning(
                    "DynamoDB query failed (get_invocation) — returning None",
                    extra={
                        "invocation_id": invocation_id,
                        "error_code": error_code,
                    },
                )
                return None
            raise

        items = [item for item in response.get("Items", []) if invocation_record(item)]
        if not items:
            return None

        row = items[0]
        if activity_only and not activity_record(row):
            return None

        # Authorize after fetch — existence-hiding 404 preserved
        if user_id:
            if row.get("user_id") != user_id and row.get("root_human_id") != user_id:
                return None
        if tenant_id is not None:
            if row.get("tenant_id") != tenant_id:
                return None

        return self._map_item(row)


def _row_in_read_scope(item: dict, *, user_id: str | None, tenant_id: str | None) -> bool:
    """Correlation membership is not owner proof, including sparse legacy rows."""
    return (
        activity_record(item)
        and (tenant_id is None or item.get("tenant_id") == tenant_id)
        and (user_id is None or bool(user_id) and (item.get("user_id") == user_id or item.get("root_human_id") == user_id))
    )


def _derive_trigger_kind(item: dict) -> TriggerKind:
    """Derive the trigger kind from DynamoDB item fields.

    Logic:
    - Has parent_invocation_id → "agent" (spawned by another run)
    - No parent + is_human_rooted=False → "bot" (cron/automated)
    - Otherwise → "human" (user-initiated)
    """
    if item.get("parent_invocation_id"):
        return "agent"
    if not item.get("is_human_rooted", True):
        return "bot"
    return "human"


def _build_chain_tree(items: list[dict]) -> list[InvocationChainItem]:
    """Build a tree of InvocationChainItem from flat DynamoDB items.

    Items with parent_invocation_id are nested under their parent.
    Items without a parent (or whose parent isn't in the list) are roots.
    Falls back to flat list if no parent edges exist.
    """
    # Create nodes
    nodes: dict[str, InvocationChainItem] = {}
    now = datetime.now(UTC)
    for item in items:
        if not invocation_record(item):
            continue
        # Issue #1756: fall back to event_id (the real DDB key) — see _map_item.
        inv_id = item.get("invocation_id") or item.get("pk") or item.get("event_id", "")
        arrived_at = item.get("arrived_at", "")
        nodes[inv_id] = InvocationChainItem(
            invocation_id=inv_id,
            invoked_at=arrived_at,
            channel=item.get("channel"),
            status=item.get("status"),
            stop_reason=item.get("stop_reason"),
            model_admission_status=item.get("model_admission_status"),
            model_admission_updated_at=item.get("model_admission_updated_at"),
            # Issue #4176: derived liveness verdict. `now` is hoisted out of the
            # loop so every node in one tree is judged against the same instant —
            # otherwise a run near the cutoff could read `live` while its sibling
            # of identical age read `unverifiable`.
            # Issue #4235: dated from the last signal, not the start time.
            liveness=compute_liveness(
                item.get("status"),
                arrived_at,
                now,
                status_updated_at=item.get("status_updated_at"),
            ),
            topic=invocation_topic(item),
            persona=item.get("persona"),
            parent_invocation_id=item.get("parent_invocation_id"),
            children=[],
            transcript_key=item.get("transcript_key"),
        )

    # Build parent→children relationships
    roots: list[InvocationChainItem] = []
    for node in nodes.values():
        parent_id = node.parent_invocation_id
        if parent_id and parent_id in nodes:
            nodes[parent_id].children.append(node)
        else:
            roots.append(node)

    return roots


def _safe_int(value) -> int | None:
    """Safely convert a value to int, returning None on failure."""
    if value is None:
        return None
    try:
        return int(value)
    except (ValueError, TypeError):
        return None
