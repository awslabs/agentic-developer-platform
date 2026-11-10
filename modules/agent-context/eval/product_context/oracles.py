"""Independent predicates for Context qualification, not model-output grading."""

from __future__ import annotations

import hashlib
import re
from collections import Counter


def digest(value: bytes) -> str:
    return hashlib.sha256(value).hexdigest()


def normalized(value: str) -> str:
    return re.sub(r"\s+", " ", value).strip()


def evidence_assertions(items: list, fixture: dict, source: dict, raw: bytes) -> dict:
    """Compare actual results to independently pinned bytes and registration IDs.

    Qualifies the currently supported document excerpt contract. Does not claim
    to validate future generated answers, graphs or code understanding.
    """
    expected = fixture["asset"]["id"]
    product = fixture["response"]["product_id"]
    matches = [item for item in items if item.get("asset", {}).get("id") == expected]
    hit = matches[0] if len(matches) == 1 else {}
    asset = hit.get("asset", {})
    # Current URL ingestion wraps raw Markdown in a fenced block.
    excerpt = normalized(hit.get("excerpt", "").strip().removeprefix("```").strip())
    text = normalized(raw.decode("utf-8"))
    return {
        "pinned_bytes": digest(raw) == source["sha256"],
        "expected_asset_once": len(matches) == 1,
        "product_isolation": bool(items) and all(
            item.get("asset", {}).get("product_id") == product
            and item.get("asset", {}).get("id") == expected for item in items
        ),
        "source_revision": asset.get("source_ref") == source["url"],
        "citation_span": len(excerpt) >= 40 and excerpt in text,
        "expected_fact": normalized(source["fact"]) in excerpt,
    }


def result(case_id: str, assertions: dict, *, status: str | None = None, evidence=None):
    passed = bool(assertions) and all(value is True for value in assertions.values())
    return {"case_id": case_id, "attempt": 1,
            "status": status or ("passed" if passed else "failed"),
            "assertions": assertions, "evidence": evidence or {}}


def finalize(required: dict[str, list[str]], results: list, cleanup: dict) -> dict:
    """A missing/duplicated assertion, selector, or failed cleanup cannot pass."""
    by_id = {}
    errors = []
    for row in results:
        key = row.get("case_id")
        if key in by_id or key not in required:
            errors.append("unexpected_or_duplicate_case")
        by_id[key] = row
    statuses = []
    for key, assertion_ids in required.items():
        row = by_id.get(key)
        if row is None:
            statuses.append("not_run")
            continue
        status = row.get("status")
        if status not in {"passed", "failed", "blocked", "skipped", "not_run"}:
            status = "failed"
        assertions = row.get("assertions", {})
        if status == "passed" and (
            not assertion_ids or set(assertions) != set(assertion_ids)
            or not all(v is True for v in assertions.values())
        ):
            status = "failed"
            errors.append("missing_or_failed_assertion:" + key)
        statuses.append(status)
    counts = dict.fromkeys(("passed", "failed", "blocked", "skipped", "not_run"), 0)
    counts.update(Counter(statuses))
    counts["required"] = len(required)
    cleaned = (cleanup.get("status") == "passed" and bool(cleanup.get("assertions"))
               and all(v is True for v in cleanup["assertions"].values()))
    accepted = bool(required) and counts["passed"] == len(required) and cleaned and not errors
    return {"accepted": accepted, "counts": counts, "validation_errors": errors}
