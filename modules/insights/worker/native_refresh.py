"""Consume current delegated Gateway exports through the shared admission seam."""

from urllib.error import HTTPError
from urllib.parse import urlencode

import httpx
from botocore.exceptions import ClientError

from insights.datasets.catalog import digest, encoded
from insights.emitter.usage_adapter import UsageAdapter, UsageAdmissionError
from insights.scripts.publish_ci_evidence import publish_native_page, publish_usage_page
from lineage_export import LineageS3, emit_page
from s3_admission import _raced


class NativeSource:
    def __init__(self, gateway, delegation_id, kind):
        self.gateway = gateway
        self.delegation_id = delegation_id
        self.kind = kind

    def page(self, product_id, project_id, *, limit=50, cursor=None, source_stream="project"):
        if type(limit) is not int or not 1 <= limit <= 500 or source_stream != "project":
            raise ValueError("invalid native source page")
        params = {"product_id": product_id, "project_id": project_id, "limit": limit}
        if cursor is not None:
            params["cursor"] = cursor
        path = ("/service/v1/insights/export" if self.kind == "adp.delivery"
                else "/internal/v1/insights/usage-export")
        header = "X-ADP-Insights-Policy" if self.delegation_id.startswith("insights-policy:") else "X-L5-Delegation-ID"
        return self.gateway.call("GET", path + "?" + urlencode(params), headers={header: self.delegation_id})


class UsageSink:
    def __init__(self, evidence, prefix, clock):
        self.evidence = evidence
        self.prefix = prefix
        self.clock = clock
        self.publication = None

    def checkpoint(self):
        saved = self.evidence._read(self.prefix + "cursor.json")
        return (saved[0]["cursor"], saved[1]) if saved else (None, None)

    def pending_page(self, etag):
        saved = self.evidence._read(self.prefix + "cursor.json")
        if (saved[1] if saved else None) != etag:
            raise UsageAdmissionError("source cursor raced; retry")
        if saved and saved[0].get("pending"):
            pending = self.evidence._read(self.prefix + "publications/" + saved[0]["pending"] + ".json")
            if pending is None:
                raise UsageAdmissionError("pending publication unavailable")
            return pending[0]["page"]
        return None

    def prepare_page(self, page, cursor, etag):
        revision = digest(encoded(page))
        self.publication = self.evidence._admit(
            self.prefix + "publications/" + revision + ".json",
            {"page": page, "observed_at": self.clock().isoformat()},
            immutable=lambda value: value["page"],
        )
        try:
            result = self.evidence._put(
                self.prefix + "cursor.json", {"cursor": cursor, "pending": revision},
                **({"IfMatch": etag} if etag else {"IfNoneMatch": "*"}),
            )
        except ClientError as error:
            if not _raced(error):
                raise
            raise UsageAdmissionError("source cursor raced; retry") from error
        return result["ETag"]

    def advance(self, cursor, etag):
        try:
            self.evidence._put(self.prefix + "cursor.json", {"cursor": cursor},
                               **({"IfMatch": etag} if etag else {"IfNoneMatch": "*"}))
        except ClientError as error:
            if not _raced(error):
                raise
            return False
        return True

    def admit(self, revision, record):
        self.evidence._admit(self.prefix + "lines/" + revision + ".json", record)
        return revision

    def readback(self, revision, receipt):
        saved = self.evidence._read(self.prefix + "lines/" + revision + ".json")
        return saved[0] if saved and receipt == revision else None


def refresh_scope(gateway, evidence, authority, token, actor, scope, *, admission_url, clock,
                  native_publisher=publish_native_page, usage_publisher=publish_usage_page,
                  admission_client=None):
    tenant, product, project = (scope[key] for key in ("tenant_id", "product_id", "project_id"))
    selections = scope.get("native_delegations", {})
    if not isinstance(selections, dict) or any(source not in ("adp.delivery", "adp.usage")
                                               for source in selections):
        raise ValueError("invalid native selection")
    results = []
    for source, publisher in (("adp.delivery", native_publisher), ("adp.usage", usage_publisher)):
        delegation = selections.get(source)
        if delegation is None:
            continue
        if not isinstance(delegation, str) or not delegation:
            raise ValueError("invalid native delegation")
        try:
            if (not gateway.allowed_native(scope, source, delegation)
                    or (admission_client is None and not authority.grant(token, actor, tenant, project, product, source))):
                results.append({"source": source, "state": "skipped", "reason": "revoked"})
                continue
            namespace = digest(encoded([tenant, project, product, scope["generation"], source, delegation]))
            evidence_scope = LineageS3(evidence.client, evidence.bucket, evidence.kms_key_id)
            source_api = NativeSource(gateway, delegation, source)

            def authorized():
                return (gateway.allowed_native(scope, source, delegation)
                        and (admission_client is not None or authority.grant(token, actor, tenant, project, product, source)))

            if source == "adp.delivery":
                evidence_scope.cursor_scope = namespace

                def publish_trace(page):
                    if not authorized():
                        raise PermissionError("native source revoked")
                    options = {"client": admission_client} if admission_client is not None else {}
                    return publisher(page, product_id=product, policy_revision=page["policy_revision"],
                                     base_url=admission_url, token=token, **options)

                # Use the source's supported page bound so a scheduled backfill
                # can finish before its immutable snapshot expires.
                result = emit_page(source_api, evidence_scope, tenant_id=tenant, product_id=product,
                                   project_id=project, limit=500, enabled=True, publish_trace=publish_trace)
            else:
                prefix = (evidence_scope._lineage_prefix(tenant, project)
                          + "usage/source=adp.usage/scope=" + namespace + "/")
                usage_sink = UsageSink(evidence_scope, prefix, clock)

                def publish_page(page):
                    if not authorized():
                        raise UsageAdmissionError("native source revoked")
                    options = {"client": admission_client} if admission_client is not None else {}
                    return publisher(usage_sink.publication["page"], product_id=product,
                                     observed_at=usage_sink.publication["observed_at"],
                                     base_url=admission_url, token=token, **options)

                consumer = UsageAdapter(source_api, lambda *_: authorized(), usage_sink,
                                        publish_page=publish_page)
                result = consumer.ingest_page(tenant_id=tenant, product_id=product,
                                              project_id=project, publisher_id=actor["user_id"])
            results.append({"source": source, "state": "admitted", "next_cursor": result["next_cursor"],
                            "admission_id": result.get("trace_admission_id", result.get("admission_id"))})
        except httpx.HTTPStatusError as error:
            denied = error.response.status_code in (401, 403, 404, 422)
            results.append({"source": source, "state": "skipped" if denied else "deferred",
                            "reason": "denied" if denied else "admission_unavailable"})
        except httpx.RequestError:
            results.append({"source": source, "state": "deferred", "reason": "admission_unavailable"})
        except HTTPError as error:
            if error.code in (403, 404, 422):
                results.append({"source": source, "state": "skipped", "reason": "denied"})
                continue
            if error.code != 409:
                results.append({"source": source, "state": "deferred", "reason": "source_unavailable"})
                continue
            results.append({"source": source, "state": "deferred", "reason": "stale_source_snapshot"})
        except (PermissionError, UsageAdmissionError):
            results.append({"source": source, "state": "skipped", "reason": "revoked"})
        except (ValueError, KeyError, TypeError):
            results.append({"source": source, "state": "deferred", "reason": "invalid_source_page"})
    return results
