"""Product event receipts from the existing Insights stores; no source polling."""

import hashlib
import hmac
import io
import json
import os
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from itertools import islice
from threading import Lock

import pyarrow.parquet as parquet
from fastapi import APIRouter, Header, HTTPException, Response
from insights.datasets import catalog
from insights.pipelines.publisher import validate_source_bindings


# Admission state and session metadata are counted separately from payloads.
MAX_OBJECTS = 2000
MAX_METADATA_OBJECTS = 5000
MAX_BYTES = 64 * 1024 * 1024
MAX_ROWS = 10000
IDENTIFIER = re.compile(r"[A-Za-z0-9_.:-]{1,255}\Z")


def instant(value):
    parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    if parsed.tzinfo is None:
        raise ValueError("timestamp must include timezone")
    return parsed.astimezone(UTC)


def encoded(value):
    return json.dumps(value, sort_keys=True, separators=(",", ":")).encode()


def activity_identity(record, row):
    """Group equivalent provider observations, never unrelated runs or retries."""
    scope = row["source_scope"]
    kind, provider = row["event_type"], row["source_system"]
    if not scope:
        return (row["id"],), 0
    identity = None
    preference = 0
    if kind in ("pipeline_run", "cicd_pipelines") and provider in ("gitlab", "github"):
        number = record.get("native_id") or record.get("native_number")
        if isinstance(number, str) and re.fullmatch(r"[1-9][0-9]*", number):
            attempt = ""
            if provider == "github":
                match = re.search(r":" + re.escape(number) + r":([1-9][0-9]*)$", row["record_id"])
                if not match:
                    return (row["id"],), 0
                attempt = match[1]
            revision = row["record_revision"]
            try:
                revision = instant(revision).isoformat()
            except (ValueError, AttributeError):
                pass
            status = (row["status"] or "").lower()
            status = {"succeeded": "success", "passed": "success", "failure": "failed", "canceled": "cancelled"}.get(status, status)
            identity = ("pipeline", provider, number, attempt, revision, status)
            canonical = f"{provider}:{scope}:pipeline:{number}" + (":" + attempt if attempt else "")
            preference = 2 if row["record_id"] == canonical else 1 if kind == "pipeline_run" else 0
    elif kind == "deployment_attempt":
        # Provider status/job IDs identify real observations. The adapter's
        # attempt_id also contains a snapshot hash and changes on recollection.
        native = record.get("native_status_id") or record.get("native_job_id")
        deployment = record.get("deployment_id")
        observed = record.get("observed_at")
        if native and deployment and observed:
            identity = ("deployment", str(deployment),
                        "status" if record.get("native_status_id") else "job", str(native),
                        encoded({key: record.get(key) for key in (
                            "outcome", "observed_at", "original_status", "source_commit", "environment",
                            "actual_revision", "artifact_digest", "predecessor_revision", "gaps")}).decode())
    if identity is None:
        return (row["id"],), 0
    return (row["source_connection_id"], scope, tuple(row["dependencies"]), *identity), preference


def deployment_summaries(rows):
    """One deployment per repository/environment, with bounded evidence history."""
    deployments, result = {}, []
    for row in rows:
        if row["event_type"] != "deployment_attempt" or not row.get("deployment_id") or not row["source_scope"]:
            result.append(row)
            continue
        key = tuple(row.get(field) for field in (
            "tenant_id", "product_id", "project_id", "source_connection_id", "source_scope", "deployment_id", "environment"))
        deployments.setdefault(key, []).append(row)
    for key, observations in deployments.items():
        observations.sort(key=lambda row: (instant(row.get("observed_at") or row["event_time"] or row["received_at"]), row["id"]))
        latest = observations[-1]
        summary = dict(latest)
        summary["id"] = hashlib.sha256(encoded(["deployment-summary", *key])).hexdigest()
        summary["event_time"] = latest.get("observed_at") or latest["event_time"]
        summary["dependencies"] = sorted({source for row in observations for source in row["dependencies"]})
        summary["history_count"] = len(observations)
        summary["history"] = [{field: row[field] for field in (
            "id", "status", "observed_at", "event_time", "received_at", "record_id", "record_revision",
            "receipt_id", "stage", "native_job_id", "native_status_id", "source_commit") if field in row}
            for row in observations[-100:]]
        result.append(summary)
    return result


