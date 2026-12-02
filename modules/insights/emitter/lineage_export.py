"""Default-off source client and project-scoped lineage emitter."""

import hashlib
import json
from datetime import UTC, datetime
from urllib.error import HTTPError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

from botocore.exceptions import ClientError

from lineage_mappers import map_item
from s3_admission import S3Admission, _raced


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, request, response, code, message, headers, new_url):
        return None


class SourceAPI:
    def __init__(self, base_url, headers, opener=None):
        parsed = urlsplit(base_url)
        if (
            parsed.scheme != "https"
            or not parsed.netloc
            or parsed.username
            or parsed.password
            or parsed.query
            or parsed.fragment
        ):
            raise ValueError("lineage source requires an HTTPS origin")
        self.base_url = base_url.rstrip("/")
        self.headers = headers
        self.opener = opener or build_opener(NoRedirect()).open

    def page(self, product_id, project_id, *, limit=50, cursor=None):
        if type(limit) is not int or not 1 <= limit <= 500:
            raise ValueError("invalid source page limit")
        if (product_id is None) != (project_id is None):
            raise ValueError("incomplete lineage source scope")
        params = {"limit": limit}
        if project_id is None:
            params["source_stream"] = "tenant-reconciliation"
        else:
            params.update(product_id=product_id, project_id=project_id)
        if cursor is not None:
            params["cursor"] = cursor
        request = Request(
            self.base_url + "/service/v1/insights/export?" + urlencode(params),
            headers=self.headers(),
        )
        with self.opener(request, timeout=30) as response:
            payload = response.read(2_000_001)
        if len(payload) > 2_000_000:
            raise ValueError("source page exceeds bound")
        return json.loads(payload)


class LineageS3(S3Admission):
    """Keep immutable source facts and typed projections in the Evidence Lake."""

    def _lineage_prefix(self, tenant_id, project_id):
        return "lineage/v1/tenant={}/project={}/".format(
            self._part(tenant_id), self._part(project_id)
        )

    @staticmethod
    def _digest(value):
        return hashlib.sha256(
            json.dumps(value, sort_keys=True, separators=(",", ":")).encode()
        ).hexdigest()

    def _admit(self, key, value, *, immutable=None):
        try:
            self._put(key, value, IfNoneMatch="*")
        except ClientError as error:
            if not _raced(error):
                raise
            existing = self._read(key)
            projection = immutable or (lambda record: record)
            if existing is None or projection(existing[0]) != projection(value):
                raise ValueError("conflicting_immutable_revision") from error
            return existing[0]
        return value

    def admit_source(self, item):
        prefix = self._lineage_prefix(item["tenant_id"], item["project_id"])
        key = prefix + "sources/type={}/id={}/revision={}.json".format(
            self._part(item["record_type"]),
            self._part(item["record_id"]),
            self._part(str(item["payload"].get("revision") or self._digest(item))),
        )
        return self._admit(key, item)

    def admit_record(self, record_type, record):
        def stable(value):
            return {key: field for key, field in value.items() if key != "ingested_at"}

        prefix = self._lineage_prefix(record["tenant_id"], record["project_id"])
        key = prefix + "records/type={}/id={}/revision={}.json".format(
            self._part(record_type),
            self._part(record["source_event_id"]),
            self._digest(stable(record)),
        )
        return self._admit(key, record, immutable=stable)

    def quarantine_unbound(self, item):
        reason = {
            "tenant_id": item["tenant_id"],
            "project_id": None,
            "source_event_id": item["record_type"] + ":" + item["record_id"],
            "reason": "unresolved_project_identity",
            "source_item": item,
        }
        prefix = "lineage/v1/tenant={}/quarantine/unbound/".format(
            self._part(item["tenant_id"])
        )
        key = prefix + self._digest(reason) + ".json"
        self._admit(key, reason)
        return reason

    def unbound_count(self, tenant_id):
        prefix = "lineage/v1/tenant={}/quarantine/unbound/".format(
            self._part(tenant_id)
        )
        return sum(
            len(page.get("Contents", []))
            for page in self.client.get_paginator("list_objects_v2").paginate(
                Bucket=self.bucket, Prefix=prefix
            )
        )

    def _stream_prefix(self, tenant_id, project_id):
        if project_id is None:
            return "lineage/v1/tenant={}/reconciliation/".format(self._part(tenant_id))
        return self._lineage_prefix(tenant_id, project_id)

    def _cursor_key(self, tenant_id, project_id):
        key = self._stream_prefix(tenant_id, project_id) + "cursors/source=adp.delivery"
        scope = getattr(self, "cursor_scope", None)
        return key + ("/scope=" + self._part(scope) if scope else "") + ".json"

    def checkpoint(self, tenant_id, project_id):
        key = self._cursor_key(tenant_id, project_id)
        saved = self._read(key)
        return (saved[0]["cursor"], saved[1]) if saved else (None, None)

    def commit_page(self, tenant_id, project_id, page, records, previous_cursor):
        prefix = self._stream_prefix(tenant_id, project_id)
        batch = {
            "tenant_id": tenant_id,
            "project_id": project_id,
            "high_watermark": page["high_watermark"],
            "previous_cursor": previous_cursor,
            "next_cursor": page.get("next_cursor"),
            "complete": page["complete"],
            "source_count": len(page["items"]),
            "quarantined_count": sum(
                item.get("project_id") is None for item in page["items"]
            ),
            "record_count": len(records),
            "source_revisions": [self._digest(item) for item in page["items"]],
            "record_revisions": [
                self._digest(
                    {
                        key: value
                        for key, value in record.items()
                        if key != "ingested_at"
                    }
                )
                for _, record in records
            ],
        }
        day = (
            datetime.fromisoformat(page["high_watermark"].replace("Z", "+00:00"))
            .astimezone(UTC)
            .date()
            .isoformat()
        )
        self._admit(
            prefix + "manifests/day={}/{}.json".format(day, self._digest(batch)), batch
        )

    def advance(self, tenant_id, project_id, next_cursor, previous_etag):
        key = self._cursor_key(tenant_id, project_id)
        try:
            self._put(
                key,
                {"cursor": next_cursor},
                **(
                    {"IfMatch": previous_etag}
                    if previous_etag
                    else {"IfNoneMatch": "*"}
                ),
            )
        except ClientError as error:
            if not _raced(error):
                raise
            raise ValueError("source cursor conflict") from error


