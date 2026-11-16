"""Real recorded cost from the gateway's own usage ledger (#9710); never a second, hand-maintained price table.

`GET /me/persona-models/costs` looked like the obvious choice but is scoped to
AI *persona* spend (Agent Factory's developer/reviewer/etc. bindings), not a
principal's own direct model calls -- a live run against integration-test
returned `call_count: 0` for every Smart Endpoint arm, because none of these
calls are attributed to a persona. The real general ledger is
`GET /usage/logs` (modules/gateway/src/usage/routes.py `get_usage_logs`):
raw per-call rows from the same `UsageLog` table, each already carrying its
own computed `cost_usd`, filterable by org, user and an exact time range.
This module only sums that already-priced column; it never recomputes a
price from token counts.

A second live run found the route's `start_date`/`end_date` query parameters
silently ignored on the server (`_build_filter_conditions` in
`modules/gateway/src/usage/service.py` never applied them, unlike every other
method in that file -- filed and fixed separately as #9713): the integration
test principal is shared with other automated validation, and an unfiltered
query returned rows spanning two days. This module does not depend on the
server fix landing: `_items_in_window` re-checks each row's own `timestamp`
against the requested window before summing, so a window-ignoring server
(today's bug, or any future regression in it) can only ever make this module
under-count by hitting the page cap, never silently include rows that
shouldn't count.
"""

from __future__ import annotations

import json
import urllib.parse
import urllib.request
from datetime import UTC, datetime

from harness import ArmCost

LOGS_PAGE_SIZE = 100


def resolve_identity(
    gateway_url: str, token: str, *, timeout: int = 15
) -> tuple[str, str]:
    """(org_id, user_id) for the given token, as the gateway itself resolves it -- never guessed or hardcoded."""
    request = urllib.request.Request(
        gateway_url.rstrip("/") + "/auth/me",
        headers={"Authorization": f"Bearer {token}"},
    )
    with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https gateway URL
        if response.status != 200:
            raise ValueError(
                f"Unexpected HTTP status {response.status} reading /auth/me"
            )
        body = json.loads(response.read())
    org_id, user_id = body.get("org_id"), body.get("user_id")
    if not org_id or not user_id:
        raise ValueError(f"/auth/me did not return an org_id and user_id: {body}")
    return org_id, user_id


def read_usage_cost(
    gateway_url: str,
    admin_token: str,
    *,
    org_id: str,
    user_id: str,
    start: datetime,
    end: datetime,
    timeout: int = 15,
) -> ArmCost:
    """Sum the real `cost_usd` of every usage_logs row for this user in [start, end).

    Requires an admin-scoped token (USAGE_READ/LOGS_READ) -- this is an
    organization-wide route, not a self-service one. Paginates until a page
    returns fewer than LOGS_PAGE_SIZE rows; `UsageLog.cost_usd` is never
    nullable, so there is no "unpriced" case at this layer (unlike the
    persona-costs report) -- `unpriced_call_count` is always 0 here.
    """
    total_usd, call_count, offset = 0.0, 0, 0
    while True:
        params = {
            "org_id": org_id,
            "user_id": user_id,
            "start_date": start.isoformat(),
            "end_date": end.isoformat(),
            "limit": LOGS_PAGE_SIZE,
            "offset": offset,
        }
        request = urllib.request.Request(
            gateway_url.rstrip("/") + "/usage/logs?" + urllib.parse.urlencode(params),
            headers={"Authorization": f"Bearer {admin_token}"},
        )
        with urllib.request.urlopen(request, timeout=timeout) as response:  # noqa: S310 - fixed https gateway URL
            if response.status != 200:
                raise ValueError(
                    f"Unexpected HTTP status {response.status} reading usage logs"
                )
            body = json.loads(response.read())
        page = body.get("items", [])
        items = _items_in_window(page, start, end)
        total_usd += sum(float(item["cost_usd"]) for item in items)
        call_count += len(items)
        if len(page) < LOGS_PAGE_SIZE:
            break
        offset += LOGS_PAGE_SIZE
    return ArmCost(amount_usd=total_usd, call_count=call_count, unpriced_call_count=0)


def _items_in_window(items: list[dict], start: datetime, end: datetime) -> list[dict]:
    """Keep only rows whose own timestamp actually falls in [start, end) -- never trust the server's filter alone."""
    kept = []
    for item in items:
        timestamp = datetime.fromisoformat(item["timestamp"])
        if timestamp.tzinfo is None:
            timestamp = timestamp.replace(tzinfo=UTC)
        if start <= timestamp < end:
            kept.append(item)
    return kept