class EventReader:
    def __init__(self, sink, authorize, secret, *, clock=time.monotonic):
        self.sink, self.authorize, self.secret = sink, authorize, secret
        self.clock, self.deadline = clock, clock() + 25
        self.bytes = 0
        self.objects = 0
        self.metadata_objects = 0
        self.rows = []
        self.received = {}
        self.activity_keys = {}
        self.activities = {}
        self.collapsed = {}
        self.allowed = {}
        self.io_lock = Lock()

    def budget(self):
        if self.clock() >= self.deadline:
            raise HTTPException(503, detail="reader_deadline")
        if (self.bytes > MAX_BYTES or self.objects > MAX_OBJECTS
                or self.metadata_objects > MAX_METADATA_OBJECTS or len(self.rows) > MAX_ROWS):
            raise HTTPException(429, detail="event_scan_limit")

    def read_object(self, key, *, optional=False, maximum=2 * 1024 * 1024, metadata=False):
        with self.io_lock:
            if metadata:
                self.metadata_objects += 1
            else:
                self.objects += 1
            self.budget()
            read_limit = min(maximum, MAX_BYTES - self.bytes)
        try:
            result = self.sink.client.get_object(Bucket=self.sink.bucket, Key=key)
        except Exception as error:
            if optional and getattr(error, "response", {}).get("Error", {}).get("Code") in ("NoSuchKey", "404"):
                return None
            raise
        raw = result["Body"].read(read_limit + 1)
        with self.io_lock:
            self.bytes += len(raw)
            self.budget()
        if len(raw) > maximum:
            raise HTTPException(429, detail="event_scan_limit")
        return raw, result

    def listed(self, prefix):
        count = 0
        for page in self.sink.client.get_paginator("list_objects_v2").paginate(Bucket=self.sink.bucket, Prefix=prefix):
            self.budget()
            for item in page.get("Contents", []):
                count += 1
                if count > 100_000:
                    raise HTTPException(429, detail="event_scan_limit")
                yield item

    def access(self, source, scope=None, *, fresh=False):
        key = (source, scope)
        if fresh or key not in self.allowed:
            self.allowed[key] = self.authorize(source, scope)
        return self.allowed[key]

    def check_access(self, references, *, fresh=False):
        pending = sorted({key for key in references if fresh or key not in self.allowed}, key=repr)
        with ThreadPoolExecutor(max_workers=4) as executor:
            results = list(executor.map(lambda key: self.authorize(*key), pending))
        self.allowed.update(zip(pending, results))
        return all(results)

    def add(self, record, received_at, receipt, stage, sources=()):
        if (record.get("tenant_id"), record.get("project_id")) != (self.tenant, self.project):
            raise ValueError("event outside tenant/project")
        if record.get("product_id", self.product) != self.product:
            return
        source = record["source_connection_id"]
        scope = str(record["source_scope"]) if record.get("source_scope") is not None else None
        dependencies = sorted(set(sources) | {source})
        if not self.access(source, scope) or not all(self.access(other) for other in dependencies if other != source):
            return
        received = received_at.isoformat().replace("+00:00", "Z") if isinstance(received_at, datetime) else received_at
        if not received or not self.start <= instant(received) <= self.end:
            return
        kind = str(record.get("record_type") or record.get("schema_version") or "source_record")
        reference = record.get("subject_ref") or {}
        record_id = str(record.get("record_id") or record.get("source_event_id") or reference.get("record_id") or receipt)
        revision = str(record.get("record_revision") or record.get("normalized_revision") or reference.get("record_revision") or "")
        identifier = hashlib.sha256(encoded([self.tenant, self.project, self.product, source, scope, kind, record_id, revision])).hexdigest()
        if identifier in self.received and received >= self.received[identifier]:
            self.budget()
            return
        event_time = record.get("event_time") or record.get("source_event_time") or record.get("started_at")
        try:
            event_time = instant(event_time).isoformat().replace("+00:00", "Z") if event_time else None
        except (AttributeError, TypeError, ValueError):
            event_time = None
        # Deliberately project display fields, never raw payloads, prompts or logs.
        title = record.get("title") or record.get("name") or (f"{kind.replace('story_', '').replace('_', ' ')} #{record['native_number']}" if record.get("native_number") else record_id)
        status = record.get("outcome") or record.get("status") or record.get("state")
        row = {
            "id": identifier,
            "tenant_id": self.tenant, "product_id": self.product, "project_id": self.project,
            "source_connection_id": source, "source_system": str(record.get("source_system") or source),
            "source_scope": scope, "event_type": kind, "event_time": event_time,
            "received_at": received, "title": str(title)[:500], "status": str(status)[:80] if status is not None else None,
            "record_id": record_id, "record_revision": revision, "receipt_id": receipt,
            "stage": stage, "dependencies": dependencies,
        }
        for field in ("native_id", "native_number", "deployment_id", "source_commit", "environment", "url",
                      "native_job_id", "native_status_id"):
            value = record.get(field)
            if isinstance(value, str) and value:
                row[field] = value[:2048 if field == "url" else 160]
        if kind == "deployment_attempt" and record.get("observed_at"):
            try:
                row["observed_at"] = instant(record["observed_at"]).isoformat().replace("+00:00", "Z")
            except (AttributeError, TypeError, ValueError):
                pass
        if kind == "deployment_attempt" and record.get("observer") in ("github", "gitlab"):
            row["source_system"] = record["observer"]
            repository = record.get("source_repository_url")
            if row["source_system"] == "github" and isinstance(repository, str):
                match = re.fullmatch(r"https://api\.github\.com/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)", repository)
                if match:
                    row["url"] = f"https://github.com/{match[1]}/deployments"
        # Native issue numbers are distinct from global record IDs. Preserve the
        # qualified source identity so the UI can open the existing story reader.
        number = record.get("native_number")
        if (kind == "story_issue" and record.get("source_system") in ("github", "gitlab")
                and isinstance(number, str) and re.fullmatch(r"[1-9][0-9]*", number)
                and scope and re.fullmatch(r"[1-9][0-9]*", scope)):
            row["story_ref"] = {"source_connection_id": source,
                                "source_system": record["source_system"],
                                "source_scope": scope, "native_number": number}
        identity, preference = activity_identity(record, row)
        self.activity_keys[row["id"]] = identity, preference
        # Collapse repeated provider observations before the retained-row budget.
        # Keep types separate so explicit filters retain their existing meaning.
        key = (kind, identity)
        previous = self.activities.get(key)
        seen = row["id"] in self.received
        self.received[row["id"]] = received
        if previous is None:
            self.activities[key] = row
            self.rows.append(row)
        else:
            if not seen:
                facet = (source, kind)
                self.collapsed[facet] = self.collapsed.get(facet, 0) + 1
            previous_preference = self.activity_keys[previous["id"]][1]
            if (preference > previous_preference or (preference == previous_preference
                    and (row["received_at"], row["id"]) < (previous["received_at"], previous["id"]))):
                previous.clear()
                previous.update(row)
        self.budget()

    def admissions(self):
        prefix = self.sink._upload_prefix(self.tenant, self.project)
        def load(item):
            state = json.loads(self.read_object(item["Key"], metadata=True)[0])
            if state.get("state") != "admitted":
                return item, None, None
            admission = state["manifest"]["receipt"]["admission_id"]
            if not re.fullmatch(r"[0-9a-f]{64}", admission):
                raise ValueError("invalid admission id")
            session = json.loads(self.read_object(prefix + f"sessions/{admission}.json", metadata=True)[0])
            return item, state["manifest"], session

        def metadata():
            items = (item for item in self.listed(prefix + "states/")
                     if not item.get("LastModified") or self.start <= item["LastModified"] <= self.end)
            # Bounded I/O overlaps; scope validation and authority checks remain
            # in the reader thread.
            with ThreadPoolExecutor(max_workers=16) as executor:
                while batch := list(islice(items, 16)):
                    yield from executor.map(load, batch)

        admitted = []
        distinct = {}
        for item, manifest, session in metadata():
            if manifest is None:
                continue
            modified = item.get("LastModified")
            admission = manifest["receipt"]["admission_id"]
            if session.get("product_id") != self.product:
                continue
            if any((doc.get("tenant_id"), doc.get("project_id")) != (self.tenant, self.project) for doc in (session, manifest)):
                raise ValueError("invalid admission scope")
            declarations = manifest["objects"]
            if not declarations or len(declarations) > 100 or manifest["receipt"]["state"] != "admitted":
                raise ValueError("invalid admission receipt")
            if [{k: v for k, v in declaration.items() if k != "key"} for declaration in declarations] != session["objects"]:
                raise ValueError("admission declaration mismatch")
            hashes = ([{"sha256": part["sha256"], "report": part.get("report")} for part in declarations]
                      if any("report" in part for part in declarations) else [part["sha256"] for part in declarations])
            if hashlib.sha256(encoded(hashes)).hexdigest() != manifest["receipt"]["digest"]:
                raise ValueError("admission digest mismatch")
            count = 0
            for index, part in enumerate(declarations):
                if part.get("report") is not None:
                    continue
                key = prefix + f"objects/{admission}/{index}"
                if part["key"] != key or part["schema_version"] != "admission-v2":
                    raise ValueError("invalid admitted object")
                identity = (part["sha256"], part["size"], part["record_count"])
                distinct.setdefault(identity, part)
                count += part["record_count"]
            if count != manifest["record_count"]:
                raise ValueError("invalid admission count")
            admitted.append((modified, manifest))

        # Scheduled collections often admit the exact same source bytes. Read
        # each distinct content once, without sharing data/authority across users
        # or requests. Bounded parallel reads avoid a round trip per payload.
        def payload(part):
            return part, self.read_object(part["key"], maximum=part["size"])

        verified = {}
        parts = iter(distinct.values())
        with ThreadPoolExecutor(max_workers=8) as executor:
            while batch := list(islice(parts, 8)):
                for part, (content, metadata) in executor.map(payload, batch):
                    if len(content) != part["size"] or hashlib.sha256(content).hexdigest() != part["sha256"]:
                        raise ValueError("admitted object digest mismatch")
                    lines = content.splitlines()
                    if len(lines) != part["record_count"]:
                        raise ValueError("admitted count mismatch")
                    records = [json.loads(line) for line in lines]
                    if any(not catalog.RECORD_SCHEMA.is_valid(record) for record in records):
                        raise ValueError("invalid admitted record")
                    verified[(part["sha256"], part["size"], part["record_count"])] = (
                        [(record, catalog.record_sources(record, self.tenant, self.project)) for record in records], metadata)

        references = set()
        for records, _ in verified.values():
            for record, sources in records:
                source = record["source_connection_id"]
                scope = str(record["source_scope"]) if record.get("source_scope") is not None else None
                references.add((source, scope))
                references.update((other, None) for other in sources if other != source)
        self.check_access(references)

        payload_sources = {identity: set().union(*(sources for _, sources in records))
                           for identity, (records, _) in verified.items()}
        earliest = {}
        for modified, manifest in admitted:
            for part in manifest["objects"]:
                if part.get("report") is not None:
                    continue
                identity = (part["sha256"], part["size"], part["record_count"])
                _, metadata = verified[identity]
                if not payload_sources[identity] <= set(manifest["sources"]):
                    raise ValueError("invalid admitted sources")
                received = modified or metadata.get("LastModified")
                if received and (identity not in earliest or received < earliest[identity][0]):
                    earliest[identity] = (received, manifest["receipt"]["admission_id"])
        # Every receipt above is validated, but identical payloads need only one
        # projection using their earliest verified receipt in this window.
        for identity, (received, admission) in earliest.items():
            for record, sources in verified[identity][0]:
                self.add(record, received, admission, "admitted", sources)

    def registry(self):
        prefix = self.sink._prefix(self.tenant, self.project)
        committed = set()
        for item in self.listed(prefix + "manifests/"):
            manifest = json.loads(self.read_object(item["Key"], metadata=True)[0])
            committed.update((manifest["source"], revision) for revision in manifest["facts"])
        for item in self.listed(prefix + "facts/"):
            if item.get("LastModified") and not self.start <= item["LastModified"] <= self.end:
                continue
            record = json.loads(self.read_object(item["Key"])[0])
            if (record["source_connection_id"], record["normalized_revision"]) not in committed:
                continue
            snapshot, subject = record.get("source_snapshot", {}), record.get("subject_ref", {})
            product = snapshot.get("product_id") or (subject.get("record_id") if subject.get("record_type") == "product" else None)
            if product != self.product and not (product is None and subject.get("record_type") == "project" and subject.get("record_id") == self.project):
                continue
            sources = {record["source_connection_id"]}
            for reference in [record.get("subject_ref"), record.get("source_ref"), *record.get("source_revisions", [])]:
                if reference and "source_connection_id" in reference:
                    if (reference.get("tenant_id"), reference.get("project_id")) != (self.tenant, self.project):
                        raise ValueError("registry reference outside project")
                    sources.add(reference["source_connection_id"])
            self.add(record, item.get("LastModified") or record.get("ingested_at"), record["normalized_revision"], "admitted", sources)
        usage = prefix + f"usage/project/product={self.sink._part(self.product)}/facts/"
        for item in self.listed(usage):
            stored = json.loads(self.read_object(item["Key"])[0])
            line = stored["line"]
            self.add({**line, "source_connection_id": "adp.usage", "record_type": "usage_line",
                      "record_id": line["line_id"], "record_revision": item["Key"].rsplit("/", 1)[1][:-5]},
                     item.get("LastModified"), line["source_event_id"], "admitted")

    def pipelines(self):
        prefix = f"pipelines/v1/{self.tenant}/{self.project}/datasets/"
        def load(item):
            modified = item.get("LastModified")
            version = item["Key"][len(prefix):].split("/")[0]
            content, metadata = self.read_object(item["Key"], metadata=True)
            manifest = json.loads(content)
            if (not re.fullmatch(r"[0-9a-f]{64}", version) or hashlib.sha256(content).hexdigest() != version
                    or manifest["schema_version"] != "pipeline-history/1.0"
                    or (manifest["tenant_id"], manifest["project_id"]) != (self.tenant, self.project)
                    or len(manifest["objects"]) != 1 or not 1 <= len(manifest["sources"]) <= 20):
                raise ValueError("invalid pipeline manifest")
            selections = [json.loads(source) for source in manifest["sources"]]
            if not all(s["TenantID"] == self.tenant and s["ProjectID"] == self.project for s in selections):
                raise ValueError("pipeline scope mismatch")
            if "source_bindings" in manifest:
                validate_source_bindings(manifest["source_bindings"], manifest["sources"])
            declared = {(s["Tool"], s["ConnectionID"], s["Scope"]) for s in selections}
            part = manifest["objects"][0]
            if part["name"] != "pipelines.parquet" or not 0 < part["size"] <= MAX_BYTES:
                raise ValueError("invalid pipeline object")
            raw, _ = self.read_object(prefix + version + "/pipelines.parquet", maximum=part["size"])
            if len(raw) != part["size"] or hashlib.sha256(raw).hexdigest() != part["sha256"]:
                raise ValueError("pipeline digest mismatch")
            table = parquet.read_table(io.BytesIO(raw), use_threads=False, columns=[
                "tenant_id", "project_id", "provider", "connection_id", "scope",
                "native_id", "source_revision", "normalized_json", "result", "status"])
            if table.num_rows != part["row_count"] or table.num_rows != manifest["row_count"] or table.num_rows > MAX_ROWS:
                raise ValueError("pipeline count mismatch")
            return modified or metadata.get("LastModified"), version, declared, table.to_pylist()

        def batches():
            items = (item for item in self.listed(prefix) if item["Key"].endswith("/manifest.json")
                     and (not item.get("LastModified") or self.start <= item["LastModified"] <= self.end))
            with ThreadPoolExecutor(max_workers=16) as executor:
                while batch := list(islice(items, 16)):
                    yield from executor.map(load, batch)

        observed = {}
        for modified, version, declared, rows in batches():
            for row in rows:
                if ((row["tenant_id"], row["project_id"]) != (self.tenant, self.project)
                        or (row["provider"], row["connection_id"], row["scope"]) not in declared):
                    raise ValueError("pipeline row outside source")
                identity = tuple(row[field] for field in (
                    "provider", "connection_id", "scope", "native_id", "source_revision"))
                if modified is not None and identity in observed and observed[identity] <= modified:
                    continue
                if modified is not None:
                    observed[identity] = modified
                normalized = json.loads(row["normalized_json"])
                native = row["native_id"].split(":")
                number = native[-2] if row["provider"] == "github" else native[-1]
                url = normalized.get("Url")
                if row["provider"] == "github" and isinstance(url, str):
                    match = re.fullmatch(r"https://api\.github\.com/repos/([A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+)/actions/runs/([0-9]+)(?:/attempts/[0-9]+)?", url)
                    url = f"https://github.com/{match[1]}/actions/runs/{match[2]}" if match else None
                self.add({"tenant_id": self.tenant, "project_id": self.project,
                          "native_number": number if number.isdecimal() else None, "url": url,
                          "source_connection_id": row["connection_id"], "source_scope": row["scope"],
                          "source_system": row["provider"], "record_type": "cicd_pipelines",
                          "record_id": row["native_id"], "record_revision": row["source_revision"],
                          "event_time": normalized.get("StartedDate"), "title": normalized.get("Name"),
                          "status": row["result"] or row["status"]},
                         modified, version, "stored")

    def read(self, *, tenant_id, product_id, project_id, viewer_id, start, end, limit=50, cursor=None, source=None, event_type=None):
        if (not self.secret or any(not IDENTIFIER.fullmatch(value) for value in (tenant_id, product_id, project_id, viewer_id))
                or not 1 <= limit <= 100 or any(value is not None and not IDENTIFIER.fullmatch(value) for value in (source, event_type))):
            raise HTTPException(422, detail="invalid_query")
        self.tenant, self.product, self.project, self.viewer = tenant_id, product_id, project_id, viewer_id
        self.start, self.end = instant(start), instant(end)
        if not timedelta(0) < self.end - self.start <= timedelta(days=30):
            raise HTTPException(422, detail="invalid_query")
        self.admissions()
        self.registry()
        # This store contains only cicd_pipelines. Do not scan its cumulative
        # history when a caller explicitly asks for another event type.
        if event_type in (None, "cicd_pipelines"):
            self.pipelines()
        # Coverage receipts describe collection health, not delivery activity.
        # Select the view before facets, grouping and paging so checkpoints do
        # not consume activity pages or inflate their totals. Explicit coverage
        # reads retain the original receipts for collection diagnostics.
        diagnostics = event_type == "delivery_coverage"
        visible = [row for row in self.rows if (row["event_type"] == "delivery_coverage") == diagnostics]
        sources = sorted({row["source_connection_id"] for row in visible})
        kinds = sorted({row["event_type"] for row in visible})
        matching = [row for row in visible if (source is None or row["source_connection_id"] == source)
                    and (event_type is None or row["event_type"] == event_type)]
        # Group before paging, otherwise collector-local IDs and changing raw
        # snapshot hashes can fill a page with copies of one provider activity.
        unique = {}
        for row in sorted(matching, key=lambda row: (row["received_at"], row["id"])):
            identity, preference = self.activity_keys[row["id"]]
            previous = unique.get(identity)
            if previous is None or preference > self.activity_keys[previous["id"]][1]:
                unique[identity] = row
        rows = sorted(deployment_summaries(unique.values()), key=lambda row: (
            instant(row["event_time"] or row["received_at"]), row["received_at"], row["id"]), reverse=True)
        snapshot = hashlib.sha256(encoded(rows)).hexdigest()
        scope = [tenant_id, product_id, project_id, viewer_id, start, end, limit, source, event_type, snapshot]
        position = 0
        if cursor:
            try:
                value, signature = cursor.split(".")
                if not hmac.compare_digest(signature, hmac.new(self.secret.encode(), encoded([scope, value]), hashlib.sha256).hexdigest()):
                    raise ValueError
                position = int(value)
                if position < 0:
                    raise ValueError
            except (ValueError, TypeError):
                raise HTTPException(409, detail="stale_cursor") from None
        selected = rows
        page = selected[position:position + limit]
        # Recheck authority immediately before exposing either rows or facets.
        if not self.check_access([key for key, allowed in self.allowed.items() if allowed], fresh=True):
            raise HTTPException(403, detail="access_denied")
        next_cursor = None
        if position + limit < len(selected):
            value = str(position + limit)
            next_cursor = value + "." + hmac.new(self.secret.encode(), encoded([scope, value]), hashlib.sha256).hexdigest()
        return {"schema_version": "insights-events/1.0", "product_id": product_id, "project_id": project_id,
                "snapshot_id": snapshot, "generated_at": datetime.now(UTC).isoformat(), "window": {"start": start, "end": end},
                "items": page, "sources": sources, "event_types": kinds, "next_cursor": next_cursor,
                "total_items": len(selected), "page_offset": position, "grouped_records": len(matching) - len(selected) + sum(
                    count for (connection, kind), count in self.collapsed.items()
                    if (kind == "delivery_coverage") == diagnostics
                    and (source is None or connection == source) and (event_type is None or kind == event_type))}


