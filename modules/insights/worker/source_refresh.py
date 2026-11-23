"""Protected source-slot ticks using the native collection-job authority."""

from datetime import UTC, datetime, timedelta
from email.utils import parsedate_to_datetime
from urllib.error import HTTPError, URLError

from fastapi import APIRouter, Header, HTTPException

from insights.datasets.catalog import digest, encoded
from insights.datasets.publisher import document, put
from insights.datasets.scheduler import DailyScheduler, NativeJobRejected
from schedule_runtime import NativeCollectionJobs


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
    if not transient or attempts >= 6 or due >= deadline:
        result = {"state": "stopped", "reason": reason if not transient else
                  "retry_exhausted" if attempts >= 6 else "deadline", "attempts": attempts}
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


def source_router(authority, sink, *, enabled, interval_seconds, selection, clock, opener):
    router = APIRouter()

    @router.post("/internal/v2/sources/slots/tick")
    def tick(authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(403, detail="source_refresh_disabled")
        try:
            interval = interval_seconds()
            if isinstance(interval, str) and interval.isdecimal():
                interval = int(interval)
            if type(interval) is not int or not 300 <= interval <= 900:
                raise HTTPException(422, detail="invalid_refresh_interval")
            token, actor = authority.authenticate(authorization)
            scope = selection()
            tenant_id, project_id, product_id = (scope[name] for name in
                                                 ("tenant_id", "project_id", "product_id"))
            generation = scope["generation"]
            feeds = scope["feeds"]
            if (actor["org_id"] != tenant_id or
                    any(not isinstance(value, str) or not value for value in
                        (tenant_id, project_id, product_id, generation)) or
                    not isinstance(feeds, list) or not 1 <= len(feeds) <= 20 or
                    any(not isinstance(feed, dict) or
                        any(not isinstance(feed.get(name), str) or not feed[name]
                            for name in ("source_id", "feed", "grant_id")) for feed in feeds) or
                    len({(feed["source_id"], feed["feed"]) for feed in feeds}) != len(feeds)):
                raise PermissionError("source selection denied")
            now = clock()
            if now.tzinfo is None or now.utcoffset().total_seconds() != 0:
                raise ValueError("UTC clock required")
            native = NativeCollectionJobs(authority, token, product_id, project_id,
                                          opener=opener, source_refresh=True)
            results = []
            for feed in feeds:
                source_id = feed["source_id"]
                scope_key = digest(encoded([tenant_id, project_id, product_id, [source_id],
                                            [generation, feed["feed"]]]))
                prefix = "sources/v2/slots/{}/".format(scope_key)
                retry_key, freshness_key = prefix + "retry.json", prefix + "freshness.json"
                if not authority.grant(token, actor, tenant_id, project_id, product_id, source_id):
                    results.append({"source_id": source_id, "feed": feed["feed"], **freshness(
                        sink.client, sink.bucket, freshness_key, now,
                        {"state": "skipped", "reason": "revoked"})})
                    continue

                def resume_job(old, grant_id=feed["grant_id"]):
                    observed = native.observe(old["job_id"])
                    backfill = observed.get("backfill")
                    if not isinstance(backfill, dict) or type(backfill.get("complete")) is not bool:
                        raise ValueError("native completion readback unavailable")
                    if backfill["complete"]:
                        prior = freshness(sink.client, sink.bucket, freshness_key, now,
                                          {"state": "started", "job_id": old["job_id"]}, observed)
                        if prior["handoff"] != "complete":
                            raise PublicationPending(old["job_id"])
                        return None
                    cutoff = old["native_request"]["body"]["cutoff"]
                    cursor = backfill.get("next_cursor")
                    if (not isinstance(backfill.get("cutoff"), str) or
                            datetime.fromisoformat(backfill["cutoff"]) != datetime.fromisoformat(cutoff) or
                            not isinstance(cursor, str)
                            or not cursor or len(cursor) > 512):
                        raise ValueError("native continuation changed")
                    return native.prepare(grant_ids=[grant_id], cutoff=datetime.fromisoformat(cutoff),
                                          continuation_cursor=cursor)

                def prepare_cutoff(instant):
                    prior, _ = document(sink.client, sink.bucket, freshness_key)
                    watermark = datetime.fromisoformat(prior["source_watermark"]) if prior else instant
                    return min(instant, watermark) - timedelta(seconds=2 * interval)

                scheduler = DailyScheduler(sink.client, sink.bucket, sink,
                    prepare_job=native.prepare, admit_job=native.admit, job_state=native.state,
                    authorized=lambda source_id=source_id: authority.grant(
                        token, actor, tenant_id, project_id, product_id, source_id),
                    enabled=enabled, clock=lambda: now, slot_seconds=interval,
                    prepare_cutoff=prepare_cutoff,
                    resume_job=resume_job,
                    namespace="sources/v2/slots", generation=[generation, feed["feed"]])
                retry, retry_etag = document(sink.client, sink.bucket, retry_key)
                if retry and retry["state"] == "deferred" and now >= datetime.fromisoformat(retry["deadline"]):
                    retry = {**retry, "state": "stopped", "reason": "deadline"}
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
                            actor_id=actor["user_id"])
                        observed = native.observe(outcome["job_id"]) if outcome.get("job_id") else None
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
        except (ValueError, KeyError, TypeError, HTTPError, URLError, TimeoutError, NativeJobRejected):
            raise HTTPException(503, detail="source_authority_unavailable") from None

    return router
