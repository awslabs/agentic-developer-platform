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


def answer_fact_assertions(answer: str, items: list, fixture: dict, source: dict,
                           raw: bytes, facts: list) -> dict:
    """Score independently specified fact anchors and their actual source span."""
    checks = evidence_assertions(items, fixture, source, raw)
    expected_asset = fixture["asset"]["id"]
    citations = [item for item in items if item.get("asset", {}).get("id") == expected_asset]
    excerpt = normalized(citations[0].get("excerpt", "")).casefold() if len(citations) == 1 else ""
    valid_answer = isinstance(answer, str) and 0 < len(answer) <= 8192
    sentences = re.split(r"[.!?]+\s*", normalized(answer).casefold()) if valid_answer else []

    def contains(text, aliases):
        return any(isinstance(alias, str) and alias and
                   re.search(r"(?<!\w)" + re.escape(normalized(alias).casefold()) + r"(?!\w)", text)
                   for alias in aliases)

    def negates_fact(sentence, term_groups):
        prefix = (r"\b(?:not(?!\s+only\b)|never|no|cannot|without|\w+n['’]t)\s+"
                  r"(?:(?:\w+ly|be|been|being|to|for|using|with|a|an|the)\s+)*")
        for clause in re.split(r";|\b(?:but|yet|however)\b", sentence):
            if not all(contains(clause, terms) for terms in term_groups):
                continue
            if any(re.search(prefix + re.escape(normalized(alias).casefold()) + r"(?!\w)", clause)
                   for terms in term_groups for alias in terms if isinstance(alias, str) and alias):
                return True
        return False

    checks["fact_oracle_present"] = bool(facts) and all(
        isinstance(fact, dict) and isinstance(fact.get("id"), str) and fact.get("terms")
        and all(isinstance(terms, list) and terms for terms in fact["terms"]) for fact in facts)
    if checks["fact_oracle_present"]:
        checks["fact_oracle_present"] = len({fact["id"] for fact in facts}) == len(facts)
        for fact in facts:
            checks["source_fact:" + fact["id"]] = all(contains(excerpt, terms) for terms in fact["terms"])
            fact_sentences = [sentence for sentence in sentences
                              if all(contains(sentence, terms) for terms in fact["terms"])]
            checks["answer_fact:" + fact["id"]] = bool(fact_sentences) and not any(
                negates_fact(sentence, fact["terms"])
                for sentence in fact_sentences)
    return checks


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
