"""IAM-authenticated native refresh admission for currently selected Product feeds."""

import json
from urllib.error import HTTPError
from urllib.parse import quote, urlencode, urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener

import boto3
from botocore.auth import SigV4Auth
from botocore.awsrequest import AWSRequest

from insights.datasets.scheduler import NativeJobRejected

class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


class ServiceGateway:
    def __init__(self, base_url, region, *, opener=None, credentials=None, export_base_url=None):
        parsed = urlsplit(base_url)
        if parsed.scheme != "https" or not parsed.netloc or parsed.username or parsed.password or parsed.query or parsed.fragment:
            raise ValueError("Gateway service authority requires HTTPS")
        self.base_url = base_url.rstrip("/")
        if export_base_url is not None:
            parsed_export = urlsplit(export_base_url)
            if (parsed_export.scheme != "https" or not parsed_export.netloc or parsed_export.username
                    or parsed_export.password or parsed_export.query or parsed_export.fragment):
                raise ValueError("Gateway export authority requires HTTPS")
        self.export_base_url = export_base_url.rstrip("/") if export_base_url is not None else None
        self.region = region
        self.opener = opener or build_opener(NoRedirect()).open
        self.credentials = credentials

    def call(self, method, path, body=None, headers=None):
        payload = json.dumps(body, separators=(",", ":")).encode() if body is not None else None
        base_url = self.base_url
        if path.startswith("/service/"):
            if self.export_base_url is None:
                raise ValueError("Gateway export authority is not configured")
            base_url = self.export_base_url
        url = base_url + path
        signed = AWSRequest(method=method, url=url, data=payload, headers={"Content-Type": "application/json", **(headers or {})})
        credentials = self.credentials or boto3.Session(region_name=self.region).get_credentials()
        if credentials is None:
            raise PermissionError("workload identity unavailable")
        SigV4Auth(credentials.get_frozen_credentials(), "execute-api", self.region).add_auth(signed)
        request = Request(url, method=method, data=payload, headers=dict(signed.headers.items()))
        with self.opener(request, timeout=30) as response:
            content = response.read(1_048_577)
        if len(content) > 1_048_576:
            raise ValueError("Gateway response exceeds collection bound")
        result = json.loads(content)
        if not isinstance(result, dict):
            raise ValueError("invalid Gateway response")
        return result

    def selections(self, cell_id, cursor=None):
        if not isinstance(cell_id, str) or not cell_id or len(cell_id) > 36:
            raise ValueError("invalid cell")
        params = {"cell_id": cell_id}
        if cursor is not None:
            if not isinstance(cursor, str) or not cursor or len(cursor) > 36:
                raise ValueError("invalid selection cursor")
            params["cursor"] = cursor
        return self.call("GET", "/internal/v1/collection-jobs/insights-selections?" + urlencode(params))

    def renew_source(self, selection):
        return self.call("POST", "/internal/v1/collection-jobs/insights-source-renewal", selection)

    def allowed(self, scope, feed):
        cursor = None
        for _ in range(20):
            try:
                page = self.selections(scope["cell_id"], cursor)
            except HTTPError as error:
                if error.code in (403, 404, 409, 422):
                    return False
                raise
            if not isinstance(page.get("items"), list) or len(page["items"]) > 10:
                raise ValueError("invalid selection page")
            if any(
                item["tenant_id"] == scope["tenant_id"]
                and item["project_id"] == scope["project_id"]
                and item["product_id"] == scope["product_id"]
                and item["generation"] == scope["generation"]
                and feed in item["feeds"]
                for item in page["items"]
            ):
                return True
            next_cursor = page.get("next_cursor")
            if not next_cursor:
                return False
            if not isinstance(next_cursor, str) or next_cursor == cursor:
                raise ValueError("invalid selection cursor")
            cursor = next_cursor
        raise ValueError("selection pagination bound exceeded")

    def allowed_native(self, scope, source, delegation_id):
        cursor = None
        for _ in range(20):
            try:
                page = self.selections(scope["cell_id"], cursor)
            except HTTPError as error:
                if error.code in (403, 404, 409, 422):
                    return False
                raise
            if not isinstance(page.get("items"), list) or len(page["items"]) > 10:
                raise ValueError("invalid selection page")
            if any(item.get("tenant_id") == scope["tenant_id"]
                   and item.get("project_id") == scope["project_id"]
                   and item.get("product_id") == scope["product_id"]
                   and item.get("generation") == scope["generation"]
                   and isinstance(item.get("native_delegations"), dict)
                   and item["native_delegations"].get(source) == delegation_id
                   for item in page["items"]):
                return True
            next_cursor = page.get("next_cursor")
            if not next_cursor:
                return False
            if not isinstance(next_cursor, str) or next_cursor == cursor:
                raise ValueError("invalid selection cursor")
            cursor = next_cursor
        raise ValueError("selection pagination bound exceeded")

    def native(self, scope, feed):
        return PolicyCollectionJobs(self, scope, feed)


