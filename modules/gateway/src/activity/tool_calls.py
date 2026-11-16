"""Payload-free tool history over the existing Activity table and indexes."""

from datetime import UTC, date, datetime
from decimal import Decimal
from math import isfinite
from typing import Literal
from uuid import uuid4

from boto3.dynamodb.conditions import Attr, Key
from pydantic import BaseModel

from src.activity.schemas import TOOL_ORIGINS, ToolOrigin
from src.activity.service import ActivityService, _decode_cursor, _encode_cursor

ToolOutcome = Literal["authorized", "succeeded", "failed", "unknown", "denied"]

# Never persist exception text: provider errors can contain arguments or tokens.
DENIAL_CODES = {
    "tool_not_entitled": "organization_restricted",
    "tool_not_allowed": "organization_restricted",
    "tool_not_consented": "personal_preference",
    "tool_rate_limit_exceeded": "rate_limit",
    "tool_budget_exceeded": "budget_limit",
    "tool_undeployed": "tool_unavailable",
    "tool_cost_policy_missing": "admin_setup",
    "tool_cost_policy_insufficient": "admin_setup",
    "Jira connection unqualified": "connection_required",
    "Atlassian connection unqualified": "connection_required",
    "GitHub connection unqualified": "connection_required",
    "Slack connection unqualified": "connection_required",
}
SAFE_DENIAL_CODES = set(DENIAL_CODES.values()) | {"access_refused", "service_unavailable"}


class ToolActivityItem(BaseModel):
    id: str
    occurred_at: str
    tool: str
    outcome: ToolOutcome
    origin: ToolOrigin | None = None
    user_id: str
    run_id: str | None = None
    task_id: str | None = None
    receipt_id: str | None = None
    request_id: str | None = None
    execution_id: str | None = None
    denial_code: str | None = None
    estimated_cost_usd: float | None = None
    settled_cost_usd: float | None = None
    accounting_status: str | None = None


class ToolActivityPage(BaseModel):
    tenant_id: str
    scope: Literal["mine", "organization"]
    items: list[ToolActivityItem]
    last_key: str | None = None


def record_tool_denial(table, *, tenant_id, user_id, team_id, run_id, tool, request_id, denial_code, origin: ToolOrigin | None = None):
    if denial_code not in SAFE_DENIAL_CODES:
        denial_code = "access_refused"
    item = {
        "event_id": f"tool-denied#{uuid4()}",
        "arrived_at": datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
        "channel": "tool",
        "status": "tool_denied",
        "tenant_id": tenant_id,
        "user_id": user_id,
        "team_id": team_id,
        "tool_name": tool,
        "denial_code": denial_code,
    }
    if run_id:
        item["run_id"] = run_id
    if origin is not None:
        if origin not in TOOL_ORIGINS:
            raise ValueError("invalid tool origin")
        item["origin"] = origin
    if request_id:
        item["request_id"] = request_id
    table.put_item(Item=item, ConditionExpression="attribute_not_exists(event_id)")


def _outcome(item) -> ToolOutcome:
    if item.get("status") == "tool_denied":
        return "denied"
    if item.get("status") != "tool_authorized":
        return "unknown"
    if item.get("result_status") == "confirmed":
        return "succeeded"
    if item.get("result_status") == "failed":
        return "failed"
    if item.get("result_status") is not None:
        return "unknown"
    return "authorized"


def _money(value):
    if value is None:
        return None
    try:
        amount = Decimal(str(value))
        return float(amount) if amount.is_finite() and amount >= 0 and isfinite(float(amount)) else None
    except (ValueError, ArithmeticError):
        return None


