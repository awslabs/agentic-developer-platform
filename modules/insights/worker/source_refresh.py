"""Protected source-slot ticks using the native collection-job authority."""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.parse import quote
from urllib.error import HTTPError, URLError

from fastapi import APIRouter, Header, HTTPException
from pydantic import BaseModel, Field

from insights.datasets.catalog import digest, encoded
from insights.datasets.publisher import document, put
from insights.datasets.scheduler import DailyScheduler, NativeJobRejected
from schedule_runtime import NativeCollectionJobs
from native_refresh import refresh_scope
from service_admission import ServiceAdmissionClient


class PublicationPending(Exception):
    def __init__(self, job_id):
        self.job_id = job_id


def retry_response(storage, bucket, key, prior, etag, error, now):
    attempts = prior.get("attempts", 0) + 1 if prior and prior.get("state") == "deferred" else 1
    deadline = datetime.fromisoformat(prior["deadline"]) if prior and prior.get("state") == "deferred" else now + timedelta(minutes=30)
    status = error.code if isinstance(error, HTTPError) else None
    reason = (error.reason if isinstance(error, NativeJobRejected) else
              "broker_authentication" if status == 401 else
              "denied" if status in (403, 404, 409, 422) or isinstance(error, PermissionError) else
              "invalid_readback" if isinstance(error, (ValueError, KeyError, TypeError)) else
              "rate_limited" if status == 429 else "unavailable")
    transient = (isinstance(error, (URLError, TimeoutError)) and not isinstance(error, HTTPError)
                 or status == 429 or status is not None and 500 <= status < 600)
    due = now + timedelta(seconds=min(300, 2 ** min(attempts - 1, 8)))
    if status in (429, 503) and error.headers:
        after = error.headers.get("Retry-After")
        if after:
            try:
                delay = int(after)
                due = max(due, now + timedelta(seconds=max(0, delay)))
            except ValueError:
                try:
                    due = max(due, parsedate_to_datetime(after).astimezone(UTC))
                except (ValueError, TypeError, OverflowError):
                    pass
    if not transient:
        result = {"state": "stopped", "reason": reason, "attempts": attempts}
    elif attempts >= 6 or due >= deadline:
        next_due = max(due, now + timedelta(minutes=5))
        result = {"state": "deferred", "reason": "retry_exhausted" if attempts >= 6 else "deadline", "attempts": 0,
                  "next_due": next_due.isoformat(), "deadline": (next_due + timedelta(minutes=30)).isoformat()}
    else:
        result = {"state": "deferred", "reason": reason, "attempts": attempts,
                  "next_due": due.isoformat(), "deadline": deadline.isoformat()}
    put(storage, bucket, key, result, etag)
    return {"state": "deferred" if result["state"] == "deferred" else "skipped",
            "reason": result["reason"], "attempts": attempts,
            **({"next_due": result["next_due"]} if result["state"] == "deferred" else {})}


def freshness(storage, bucket, key, now, outcome, observed=None):
    stored, etag = document(storage, bucket, key)
    complete = False
    handoff = "pending"
    if observed is not None and observed.get("state") == "succeeded":
        backfill = observed.get("backfill")
        if not isinstance(backfill, dict) or type(backfill.get("complete")) is not bool:
            raise ValueError("native backfill readback unavailable")
        complete = backfill["complete"]
        published = observed.get("published_version")
        handoff = "complete" if complete and (observed.get("publication_required") is False or
                         isinstance(published, str) and len(published) == 64 and
                         all(character in "0123456789abcdef" for character in published)) else "pending"
        if handoff == "complete":
            watermark = datetime.fromisoformat(backfill.get("window_end", observed["created_at"]))
            if watermark.tzinfo is None or watermark > now or watermark.utcoffset() != timedelta(0):
                raise ValueError("native window watermark unavailable")
            if stored is None or watermark > datetime.fromisoformat(stored["source_watermark"]):
                stored = {"source_watermark": watermark.isoformat(), "job_id": observed["job_id"],
                          "published_version": observed.get("published_version")}
                put(storage, bucket, key, stored, etag)
    watermark = datetime.fromisoformat(stored["source_watermark"]) if stored else None
    return {**outcome, "source_watermark": stored["source_watermark"] if stored else None,
            "freshness_seconds": int((now - watermark).total_seconds()) if watermark else None,
            "backlog": 0 if handoff == "complete" else 1, "handoff": handoff,
            "backfill_complete": complete}


class CellTick(BaseModel):
    cell_id: str = Field(min_length=1, max_length=36)
    cursor: str | None = Field(default=None, min_length=1, max_length=36)