def configured_service_gateway(environment):
    """Keep signed internal/export traffic separate from user API authority."""
    if environment.get("INSIGHTS_SOURCE_REFRESH_ENABLED") != "true":
        return None
    service_url = environment.get("INSIGHTS_SERVICE_GATEWAY_URL")
    if not service_url:
        raise ValueError("INSIGHTS_SERVICE_GATEWAY_URL is required for continuous ingestion")
    export_url = environment.get("INSIGHTS_EXPORT_GATEWAY_URL") or None
    if environment.get("INSIGHTS_NATIVE_REFRESH_ENABLED") == "true" and not export_url:
        raise ValueError("INSIGHTS_EXPORT_GATEWAY_URL is required for native ingestion")
    return ServiceGateway(service_url, environment["AWS_REGION"], export_base_url=export_url)


class PolicyCollectionJobs:
    def __init__(self, gateway, scope, feed):
        self.gateway = gateway
        self.scope = scope
        self.feed = feed

    def prepare(self, *, grant_ids, cutoff, continuation_cursor=None, story_history=False):
        if grant_ids != [self.feed["grant_id"]] or story_history != (self.feed["feed"] == "repository.story_history.v1"):
            raise ValueError("feed selection changed")
        body = {"product_id": self.scope["product_id"], "project_id": self.scope["project_id"],
                "cell_id": self.scope["cell_id"], "binding_id": self.feed["source_id"],
                "binding_generation": self.feed["binding_generation"], "mode": self.feed["feed"],
                "cutoff": cutoff.isoformat(), "page_size": 100, "page_limit": 5}
        if continuation_cursor is not None:
            body["continuation_cursor"] = continuation_cursor
        return {"body": body}

    def admit(self, *, native_request, idempotency_key):
        try:
            result = self.gateway.call("POST", "/internal/v1/collection-jobs/insights-admission",
                                       native_request["body"], headers={"Idempotency-Key": idempotency_key})
        except HTTPError as error:
            if error.code == 409:
                try:
                    detail = json.loads(error.read()).get("detail", {})
                except (ValueError, AttributeError):
                    detail = {}
                if isinstance(detail, dict) and detail.get("code") == "collection_already_active":
                    # Another admitted job can finish; preserve this submission
                    # for a bounded retry instead of permanently stopping it.
                    raise HTTPError(error.url, 503, "collection_already_active", error.headers, None) from error
            if error.code in (403, 404, 409, 422):
                raise NativeJobRejected("revoked" if error.code in (403, 404) else "invalid_grants") from error
            raise
        return result["job_id"]

    def state(self, job_id):
        return self.observe(job_id)["state"]

    def observe(self, job_id):
        if not isinstance(job_id, str) or not job_id or "/" in job_id:
            raise ValueError("invalid native job id")
        path = "/internal/v1/collection-jobs/{}/{}/insights-readback".format(
            quote(self.scope["tenant_id"], safe=""), quote(job_id, safe=""))
        result = self.gateway.call("GET", path)
        if result.get("product_id") != self.scope["product_id"] or result.get("project_id") != self.scope["project_id"]:
            raise PermissionError("native job scope changed")
        if result.get("state") not in ("pending", "running", "succeeded", "failed", "cancelled", "expired"):
            raise ValueError("native job state unavailable")
        return result
