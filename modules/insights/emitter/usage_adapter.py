"""Validate source-owned usage pages before durable evidence evaluation."""

import hashlib
import json
from decimal import Decimal
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from jsonschema import Draft202012Validator


SCHEMA = json.loads((Path(__file__).resolve().parents[1] / "schemas/usage-evidence-v1.json").read_text())
VALIDATOR = Draft202012Validator(SCHEMA)


class UsageAdmissionError(ValueError):
    pass


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class UsageExportAPI:
    def __init__(self, base_url, headers, opener=None):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("source export requires an HTTPS base without credentials or query")
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.opener = opener or build_opener(NoRedirect()).open

    def page(self, product_id, project_id, *, limit, cursor=None, source_stream="project"):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("invalid source page limit")
        params = {"source_stream": source_stream, "limit": limit}
        if source_stream == "project" and product_id and project_id:
            params.update(product_id=product_id, project_id=project_id)
        elif source_stream != "tenant-reconciliation" or product_id is not None or project_id is not None:
            raise ValueError("invalid export scope")
        if cursor is not None:
            params["cursor"] = cursor
        request = Request(self.base_url + "/internal/v1/insights/usage-export?" + urlencode(params), headers=self.headers())
        with self.opener(request, timeout=30) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise UsageAdmissionError("source page exceeds configured bound")
        return json.loads(payload)


def _identity(line):
    return (line["tenant_id"], line["project_id"], line["source_event_id"], line["line_id"])


def basis_totals(lines, *, complete):
    totals = {}
    for line in lines:
        basis = totals.setdefault(line["basis"], {})
        currency = basis.setdefault(line["currency"], {"known_subtotal": Decimal(0), "complete": complete})
        if line["amount_state"] == "unknown":
            currency["complete"] = False
        else:
            currency["known_subtotal"] += Decimal(line["amount"])
    return {basis: {currency: {"known_subtotal": str(value["known_subtotal"]), "complete": value["complete"]}
                    for currency, value in currencies.items()} for basis, currencies in totals.items()}


class UsageAdapter:
    def __init__(self, source, authorize, sink, publish_page=None):
        self.source = source
        self.authorize = authorize
        self.sink = sink
        self.publish_page = publish_page

    def ingest_page(self, *, tenant_id, product_id, project_id, publisher_id, limit=50,
                    cursor=None, source_stream="project"):
        if self.sink is None or not all(callable(getattr(self.sink, method, None)) for method in ("admit", "readback")):
            raise UsageAdmissionError("durable admission unavailable")
        checkpointed = callable(getattr(type(self.sink), "checkpoint", None))
        if checkpointed != callable(getattr(type(self.sink), "advance", None)):
            raise UsageAdmissionError("durable cursor unavailable")
        if not self.authorize(tenant_id, project_id, publisher_id, source_stream):
            raise UsageAdmissionError("source grant unavailable")
        previous = None
        if checkpointed:
            stored_cursor, previous = self.sink.checkpoint()
            if cursor is not None and cursor != stored_cursor:
                raise UsageAdmissionError("source cursor outside committed checkpoint")
            cursor = stored_cursor
        pending = callable(getattr(type(self.sink), "pending_page", None))
        page = self.sink.pending_page(previous) if pending else None
        if page is None:
            try:
                page = self.source.page(product_id, project_id, limit=limit, cursor=cursor, source_stream=source_stream)
            except HTTPError as error:
                if error.code != 409 or cursor is None:
                    raise
                page = self.source.page(product_id, project_id, limit=limit, cursor=None, source_stream=source_stream)
        if not VALIDATOR.is_valid(page) or (page["tenant_id"], page["project_id"], page["source_stream"]) != (
            tenant_id, project_id, source_stream
        ):
            raise UsageAdmissionError("source page outside authorized scope or invalid schema")
        positions = [(line["source_sequence"], line["source_event_id"]) for line in page["items"]]
        if (positions != sorted(positions) or len({tuple(_identity(line)) for line in page["items"]}) != len(positions)
                or any(line["source_sequence"] > page["high_watermark"] or
                       (line["tenant_id"], line["project_id"]) != (tenant_id, project_id) for line in page["items"])):
            raise UsageAdmissionError("source page has inconsistent identity or ordering")
        bases = {line["line_id"]: line["basis"] for line in page["items"]}
        if len(bases) != len(page["items"]) or any(
            line["adjustment_of"] == line["line_id"]
            or (line["adjustment_of"] in bases and bases[line["adjustment_of"]] != line["basis"])
            for line in page["items"]
        ):
            raise UsageAdmissionError("source page has inconsistent adjustment basis")
        if pending:
            previous = self.sink.prepare_page(page, cursor, previous)
        admitted = []
        for line in page["items"]:
            if not self.authorize(tenant_id, project_id, publisher_id, source_stream):
                raise UsageAdmissionError("source grant unavailable")
            identity = _identity(line)
            revision = hashlib.sha256(json.dumps(identity, separators=(",", ":")).encode()).hexdigest()
            record = {"source_revision": page["source_revision"], "policy_revision": page["policy_revision"], "line": line}
            receipt = self.sink.admit(revision, record)
            if receipt is None or self.sink.readback(revision, receipt) != record:
                raise UsageAdmissionError("durable admission unverified")
            admitted.append(line)
        if not self.authorize(tenant_id, project_id, publisher_id, source_stream):
            raise UsageAdmissionError("source grant unavailable")
        page_receipt = None
        if self.publish_page is not None:
            page_receipt = self.publish_page(page)
        if checkpointed and not self.sink.advance(page["next_cursor"], previous):
            if self.sink.checkpoint()[0] != page["next_cursor"]:
                raise UsageAdmissionError("source cursor raced; retry")
        return {
            "items": admitted,
            "basis_totals": basis_totals(admitted, complete=page["complete"]),
            "next_cursor": page["next_cursor"],
            "high_watermark": page["high_watermark"],
            "complete": page["complete"],
            **({"admission_id": page_receipt["admission_id"]} if page_receipt is not None else {}),
        }
