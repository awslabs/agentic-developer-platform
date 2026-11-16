"""Read the caller's stored Product operations through an independent session.

This is the local operation ledger, not an observation of external finance or
peer systems. Those systems still require their own evidence.
"""

import re
from urllib.parse import quote

from tests.e2e.product_onboarding.product_v06_live import api_json
from tests.e2e.product_onboarding.product_v07_live import scope_url


def operation_inventory(provider, fixture, record, *, page_size=100):
    if type(page_size) is not int or not 1 <= page_size <= 100:
        raise ValueError("Operation inventory page size must be between 1 and 100")
    cursor, items, seen = None, [], set()
    request = record.request(provider.request)
    fields = {"id", "kind", "state", "attempt_count", "callback_sequence", "has_provider_operation", "receipt_fingerprint"}
    for _ in range(10):
        suffix = "/operations?limit=" + str(page_size) + ("&cursor=" + quote(cursor, safe="") if cursor else "")
        page = api_json(request, fixture["observer"], "get", scope_url(provider.base_url, fixture, suffix))
        if (any(page.get(key) != fixture[key] for key in ("tenant_id", "product_id", "project_id"))
                or page.get("visibility") != "current_actor" or page.get("state_semantics") != "stored"
                or page.get("receipt_fingerprint_algorithm") != "sha256-json-receipt-v1"
                or not isinstance(page.get("items"), list) or len(page["items"]) > page_size
                or "next_cursor" not in page):
            raise AssertionError("Operation observation has incomplete coverage or a different scope")
        for item in page["items"]:
            if (not isinstance(item, dict) or set(item) != fields
                    or not isinstance(item["id"], str)
                    or not re.fullmatch(r"[0-9a-f]{8}-(?:[0-9a-f]{4}-){3}[0-9a-f]{12}", item["id"])
                    or item["id"] in seen or (items and item["id"] <= items[-1]["id"])
                    or not all(isinstance(item[name], str) and item[name] for name in ("kind", "state"))
                    or not all(type(item[name]) is int and item[name] >= 0 for name in ("attempt_count", "callback_sequence"))
                    or type(item["has_provider_operation"]) is not bool
                    or item["receipt_fingerprint"] is not None
                    and (not isinstance(item["receipt_fingerprint"], str)
                         or not re.fullmatch(r"[a-f0-9]{64}", item["receipt_fingerprint"]))):
                raise AssertionError("Operation observation contains invalid or repeated stored metadata")
            items.append(item)
            seen.add(item["id"])
        next_cursor = page["next_cursor"]
        if next_cursor is None:
            return items
        if not page["items"] or next_cursor != items[-1]["id"] or next_cursor == cursor:
            raise AssertionError("Operation observation has an invalid continuation")
        cursor = next_cursor
    raise AssertionError("Operation observation exceeded its complete-inventory bound")
