"""Normalize raw CE pages independently of a native answer."""

import json
from hashlib import sha256

from l5_services.finops_reconciliation import _sum, covers_period, decimal_amount


def normalize_pages(query, scope_digest, query_hash, collection_id, pages, observed_at):
    """Only a closed, digest-verified page sequence can claim complete coverage."""
    if not isinstance(pages, list) or not collection_id or not scope_digest or not query_hash:
        raise ValueError("billing collection identity is required")
    series = []
    references = []
    estimated = set()
    seen = set()
    next_token = None
    tokens = set()
    complete = True
    for index, page in enumerate(pages):
        if page.get("request_token") != next_token:
            raise ValueError("billing page cursor differs from previous page")
        response = page["response"]
        reference = page["artifact"]
        if (set(reference) != {"artifact_id", "version", "sha256"}
                or not all(isinstance(value, str) and value for value in reference.values())):
            raise ValueError("billing page lacks a versioned evidence artifact")
        contents = json.dumps(response, sort_keys=True, separators=(",", ":")).encode()
        if sha256(contents).hexdigest() != reference["sha256"]:
            raise ValueError("billing page digest does not match raw response")
        references.append(reference)
        dimensions = response.get("GroupDefinitions", [])
        if dimensions != [{"Type": "DIMENSION", "Key": dimension} for dimension in query["group_by"]]:
            raise ValueError("billing group dimensions differ from pinned query")
        for interval in response.get("ResultsByTime", []):
            period = interval["TimePeriod"]
            if (period["Start"] < query["start"] or period["End"] > query["end"]
                    or period["Start"] >= period["End"]):
                raise ValueError("billing page period differs from pinned query")
            estimated.add(interval.get("Estimated"))
            groups = interval.get("Groups", []) if query["group_by"] else [
                {"Keys": [], "Metrics": interval["Total"]}]
            for group in groups:
                keys = group["Keys"]
                if len(keys) != len(query["group_by"]):
                    raise ValueError("billing page has unexpected group keys")
                identity = (period["Start"], period["End"], tuple(keys))
                if identity in seen:
                    raise ValueError("billing page repeats a cost group")
                seen.add(identity)
                measure = group["Metrics"][query["metric"]]
                if measure["Unit"] != query["currency"]:
                    raise ValueError("billing page currency differs from pinned query")
                amount = measure["Amount"]
                decimal_amount(amount)
                series.append({"period": {"start": period["Start"], "end": period["End"]},
                               "group": keys, "amount": amount, "metric": query["metric"],
                               "currency": measure["Unit"], "granularity": query["granularity"],
                               "group_by": query["group_by"]})
        next_token = response.get("NextPageToken")
        if next_token is not None:
            if not isinstance(next_token, str) or not next_token or next_token in tokens:
                raise ValueError("billing page repeats a cursor")
            tokens.add(next_token)
        elif index != len(pages) - 1:
            raise ValueError("billing pages continued after the final cursor")
    if next_token is not None:
        complete = False
    if not series or not covers_period(query, series):
        complete = False
    return {"collection_id": collection_id, "scope_digest": scope_digest,
            "query_hash": query_hash, "query": query, "pages": references,
            "observed_at": observed_at if pages else None, "series": series,
            "amount": format(_sum([decimal_amount(row["amount"]) for row in series]), "f") if complete else None,
            "coverage": "complete" if complete else "partial" if series else "unavailable",
            "currency": query["currency"],
            "estimated": next(iter(estimated)) if len(estimated) == 1 else None,
            "source_refreshed_at": None, "freshness_reason": "source_refresh_unknown"}