class ToolActivityService(ActivityService):
    def query_tool_calls(self, *, tenant_id, user_id, since: date, until: date, tool=None, run_id=None, outcome=None, page_size=30, last_key=None):
        """Bound reads, keep empty-page cursors, and never turn a store failure into an empty history."""
        if not tenant_id or until < since:
            raise ValueError("Invalid activity scope or date range")
        partition = "user_id" if user_id else "tenant_id"
        owner = user_id or tenant_id
        # Bind cursors to every filter and the authenticated scope. The index key
        # condition remains the authority even if a client edits a cursor.
        scope = [tenant_id, user_id, since.isoformat(), until.isoformat(), tool, run_id, outcome]
        cursor = None
        if last_key:
            decoded = _decode_cursor(last_key)
            cursor = decoded.get("key")
            if decoded.get("scope") != scope or not isinstance(cursor, dict) or cursor.get(partition) != owner:
                raise ValueError("Activity cursor does not match this view")
        condition = Attr("channel").eq("tool")
        if user_id:
            condition &= Attr("tenant_id").eq(tenant_id)
        if tool:
            condition &= Attr("tool_name").is_in([tool, tool.replace(".", "___", 1)])
        if run_id:
            condition &= Attr("run_id").eq(run_id)
        if outcome == "denied":
            condition &= Attr("status").eq("tool_denied")
        elif outcome:
            condition &= ~Attr("status").eq("tool_denied")
            if outcome == "authorized":
                condition &= Attr("status").eq("tool_authorized") & (Attr("result_status").not_exists() | Attr("result_status").eq(None))
            elif outcome in {"succeeded", "failed"}:
                condition &= Attr("status").eq("tool_authorized") & Attr("result_status").eq("confirmed" if outcome == "succeeded" else "failed")
            else:
                condition &= ~Attr("status").eq("tool_authorized") | (
                    Attr("result_status").exists() & ~Attr("result_status").is_in(["confirmed", "failed", None])
                )
        fields = (
            "event_id",
            "arrived_at",
            "tenant_id",
            "user_id",
            "tool_name",
            "status",
            "result_status",
            "origin",
            "run_id",
            "task_id",
            "receipt_id",
            "request_id",
            "execution_id",
            "denial_code",
            "estimated_cost_usd",
            "settled_cost_usd",
            "accounting_status",
        )
        query = {
            "IndexName": "user-index" if user_id else "tenant-index",
            # ISO timestamps are string keys: Z sorts after fractional seconds.
            # Include both millisecond and microsecond writers at day's end.
            "KeyConditionExpression": Key(partition).eq(owner) & Key("arrived_at").between(f"{since}T00:00:00", f"{until}T23:59:59Z"),
            "FilterExpression": condition,
            "ScanIndexForward": False,
            "ProjectionExpression": ", ".join(f"#p{i}" for i in range(len(fields))),
            "ExpressionAttributeNames": {f"#p{i}": name for i, name in enumerate(fields)},
        }
        items = []
        for _ in range(5):
            query["Limit"] = page_size - len(items)
            if cursor:
                query["ExclusiveStartKey"] = cursor
            response = self._table.query(**query)
            for item in response.get("Items", []):
                # Defense in depth before the explicit, payload-free projection.
                if item.get("tenant_id") != tenant_id or user_id and item.get("user_id") != user_id:
                    continue
                code = item.get("denial_code")
                items.append(
                    ToolActivityItem(
                        id=item["event_id"],
                        occurred_at=item["arrived_at"],
                        tool=item.get("tool_name", "unknown").replace("___", ".", 1),
                        outcome=_outcome(item),
                        origin=item.get("origin") if item.get("origin") in TOOL_ORIGINS else None,
                        user_id=item.get("user_id", ""),
                        run_id=item.get("run_id"),
                        task_id=item.get("task_id"),
                        receipt_id=item.get("receipt_id"),
                        request_id=item.get("request_id"),
                        execution_id=item.get("execution_id"),
                        denial_code=code if code in SAFE_DENIAL_CODES else None,
                        estimated_cost_usd=_money(item.get("estimated_cost_usd")),
                        settled_cost_usd=_money(item.get("settled_cost_usd")),
                        accounting_status=item.get("accounting_status"),
                    )
                )
            cursor = response.get("LastEvaluatedKey")
            if not cursor or len(items) >= page_size:
                break
        return ToolActivityPage(
            tenant_id=tenant_id,
            scope="mine" if user_id else "organization",
            items=items,
            last_key=_encode_cursor({"scope": scope, "key": cursor}) if cursor else None,
        )
