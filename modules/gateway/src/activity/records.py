"""Distinguish displayable invocations from the shared table's internal records.

Crew model receipts use a receipt UUID as their sort key; lease/owner markers
use ``crew``. Neither is an agent invocation, even though receipts share the
tenant/user indexes and can have a status such as ``failed``. Dev Box session
lifecycles also belong in the native Dev Box view, not the agent-work feed.
Activity invocations, including titleless EKS Crew sessions and tool calls, use
an ISO invocation time. Accounting reads its original records independently.
"""

import re
from datetime import UTC, datetime

from boto3.dynamodb.conditions import Attr

_CREW_INTERNAL_PREFIXES = ("crew-model#", "crew-lease#", "crew-owner#")
_INVOCATION_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:\d{2})?")


def invocation_record(item: dict) -> bool:
    """Keep legacy sparse invocations without using title/status as row identity."""
    identity = item.get("event_id") or item.get("invocation_id") or item.get("pk")
    timestamp = item.get("arrived_at")
    if not isinstance(identity, str) or not identity or identity.startswith(_CREW_INTERNAL_PREFIXES):
        return False
    if not isinstance(timestamp, str) or not _INVOCATION_TIME.fullmatch(timestamp):
        return False
    try:
        datetime.fromisoformat(timestamp.replace("Z", "+00:00"))
    except ValueError:
        return False
    return True


def activity_record(item: dict) -> bool:
    """Normal Activity omits Dev Box sessions without invalidating their identity."""
    return invocation_record(item) and not (item.get("kind") == "crew" and item.get("target_kind") == "ec2-instance")


def invocation_filter():
    """Exclude ledger namespaces and Dev Box sessions from Activity queries."""
    result = ~Attr("event_id").begins_with(_CREW_INTERNAL_PREFIXES[0])
    for prefix in _CREW_INTERNAL_PREFIXES[1:]:
        result &= ~Attr("event_id").begins_with(prefix)
    result &= ~(Attr("kind").eq("crew") & Attr("target_kind").eq("ec2-instance"))
    return result


def current_activity_time() -> str:
    """Bound unqualified reads to the present, ahead of UUID/marker sort keys.

    Without an upper timestamp bound, UUID receipt keys sort ahead of recent
    runs and can exhaust the finite page budget before any invocation is read.
    Include the current whole second, matching the existing date-bound format.
    """
    return datetime.now(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def invocation_topic(item: dict) -> str | None:
    """Describe known session types without inventing user intent or SDK names."""
    topic = item.get("topic")
    if topic:
        return topic
    if item.get("kind") == "crew":
        return "Dev Box session" if item.get("target_kind") == "ec2-instance" else "Crew session"
    return topic