def source_router(authority, sink, *, enabled, interval_seconds, selection, clock, opener,
                  service_gateway=None, native_admission_url=None, native_consumer=refresh_scope):
    router = APIRouter()

    def run_tick(authorization, scope=None, *, service=False):
        if not enabled():
            raise HTTPException(403, detail="source_refresh_disabled")
        try:
            interval = scope["interval_seconds"] if scope is not None else interval_seconds()
            if isinstance(interval, str) and interval.isdecimal():
                interval = int(interval)
            if type(interval) is not int or not 300 <= interval <= 900:
                raise HTTPException(422, detail="invalid_refresh_interval")
            token, actor = (None, {"org_id": scope["tenant_id"], "user_id": "continuous:" + scope["cell_id"]}) if service else authority.authenticate(authorization)
            scope = scope if scope is not None else selection()
            tenant_id, project_id, product_id = (scope[name] for name in
                                                 ("tenant_id", "project_id", "product_id"))
            generation = scope["generation"]
            feeds = scope["feeds"]
            modes = {"repository.story_history.v1": True, "repository.deployments.v1": False, "pipeline.runs.v1": False,
                     "backlog.issue_snapshot.v1": False}
            if (actor["org_id"] != tenant_id or
                    any(not isinstance(value, str) or not value for value in
                        (tenant_id, project_id, product_id, generation)) or
                    not isinstance(feeds, list) or len(feeds) > 20 or
                    (not feeds and (service_gateway is None or "cell_id" not in scope or
                                    not isinstance(scope.get("native_delegations"), dict) or
                                    not scope["native_delegations"])) or
                    any(not isinstance(feed, dict) or
                        any(not isinstance(feed.get(name), str) or not feed[name]
                            for name in ("source_id", "feed", "grant_id")) or
                        feed["feed"] not in modes or
                        feed["feed"] == "repository.deployments.v1" and (service_gateway is None or "cell_id" not in scope)
                        for feed in feeds) or
                    len({(feed["source_id"], feed["feed"]) for feed in feeds}) != len(feeds)):
                raise PermissionError("source selection denied")
            if service_gateway is not None and "cell_id" in scope and not service:
                path = "/v1/products/{}/projects/{}/insights-policy".format(quote(product_id, safe=""), quote(project_id, safe=""))
                policy = authority.get(path, token)
                if not policy.get("enabled") or str(policy.get("revision")) != generation:
                    raise PermissionError("source policy changed")
            now = clock()
            if now.tzinfo is None or now.utcoffset().total_seconds() != 0:
                raise ValueError("UTC clock required")
            service_scope = service_gateway is not None and "cell_id" in scope
            native = None if service_scope else NativeCollectionJobs(authority, token, product_id, project_id,
                                                                      opener=opener, source_refresh=True)
            results = []
            for feed in feeds:
                source_id = feed["source_id"]
                story_history = modes[feed["feed"]]
                feed_generation = [generation, feed["feed"], feed["binding_generation"]] if service_scope else [generation, feed["feed"]]
                scope_key = digest(encoded([tenant_id, project_id, product_id, [source_id], feed_generation]))
                prefix = "sources/v2/slots/{}/".format(scope_key)
                retry_key, freshness_key = prefix + "retry.json", prefix + "freshness.json"
                authorized = (lambda feed=feed: service_gateway.allowed(scope, feed)) if service_scope else (
                    lambda source_id=source_id: authority.grant(token, actor, tenant_id, project_id, product_id, source_id))
                if not authorized():
                    results.append({"source_id": source_id, "feed": feed["feed"], **freshness(
                        sink.client, sink.bucket, freshness_key, now,
                        {"state": "skipped", "reason": "revoked"})})
                    continue
                selected_native = service_gateway.native(scope, feed) if service_scope else native

                def resume_job(old, grant_id=feed["grant_id"], story_history=story_history):
                    observed = selected_native.observe(old["job_id"])
                    # Service readback separates expired publication authority
                    # from the durable collection state. Only completed work
                    # has a window or continuation to recover here.
                    if observed.get("state") == "expired" and observed.get("collection_state") != "succeeded":
                        return None
                    backfill = observed.get("backfill")
                    if not isinstance(backfill, dict) or type(backfill.get("complete")) is not bool:
                        raise ValueError("native completion readback unavailable")
                    published = observed.get("published_version")
                    batch_pending = observed.get("publication_required") is True and not (
                        isinstance(published, str) and len(published) == 64 and
                        all(character in "0123456789abcdef" for character in published))
                    if backfill["complete"] or batch_pending:
                        prior = freshness(sink.client, sink.bucket, freshness_key, now,
                                          {"state": "started", "job_id": old["job_id"]}, observed)
                        if prior["handoff"] != "complete":
                            recovery = observed.get("publication_recovery")
                            if isinstance(recovery, dict) and recovery.get("expired") is True:
                                deadline = datetime.fromisoformat(recovery["expires_at"])
                                cutoff = datetime.fromisoformat(old["native_request"]["body"]["cutoff"])
                                if (observed.get("publication_required") is not True or
                                        deadline.tzinfo is None or deadline.utcoffset() != timedelta(0) or deadline > now or
                                        cutoff.tzinfo is None or cutoff.utcoffset() != timedelta(0) or cutoff > now or
                                        datetime.fromisoformat(backfill["cutoff"]) != cutoff):
                                    raise ValueError("native publication expiry or cutoff changed")
                                # Use current admission authority and retain the entire
                                # unpublished window. The prior sealed job/slot stays intact.
                                return selected_native.prepare(grant_ids=[grant_id], cutoff=cutoff,
                                                               story_history=story_history)
                            raise PublicationPending(old["job_id"])
                        return None
                    cutoff = old["native_request"]["body"]["cutoff"]
                    cursor = backfill.get("next_cursor")
                    if (not isinstance(backfill.get("cutoff"), str) or
                            datetime.fromisoformat(backfill["cutoff"]) != datetime.fromisoformat(cutoff) or
                            not isinstance(cursor, str)
                            or not cursor or len(cursor) > 512):
                        raise ValueError("native continuation changed")
                    return selected_native.prepare(grant_ids=[grant_id], cutoff=datetime.fromisoformat(cutoff),
                                          continuation_cursor=cursor, story_history=story_history)

                def prepare_job(*, grant_ids, cutoff, story_history=story_history):
                    return selected_native.prepare(grant_ids=grant_ids, cutoff=cutoff, story_history=story_history)

                def prepare_cutoff(instant):
                    prior, _ = document(sink.client, sink.bucket, freshness_key)
                    watermark = datetime.fromisoformat(prior["source_watermark"]) if prior else instant
                    return min(instant, watermark) - timedelta(seconds=2 * interval)

                scheduler = DailyScheduler(sink.client, sink.bucket, sink,
                    prepare_job=prepare_job, admit_job=selected_native.admit, job_state=selected_native.state,
                    authorized=authorized,
                    enabled=enabled, clock=lambda: now, slot_seconds=interval,
                    prepare_cutoff=prepare_cutoff,
                    resume_job=resume_job, continue_pending=service_scope,
                    namespace="sources/v2/slots", generation=feed_generation)
                retry, retry_etag = document(sink.client, sink.bucket, retry_key)
                if retry and retry["state"] == "deferred" and now >= datetime.fromisoformat(retry["deadline"]):
                    next_due = now + timedelta(minutes=5)
                    retry = {**retry, "state": "deferred", "reason": "deadline", "attempts": 0,
                             "next_due": next_due.isoformat(), "deadline": (next_due + timedelta(minutes=30)).isoformat()}
                    put(sink.client, sink.bucket, retry_key, retry, retry_etag)
                if retry and retry["state"] == "stopped":
                    outcome = {"state": "skipped", "reason": retry["reason"]}
                elif retry and retry["state"] == "deferred" and now < datetime.fromisoformat(retry["next_due"]):
                    outcome = {"state": "deferred", "reason": retry["reason"],
                               "attempts": retry["attempts"], "next_due": retry["next_due"]}
                else:
                    try:
                        outcome = scheduler.tick(tenant_id=tenant_id, project_id=project_id,
                            product_id=product_id, source_ids=[source_id], grant_ids=[feed["grant_id"]],
                            actor_id="continuous:" + scope["cell_id"] if service_scope else actor["user_id"])
                        observed = selected_native.observe(outcome["job_id"]) if outcome.get("job_id") else None
                        outcome = freshness(sink.client, sink.bucket, freshness_key, now, outcome, observed)
                    except PublicationPending as pending:
                        outcome = {"state": "deferred", "reason": "publication_pending", "job_id": pending.job_id}
                    except (HTTPError, URLError, TimeoutError, NativeJobRejected, ValueError, KeyError, TypeError, PermissionError) as error:
                        outcome = retry_response(sink.client, sink.bucket, retry_key, retry, retry_etag, error, now)
                    else:
                        if retry and retry["state"] == "deferred":
                            put(sink.client, sink.bucket, retry_key,
                                {"state": "stopped", "reason": outcome["reason"]} if outcome["state"] == "stopped"
                                else {"state": "recovered"}, retry_etag)
                if "freshness_seconds" not in outcome:
                    outcome = freshness(sink.client, sink.bucket, freshness_key, now, outcome)
                results.append({"source_id": source_id, "feed": feed["feed"], **outcome})
            return {"feeds": results}
        except PermissionError:
            raise HTTPException(403, detail="access_denied") from None
        except HTTPException:
            raise
        except HTTPError as error:
            if error.code in (403, 404, 409, 422):
                raise HTTPException(403, detail="access_denied") from None
            raise HTTPException(503, detail="source_authority_unavailable") from None
        except (ValueError, KeyError, TypeError, URLError, TimeoutError, NativeJobRejected):
            raise HTTPException(503, detail="source_authority_unavailable") from None

    @router.post("/internal/v2/sources/slots/tick")
    def tick(authorization: str | None = Header(default=None)):
        return run_tick(authorization)

    if service_gateway is not None:
        def run_cell_tick(body, authorization, *, service=False):
            if not enabled():
                raise HTTPException(403, detail="source_refresh_disabled")
            try:
                token, actor = (None, None) if service else authority.authenticate(authorization)
                page = service_gateway.selections(body.cell_id, body.cursor)
                scopes = page["items"]
                if not isinstance(scopes, list) or len(scopes) > 10:
                    raise ValueError("invalid selection page")
                results = []
                if service:
                    renewals = [entry for scope in scopes for entry in scope.get("renewals", [])]
                    if len(renewals) > 200:
                        raise ValueError("source renewal page exceeds bound")
                    for entry in renewals:
                        if entry.get("cell_id") != body.cell_id:
                            raise PermissionError("source renewal selection denied")
                        try:
                            service_gateway.renew_source(entry)
                        except (ValueError, KeyError, TypeError, HTTPError, URLError, TimeoutError):
                            results.append({"source_id": entry.get("binding_id"), "state": "deferred", "reason": "verification_unavailable"})
                    if renewals:
                        page = service_gateway.selections(body.cell_id, body.cursor)
                        scopes = page["items"]
                        if not isinstance(scopes, list) or len(scopes) > 10:
                            raise ValueError("invalid renewed selection page")
                for scope in scopes:
                    if scope["cell_id"] != body.cell_id or (not service and scope["tenant_id"] != actor["org_id"]):
                        raise PermissionError("source selection denied")
                    if service and scope.get("native_delegations") and native_admission_url is None:
                        raise ValueError("native service publication requires a service admission binding")
                    try:
                        if not service or scope["feeds"]:
                            results.extend(run_tick(authorization, scope, service=service)["feeds"])
                        if native_admission_url is not None:
                            if service:
                                actor = {"org_id": scope["tenant_id"], "user_id": "continuous:" + body.cell_id}
                                client = ServiceAdmissionClient(service_gateway, scope, sink, clock=clock)
                            else:
                                client = None
                            results.extend(native_consumer(service_gateway, sink, authority, token, actor, scope,
                                                           admission_url=native_admission_url, clock=clock,
                                                           **({"admission_client": client} if client is not None else {})))
                    except HTTPException as error:
                        if len(scopes) == 1:
                            raise
                        results.append({"product_id": scope["product_id"], "state": "skipped",
                                        "reason": "scope_denied" if error.status_code == 403 else "scope_unavailable"})
                    except (ValueError, KeyError, TypeError, HTTPError, URLError, TimeoutError):
                        if len(scopes) == 1:
                            raise
                        results.append({"product_id": scope["product_id"], "state": "skipped",
                                        "reason": "scope_unavailable"})
                return {"feeds": results, "next_cursor": page.get("next_cursor")}
            except PermissionError:
                raise HTTPException(403, detail="access_denied") from None
            except HTTPException:
                raise
            except HTTPError as error:
                if error.code in (403, 404, 409, 422):
                    raise HTTPException(403, detail="access_denied") from None
                raise HTTPException(503, detail="source_authority_unavailable") from None
            except (URLError, TimeoutError, ValueError, KeyError, TypeError):
                raise HTTPException(503, detail="source_authority_unavailable") from None

        @router.post("/internal/v2/sources/continuous/tick")
        def continuous_tick(body: CellTick, authorization: str | None = Header(default=None)):
            return run_cell_tick(body, authorization)

        router.run_service_tick = lambda cell_id, cursor=None: run_cell_tick(CellTick(cell_id=cell_id, cursor=cursor), None, service=True)

    return router
