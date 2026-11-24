"""Protected on-demand tick for the default-off UTC scheduler."""

import json
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request

from fastapi import APIRouter, Header, HTTPException

from insights.datasets.scheduler import DailyScheduler, NativeJobRejected


class NativeCollectionJobs:
    def __init__(self, authority, token, product_id, project_id, *, opener, source_refresh=False):
        self.authority = authority
        self.token = token
        self.product_id = product_id
        self.project_id = project_id
        self.opener = opener
        self.source_refresh = source_refresh
        self.path = "/v1/products/{}/projects/{}".format(
            quote(product_id, safe=""), quote(project_id, safe=""))

    def prepare(self, *, grant_ids, cutoff, continuation_cursor=None, story_history=False):
        profile = self.authority.get(self.path, self.token)
        revision = profile["revision"]
        if type(revision) is not int or revision < 1:
            raise ValueError("current profile revision unavailable")
        body = {"grant_ids": grant_ids, "cutoff": cutoff.isoformat(),
                "page_size": 100, "page_limit": 5}
        if self.source_refresh:
            body["source_refresh"] = True
        if story_history:
            body["story_history"] = True
        if continuation_cursor is not None:
            body["continuation_cursor"] = continuation_cursor
        return {"profile_revision": revision, "body": body}

    def admit(self, *, native_request, idempotency_key):
        request = Request(self.authority.base_url + self.path + "/collection-jobs", method="POST",
                          data=json.dumps(native_request["body"]).encode(),
                          headers={"Authorization": "Bearer " + self.token,
                                   "Content-Type": "application/json", "Idempotency-Key": idempotency_key,
                                   "If-Profile-Revision": str(native_request["profile_revision"])})
        try:
            with self.opener(request, timeout=30) as response:
                return json.load(response)["job_id"]
        except HTTPError as error:
            if error.code in (403, 404, 409, 422):
                raise NativeJobRejected("revoked" if error.code in (403, 404) else "invalid_grants") from error
            raise

    def state(self, job_id):
        return self.observe(job_id)["state"]

    def observe(self, job_id):
        if not isinstance(job_id, str) or not job_id or "/" in job_id:
            raise ValueError("invalid native job id")
        result = self.authority.get(self.path + "/collection-jobs/" + quote(job_id, safe=""), self.token)
        if not isinstance(result, dict) or result.get("state") not in ("pending", "running", "succeeded", "failed", "cancelled", "expired"):
            raise ValueError("invalid native job readback")
        if result.get("product_id") != self.product_id or result.get("project_id") != self.project_id:
            raise PermissionError("native job scope changed")
        return result


def schedule_router(authority, sink, *, enabled, selection, clock, opener):
    router = APIRouter()

    @router.post("/internal/v2/datasets/slots/tick")
    def tick(authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(403, detail="schedule_disabled")
        try:
            token, actor = authority.authenticate(authorization)
            scope = selection()
            tenant_id = scope["tenant_id"]
            project_id = scope["project_id"]
            product_id = scope["product_id"]
            grants = scope["grant_ids"]
            sources = scope["sources"]
            if (actor["org_id"] != tenant_id or not isinstance(sources, list)
                    or not 1 <= len(sources) <= 20
                    or any(not isinstance(source, str) or not source for source in sources)
                    or len(set(sources)) != len(sources)
                    or not isinstance(grants, list) or len(grants) != len(sources)
                    or any(not isinstance(grant, str) or not grant for grant in grants)
                    or len(set(grants)) != len(grants)):
                raise PermissionError("scheduled scope denied")
            native = NativeCollectionJobs(authority, token, product_id, project_id, opener=opener)

            def authorized():
                return all(authority.grant(token, actor, tenant_id, project_id, product_id, source)
                           for source in sources)

            return DailyScheduler(sink.client, sink.bucket, sink, admit_job=native.admit,
                                  prepare_job=native.prepare,
                                  job_state=native.state, authorized=authorized,
                                  enabled=enabled, clock=clock).tick(
                tenant_id=tenant_id, project_id=project_id, product_id=product_id,
                source_ids=sources, grant_ids=grants, actor_id=actor["user_id"])
        except PermissionError:
            raise HTTPException(403, detail="access_denied") from None
        except (ValueError, KeyError, TypeError, HTTPError, URLError, TimeoutError, NativeJobRejected):
            raise HTTPException(503, detail="schedule_authority_unavailable") from None

    return router