def emit_page(
    source,
    sink,
    *,
    tenant_id,
    product_id,
    project_id,
    limit=50,
    enabled=False,
    cursor=None,
    publish_trace=None,
):
    """Transform one source page; the durable commit boundary is owned by sink."""
    if not enabled:
        raise PermissionError("lineage export disabled")
    if not tenant_id or (product_id is None) != (project_id is None):
        raise ValueError("unresolved_project_identity")
    saved_cursor, previous_etag = sink.checkpoint(tenant_id, project_id)
    if cursor is not None and cursor != saved_cursor:
        raise ValueError("source cursor outside committed checkpoint")
    try:
        page = source.page(product_id, project_id, limit=limit, cursor=saved_cursor)
    except HTTPError as error:
        if error.code != 409 or saved_cursor is None:
            raise
        page = source.page(product_id, project_id, limit=limit, cursor=None)
    if (
        page.get("schema_version") != "lineage-source-v1"
        or page.get("tenant_id") != tenant_id
        or page.get("project_id") != project_id
        or (project_id is not None and page.get("source_stream") != "project")
        or not isinstance(page.get("items"), list)
        or len(page["items"]) > limit
        or type(page.get("complete")) is not bool
        or not isinstance(page.get("high_watermark"), str)
        or (page["complete"] and page.get("next_cursor") is not None)
        or (not page["complete"] and not page.get("next_cursor"))
    ):
        raise ValueError("source page outside authorized scope")
    records = []
    unbound = []
    for item in page["items"]:
        if (item.get("tenant_id") != tenant_id or project_id is not None and item.get("product_id") != product_id
                or item.get("project_id") not in (
            project_id,
            None,
        )):
            raise ValueError("source item outside authorized scope")
        if item.get("project_id") is None:
            unbound.append(item)
            continue
        mapped = map_item(item)
        if mapped is not None:
            records.append(mapped)
    for item in page["items"]:
        if item.get("project_id") is not None:
            sink.admit_source(item)
    for item in unbound:
        sink.quarantine_unbound(item)
    for record_type, record in records:
        sink.admit_record(record_type, record)
    sink.commit_page(tenant_id, project_id, page, records, saved_cursor)
    trace_receipt = publish_trace(page) if publish_trace is not None and project_id is not None else None
    sink.advance(tenant_id, project_id, page.get("next_cursor"), previous_etag)
    result = {
        "records": len(records),
        "quarantined": len(unbound),
        "next_cursor": page.get("next_cursor"),
        "complete": page["complete"],
    }
    if trace_receipt is not None and "admission_id" in trace_receipt:
        result["trace_admission_id"] = trace_receipt["admission_id"]
    return result
