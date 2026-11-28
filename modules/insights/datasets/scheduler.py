"""Durable UTC slot selection around the native grant-checked collection job."""

from datetime import UTC, datetime

from .catalog import digest, encoded
from .publisher import document, put


class NativeJobRejected(Exception):
    def __init__(self, reason):
        self.reason = reason


class DailyScheduler:
    def __init__(self, storage, bucket, sink, *, prepare_job, admit_job, job_state, authorized,
                 enabled=lambda: False, clock=lambda: datetime.now(UTC),
                 slot_seconds=None, namespace="datasets/v2/slots", generation=None,
                 prepare_cutoff=None, resume_job=None, continue_pending=False):
        self.storage = storage
        self.bucket = bucket
        self.sink = sink
        self.prepare_job = prepare_job
        self.admit_job = admit_job
        self.job_state = job_state
        self.authorized = authorized
        self.enabled = enabled
        self.clock = clock
        self.slot_seconds = slot_seconds
        self.namespace = namespace
        self.generation = generation
        self.prepare_cutoff = prepare_cutoff or (lambda now: now)
        self.resume_job = resume_job
        self.continue_pending = continue_pending

    def missed(self, key, slot, reason, etag=None):
        result = {"slot": slot, "state": "missed", "reason": reason}
        put(self.storage, self.bucket, key, result, etag)
        return result

    def submit(self, key, scheduled, etag, actor_id):
        if scheduled.get("actor_id") != actor_id:
            raise PermissionError("scheduled admission belongs to another actor")
        if not self.authorized():
            if scheduled["state"] == "claimed":
                return self.missed(key, scheduled["slot"], "revoked", etag)
            raise PermissionError("uncertain admission requires current authority")
        attempt = {**scheduled, "state": "submitting", "attempt": scheduled.get("attempt", 0) + 1}
        put(self.storage, self.bucket, key, attempt, etag)
        try:
            job_id = self.admit_job(native_request=attempt["native_request"],
                                    idempotency_key=attempt["idempotency_key"])
        except NativeJobRejected as error:
            current, etag = document(self.storage, self.bucket, key)
            if attempt["attempt"] == 1 and current == attempt:
                if self.resume_job is not None:
                    stopped = {**attempt, "state": "stopped", "reason": error.reason}
                    put(self.storage, self.bucket, key, stopped, etag)
                    return stopped
                return self.missed(key, attempt["slot"], error.reason, etag)
            raise
        if not isinstance(job_id, str) or not job_id:
            raise ValueError("native job admission did not return a job")
        current, etag = document(self.storage, self.bucket, key)
        if current and current["state"] == "started" and current.get("job_id") == job_id:
            return current
        if (not current or current["state"] != "submitting"
                or any(current.get(field) != attempt[field]
                       for field in ("actor_id", "native_request", "idempotency_key"))):
            raise ValueError("scheduled slot changed")
        started = {**current, "state": "started", "job_id": job_id}
        put(self.storage, self.bucket, key, started, etag)
        return started

    def tick(self, *, tenant_id, project_id, product_id, source_ids, grant_ids, actor_id):
        if not self.enabled():
            return {"state": "disabled"}
        now = self.clock()
        if (now.tzinfo is None or now.utcoffset().total_seconds() != 0
                or not isinstance(actor_id, str) or not actor_id
                or not isinstance(source_ids, (list, tuple)) or not 1 <= len(source_ids) <= 20
                or any(not isinstance(value, str) or not value for value in source_ids)
                or len(set(source_ids)) != len(source_ids)
                or not isinstance(grant_ids, (list, tuple)) or len(grant_ids) != len(source_ids)
                or any(not isinstance(value, str) or not value for value in grant_ids)
                or len(set(grant_ids)) != len(grant_ids)):
            raise ValueError("UTC slot and one to twenty distinct existing grants required")
        slot = (now.date().isoformat() + "T00:00:00Z" if self.slot_seconds is None else
                datetime.fromtimestamp(int(now.timestamp()) // self.slot_seconds * self.slot_seconds,
                                       UTC).isoformat().replace("+00:00", "Z"))
        scope_parts = [tenant_id, project_id, product_id, sorted(source_ids)]
        if self.generation is not None:
            scope_parts.append(self.generation)
        scope = digest(encoded(scope_parts))
        prefix = "{}/{}/".format(self.namespace, scope)
        active_key = prefix + "active.json"
        slot_key = prefix + (slot[:10] if self.slot_seconds is None else slot.replace(":", "-")) + ".json"
        resumed_request = None
        previous_checked = False
        active, active_etag = document(self.storage, self.bucket, active_key)
        if self.continue_pending and self.resume_job is not None and active is not None:
            if self.slot_seconds is None:
                raise ValueError("continuous resumptions require interval slots")
            old_key = prefix + active["slot"].replace(":", "-") + ".json"
            old, old_etag = document(self.storage, self.bucket, old_key)
            if old is None or old["state"] != "missed" and old.get("actor_id") != actor_id:
                raise PermissionError("previous admission identity unavailable")
            if not self.authorized():
                raise PermissionError("continuation requires current authority")
            if old["state"] in ("claimed", "submitting") and active["slot"].split("~", 1)[0] == slot:
                return self.submit(old_key, old, old_etag, actor_id)
            if old["state"] == "started":
                state = self.job_state(old["job_id"])
                if state in ("succeeded", "expired"):
                    resumed_request = self.resume_job(old)
                    if resumed_request is not None:
                        # An unfinished scan is existing work. Give its next
                        # bounded job a durable identity without waiting for a
                        # new polling interval or changing its retained cursor.
                        suffix = digest(encoded([old["job_id"], resumed_request]))
                        slot += "~" + suffix
                        slot_key = prefix + slot.replace(":", "-") + ".json"
                        previous_checked = True
                if resumed_request is None and active["slot"].split("~", 1)[0] == slot:
                    if state not in ("pending", "running", "succeeded", "failed", "cancelled", "expired"):
                        raise ValueError("native job terminal state unavailable")
                    return old
        scheduled, scheduled_etag = document(self.storage, self.bucket, slot_key)
        if scheduled and scheduled["state"] in ("started", "missed", "stopped"):
            return scheduled
        if not self.authorized():
            if scheduled is None:
                return self.missed(slot_key, slot, "revoked")
            if scheduled["state"] == "claimed" and "native_request" in scheduled:
                return self.missed(slot_key, slot, "revoked", scheduled_etag)
            raise PermissionError("uncertain admission requires current authority")
        if active is not None and active["slot"] != slot and not previous_checked:
            old_key = prefix + (active["slot"][:10] if self.slot_seconds is None else
                                active["slot"].replace(":", "-")) + ".json"
            old, old_etag = document(self.storage, self.bucket, old_key)
            if old is None or old["state"] == "claimed" and "native_request" not in old:
                raise ValueError("previous admission identity unavailable")
            if old["state"] == "claimed":
                old = (self.submit(old_key, old, old_etag, actor_id) if self.resume_job is not None
                       else self.missed(old_key, old["slot"], "abandoned", old_etag))
            elif old["state"] == "stopped" and self.resume_job is not None:
                return self.missed(slot_key, slot, old["reason"], scheduled_etag)
            elif old["state"] == "submitting":
                old = self.submit(old_key, old, old_etag, actor_id)
            if old["state"] == "started":
                state = self.job_state(old["job_id"])
                if state in ("pending", "running"):
                    return self.missed(slot_key, slot, "overlap", scheduled_etag)
                if state not in ("succeeded", "failed", "cancelled", "expired"):
                    raise ValueError("native job terminal state unavailable")
                if state in ("succeeded", "expired") and self.resume_job is not None:
                    resumed_request = self.resume_job(old)
            elif old["state"] != "missed":
                raise ValueError("unexpected previous slot state")
        key_parts = [tenant_id, project_id, product_id, sorted(source_ids)]
        if self.generation is not None:
            key_parts.append(self.generation)
        key = digest(encoded([*key_parts, slot]))
        if scheduled is None:
            scheduled = {"slot": slot, "state": "claimed", "idempotency_key": key,
                         "actor_id": actor_id, "native_request": resumed_request or self.prepare_job(
                             grant_ids=sorted(grant_ids), cutoff=self.prepare_cutoff(now))}
            put(self.storage, self.bucket, slot_key, scheduled)
            scheduled, scheduled_etag = document(self.storage, self.bucket, slot_key)
        if (scheduled["state"] not in ("claimed", "submitting")
                or scheduled.get("idempotency_key") != key or "native_request" not in scheduled):
            raise ValueError("conflicting scheduled slot")
        if scheduled.get("actor_id") != actor_id:
            raise PermissionError("scheduled admission belongs to another actor")
        if active != {"slot": slot}:
            put(self.storage, self.bucket, active_key, {"slot": slot}, active_etag)
        return self.submit(slot_key, scheduled, scheduled_etag, actor_id)