def events_router(authority, sink, *, enabled):
    router = APIRouter()

    @router.get("/internal/v2/events")
    def read_events(tenant_id: str, project_id: str, product_id: str, start: str, end: str, response: Response,
                    limit: int = 50, cursor: str | None = None, source: str | None = None, event_type: str | None = None,
                    authorization: str | None = Header(default=None)):
        if not enabled():
            raise HTTPException(503, detail="feature_disabled")
        token, actor = authority.authenticate(authorization)
        if actor["org_id"] != tenant_id or not authority.grant(token, actor, tenant_id, project_id, product_id, "adp.profile"):
            raise HTTPException(403, detail="access_denied")
        def allowed(source_id, scope):
            return authority.grant(token, actor, tenant_id, project_id, product_id, source_id,
                                   {"record_type": "tracker" if re.fullmatch(r"[1-9][0-9]*:[1-9][0-9]*", scope)
                                    else "repository", "record_id": scope} if scope else None)
        try:
            result = EventReader(sink, allowed, os.environ.get("INSIGHTS_PIPELINE_CURSOR_SECRET", "")).read(
                tenant_id=tenant_id, project_id=project_id, product_id=product_id, viewer_id=actor["user_id"],
                start=start, end=end, limit=limit, cursor=cursor, source=source, event_type=event_type)
        except HTTPException:
            raise
        except (ValueError, KeyError, TypeError):
            raise HTTPException(409, detail="event_snapshot_incomplete") from None
        response.headers["Cache-Control"] = "no-store"
        return result

    return router
