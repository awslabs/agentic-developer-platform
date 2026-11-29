"""Received-event reads use real admission receipts, not live provider responses."""

import hashlib
import io
import json
import os
import pathlib
import sys
import unittest
from datetime import UTC, datetime
from unittest.mock import patch

from botocore.exceptions import ClientError
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient

ROOT = pathlib.Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT / "emitter"))
from insights.worker.events import EventReader, deployment_summaries, events_router
from s3_admission import S3Admission, S3UsageSink
from upload_sessions import SessionDeclaration, UploadSessions

NOW = datetime(2026, 11, 23, 12, tzinfo=UTC)


class Storage:
    def __init__(self):
        self.objects = {}

    def put_object(self, *, Key, Body, **kwargs):
        self.objects[Key] = bytes(Body)
        return {"ETag": hashlib.md5(Body).hexdigest()}

    def get_object(self, *, Key, **kwargs):
        if Key not in self.objects:
            raise ClientError({"Error": {"Code": "NoSuchKey"}}, "GetObject")
        raw = self.objects[Key]
        return {"Body": io.BytesIO(raw), "LastModified": NOW, "ETag": hashlib.md5(raw).hexdigest()}

    def delete_object(self, *, Key, **kwargs):
        self.objects.pop(Key, None)

    def get_paginator(self, name):
        assert name == "list_objects_v2"
        return self

    def paginate(self, *, Prefix, **kwargs):
        yield {"Contents": [{"Key": key, "LastModified": NOW} for key in sorted(self.objects) if key.startswith(Prefix)]}


class Authority:
    denied = set()

    def authenticate(self, authorization):
        return "token", {"org_id": "tenant", "user_id": "owner"}

    def grant(self, token, actor, tenant, project, product, source, reference=None):
        return tenant == "tenant" and project == "project" and product == "product" and source not in self.denied


class EventTests(unittest.TestCase):
    def setUp(self):
        self.storage = Storage()
        self.sink = S3Admission(self.storage, "bucket", "kms-key")
        self.authority = Authority()
        self.authority.denied = set()
        self.uploads = UploadSessions(self.authority, self.sink, enabled=lambda: True, clock=lambda: NOW)
        self.actor = {"org_id": "tenant", "user_id": "owner"}
        self.params = dict(tenant_id="tenant", project_id="project", product_id="product", viewer_id="owner",
                           start="2026-11-01T00:00:00Z", end="2026-11-24T00:00:00Z")

    def admit(self, records, key="first", product="product"):
        raw = b"".join(json.dumps(record).encode() + b"\n" for record in records)
        declaration = SessionDeclaration(product_id=product, source_connection_id=records[0]["source_connection_id"],
            source_revision="source-1", policy_revision="policy-1", idempotency_key=key,
            objects=[dict(name="events.jsonl", sha256=hashlib.sha256(raw).hexdigest(), size=len(raw),
                          record_count=len(records), media_type="application/x-ndjson", schema_version="admission-v2")])
        original = self.authority.grant
        self.authority.grant = lambda *args, **kwargs: True
        try:
            session = self.uploads.create("token", self.actor, "project", declaration)
            self.uploads.upload("token", self.actor, "project", session["session_id"], 0, raw)
            receipt, _ = self.uploads.finalize("token", self.actor, "project", session["session_id"])
            return receipt
        finally:
            self.authority.grant = original

    def record(self, source, kind, identifier):
        return dict(tenant_id="tenant", project_id="project", source_connection_id=source,
                    record_type=kind, record_id=identifier, record_revision="revision-1",
                    title=f"Received {kind}", event_time="2026-10-01T10:00:00Z", payload={"prompt": "must not be exposed"})

    def read(self, **kwargs):
        return EventReader(self.sink, lambda source, scope: source not in self.authority.denied, "cursor-secret").read(**(self.params | kwargs))

    def test_checkpoints_are_diagnostics_not_activity_pages_or_counts(self):
        self.admit([self.record("coverage-source", "delivery_coverage", f"coverage-{i}")
                    for i in range(60)], key="coverage")
        self.admit([self.record("github", "pipeline_run", f"pipeline-{i}") for i in range(3)])
        stored = dict(self.storage.objects)
        first = self.read(limit=2)
        self.assertEqual(first["total_items"], 3)
        self.assertEqual(len(first["items"]), 2)
        self.assertEqual(first["sources"], ["github"])
        self.assertEqual(first["event_types"], ["pipeline_run"])
        self.assertEqual(first["grouped_records"], 0)
        second = self.read(limit=2, cursor=first["next_cursor"])
        self.assertEqual(len(second["items"]), 1)
        self.assertIsNone(second["next_cursor"])
        checkpoints = self.read(event_type="delivery_coverage", limit=50)
        self.assertEqual(checkpoints["total_items"], 60)
        self.assertEqual(checkpoints["event_types"], ["delivery_coverage"])
        self.assertEqual(checkpoints["sources"], ["coverage-source"])
        self.assertTrue(all(row["receipt_id"] for row in checkpoints["items"]))
        rest = self.read(event_type="delivery_coverage", limit=50, cursor=checkpoints["next_cursor"])
        self.assertEqual(len(rest["items"]), 10)
        self.assertEqual(self.read(source="github", event_type="delivery_coverage")["total_items"], 0)
        self.authority.denied.add("coverage-source")
        self.assertEqual(self.read(event_type="delivery_coverage")["items"], [])
        self.assertEqual(self.storage.objects, stored)

    def test_backfilled_batch_shows_newest_activity_first_with_time_fallback(self):
        records = [self.record("github", "pipeline_run", "older") | {"event_time": "2026-11-22T10:00:00Z"},
                   self.record("github", "pipeline_run", "newer") | {"event_time": "2026-11-23T11:00:00Z"},
                   self.record("github", "pipeline_run", "unknown") | {"event_time": None}]
        self.admit(records)
        first = self.read(limit=2)
        self.assertEqual([row["record_id"] for row in first["items"]], ["unknown", "newer"])
        second = self.read(limit=2, cursor=first["next_cursor"])
        self.assertEqual([row["record_id"] for row in second["items"]], ["older"])

    def test_pipeline_snapshots_collapse_before_pagination_and_keep_retries(self):
        records = []
        for collector in range(60):
            records.append(self.record("connection", "pipeline_run", f"gitlab:8:pipeline:gitlab:GitlabPipeline:{collector}:125") | {
                "source_system": "gitlab", "source_scope": "8", "native_id": "125", "outcome": "success"})
        for number in (124, 123):
            records.append(self.record("connection", "pipeline_run", f"gitlab:8:pipeline:{number}") | {
                "source_system": "gitlab", "source_scope": "8", "native_id": str(number), "outcome": "success"})
        # The same source ID in a different repository is independent.
        records.append(self.record("connection", "pipeline_run", "gitlab:9:pipeline:125") | {
            "source_system": "gitlab", "source_scope": "9", "native_id": "125", "outcome": "success"})
        for attempt in (1, 2):
            records.append(self.record("connection", "pipeline_run", f"github:10:pipeline:125:{attempt}") | {
                "source_system": "github", "source_scope": "10", "native_id": "125", "outcome": "success"})
        self.admit(records)
        with patch("insights.worker.events.MAX_ROWS", 6):
            first = self.read(limit=3)
            second = self.read(limit=3, cursor=first["next_cursor"])
        self.assertEqual(first["total_items"], 6)
        self.assertEqual(first["grouped_records"], 59)
        self.assertEqual(second["page_offset"], 3)
        self.assertEqual(len(first["items"]) + len(second["items"]), 6)
        self.assertFalse({row["id"] for row in first["items"]} & {row["id"] for row in second["items"]})
        self.authority.denied.add("connection")
        self.assertEqual(self.read()["total_items"], 0)

    def test_pipeline_history_and_native_evidence_are_one_activity_with_filter_support(self):
        native = self.record("connection", "pipeline_run", "gitlab:8:pipeline:125") | {
            "source_system": "gitlab", "source_scope": "8", "native_id": "125", "outcome": "success",
            "record_revision": "2026-11-23T10:00:00Z", "source_commit": "a" * 40}
        legacy = self.record("connection", "cicd_pipelines", "gitlab:GitlabPipeline:99:125") | {
            "source_system": "gitlab", "source_scope": "8", "native_number": "125", "status": "SUCCESS",
            "record_revision": "2026-11-23T10:00:00.000Z"}
        self.admit([native, legacy])
        combined = self.read()
        self.assertEqual(combined["total_items"], 1)
        self.assertEqual(combined["items"][0]["source_commit"], "a" * 40)
        self.assertEqual(set(combined["event_types"]), {"pipeline_run", "cicd_pipelines"})
        self.assertEqual(self.read(event_type="cicd_pipelines")["total_items"], 1)

    def test_deployment_snapshots_preserve_different_jobs_and_status_transitions(self):
        from insights.adapters import deployment_evidence, repository_deployments
        deployment = {"id": 24, "environment": {"name": "development"},
                      "created_at": "2026-11-23T09:00:00Z", "sha": "b" * 40}
        records = []
        for job, status, collector_field in [(514, "success", "a"), (514, "success", "b"),
                                              (515, "success", "c"), (514, "failed", "d")]:
            detail = {**deployment, "status": status, "updated_at": "2026-11-23T10:00:00Z",
                      "deployable": {"id": job, "status": status}, "collector_metadata": collector_field}
            document, = repository_deployments.repository_documents(deployment, detail, provider="gitlab",
                source_native_id="8", tenant_id="tenant", project_id="project", product_id="product",
                source_connection_id="connection", policy_revision="policy-1", observed_at="2026-11-23T12:00:00Z")
            records.extend(deployment_evidence.normalize(document, tenant_id="tenant", project_id="project",
                                                         source_connection_id="connection"))
        self.admit(records)
        result = self.read()
        self.assertEqual(result["total_items"], 1)
        self.assertEqual(result["grouped_records"], 3)
        history = result["items"][0]["history"]
        self.assertEqual(result["items"][0]["source_system"], "gitlab")
        self.assertEqual(result["items"][0]["history_count"], 3)
        self.assertEqual({row["status"] for row in history}, {"succeeded", "failed"})
        self.assertEqual({row["native_job_id"] for row in history}, {"514", "515"})
        self.assertTrue(all(row["receipt_id"] and row["record_revision"] for row in history))
        self.authority.denied.add("connection")
        self.assertEqual(self.read()["items"], [])

    def test_deployment_latest_source_status_and_scope_safe_bounded_history(self):
        base = dict(id="running", tenant_id="tenant", product_id="product", project_id="project",
                    source_connection_id="connection", source_scope="8", deployment_id="24",
                    environment="staging", event_type="deployment_attempt", status="running",
                    observed_at="2026-11-23T09:00:00Z", event_time="2026-11-23T08:00:00Z",
                    received_at="2026-11-24T12:00:00Z", dependencies=["connection"], record_id="record",
                    record_revision="revision", receipt_id="receipt", stage="admitted")
        success = base | dict(id="success", status="succeeded", observed_at="2026-11-23T10:00:00Z",
                              received_at="2026-11-23T12:00:00Z")
        others = [base | {field: "other", "id": field} for field in (
            "tenant_id", "product_id", "project_id", "source_connection_id", "source_scope", "environment", "deployment_id")]
        grouped = deployment_summaries([success, base, *others])
        self.assertEqual(len(grouped), 8)
        row = next(row for row in grouped if row["history_count"] == 2)
        self.assertEqual(row["status"], "succeeded")
        self.assertEqual(row["event_time"], success["observed_at"])
        self.assertEqual([item["status"] for item in row["history"]], ["running", "succeeded"])
        self.assertEqual(row["id"], deployment_summaries([base])[0]["id"])
        bounded, = deployment_summaries([base | {"id": str(i)} for i in range(101)])
        self.assertEqual(bounded["history_count"], 101)
        self.assertEqual(len(bounded["history"]), 100)
        self.assertNotIn("dependencies", bounded["history"][0])

    def test_all_source_types_and_original_event_time_without_story_link(self):
        kinds = [("github", "story_issue"), ("gitlab", "commit"), ("jenkins", "cicd_tasks"),
                 ("sonarqube", "quality_gate"), ("argocd", "deployment"), ("adp.delivery", "native_run_report"),
                 ("slack", "message"), ("pagerduty", "incident"), ("linear", "ticket"), ("future", "new_event")]
        for index, (source, kind) in enumerate(kinds):
            self.admit([self.record(source, kind, str(index))], key=source)
        result = self.read()
        self.assertEqual(set(result["event_types"]), {kind for _, kind in kinds})
        self.assertEqual(len(result["items"]), len(kinds))
        self.assertTrue(all(row["received_at"] == "2026-11-23T12:00:00Z" for row in result["items"]))
        self.assertTrue(all(row["event_time"] == "2026-10-01T10:00:00Z" for row in result["items"]))
        self.assertNotIn("must not be exposed", json.dumps(result))

    def test_repeated_publications_do_not_consume_unique_event_budget(self):
        record = self.record("github", "issue", "42")
        for index in range(4):
            self.admit([record], key=f"publication-{index}")
        with patch("insights.worker.events.MAX_ROWS", 1):
            self.assertEqual(len(self.read()["items"]), 1)

    def test_identical_evidence_is_read_once_across_collection_receipts(self):
        record = self.record("github", "pipeline_run", "pipeline-125")
        for index in range(5):
            self.admit([record], key=f"collection-{index}")
        original = self.storage.get_object
        reads = []
        def read(**kwargs):
            if "/objects/" in kwargs["Key"]:
                reads.append(kwargs["Key"])
            return original(**kwargs)
        with patch.object(self.storage, "get_object", read):
            result = self.read()
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(len(reads), 1)
        self.assertEqual(result["items"][0]["record_id"], "pipeline-125")
        # Reuse is per request and must never cache a caller's source authority.
        self.authority.denied.add("github")
        self.assertEqual(self.read()["items"], [])

    def test_pipeline_presentation_preserves_source_context_without_raw_payload(self):
        self.admit([self.record("gitlab", "pipeline_run", "pipeline-125") | {
            "native_id": "125", "source_commit": "a" * 40,
            "environment": "staging", "url": "https://gitlab.example/coach/-/pipelines/125",
        }])
        row = self.read()["items"][0]
        self.assertEqual(row["native_id"], "125")
        self.assertEqual(row["source_commit"], "a" * 40)
        self.assertEqual(row["url"], "https://gitlab.example/coach/-/pipelines/125")
        self.assertNotIn("payload", row)

    def test_parallel_final_authority_check_still_denies_revoked_source(self):
        self.admit([self.record("gitlab", "pipeline_run", "125")])
        calls = []
        def allowed(source, scope):
            calls.append((source, scope))
            return len(calls) == 1
        with self.assertRaises(HTTPException) as error:
            EventReader(self.sink, allowed, "secret").read(**self.params)
        self.assertEqual(error.exception.status_code, 403)

    def test_metadata_reads_overlap_but_source_validation_and_limits_still_apply(self):
        from threading import Barrier
        for index in range(2):
            self.admit([self.record("github", "issue", str(index))], key=str(index))
        rendezvous = Barrier(2)
        original = self.storage.get_object
        def read(**kwargs):
            if "/states/" in kwargs["Key"]:
                rendezvous.wait(timeout=3)
            return original(**kwargs)
        with patch.object(self.storage, "get_object", read):
            self.assertEqual(len(self.read()["items"]), 2)
        with patch("insights.worker.events.MAX_OBJECTS", 1):
            with self.assertRaises(HTTPException) as error:
                self.read()
            self.assertEqual(error.exception.status_code, 429)

    def test_repeated_receipts_use_separate_bounded_metadata_budget(self):
        for index in range(20):
            self.admit([self.record("github", "issue", "same")], key=str(index))
        reader = EventReader(self.sink, lambda source, scope: True, "secret")
        with patch("insights.worker.events.MAX_OBJECTS", 1):
            self.assertEqual(reader.read(**self.params)["total_items"], 1)
        self.assertEqual(reader.objects, 1)
        self.assertEqual(reader.metadata_objects, 40)
        with patch("insights.worker.events.MAX_METADATA_OBJECTS", 39):
            with self.assertRaises(HTTPException) as error:
                self.read()
            self.assertEqual(error.exception.status_code, 429)
        # Metadata still consumes the shared byte budget.
        with patch("insights.worker.events.MAX_BYTES", 1):
            with self.assertRaises(HTTPException) as error:
                self.read()
            self.assertEqual(error.exception.status_code, 429)

    def test_repeated_payload_still_checks_sources_on_every_receipt(self):
        record = self.record("github", "issue", "same")
        for key in ("first", "second"):
            self.admit([record], key=key)
        state_key = next(key for key in self.storage.objects if "/states/" in key)
        state = json.loads(self.storage.objects[state_key])
        state["manifest"]["sources"] = []
        self.storage.objects[state_key] = json.dumps(state).encode()
        with self.assertRaisesRegex(ValueError, "invalid admitted sources"):
            self.read()

    def test_pagination_filter_and_replay_deduplicate_source_revisions(self):
        rows = [self.record("github", "issue", str(n)) for n in range(3)]
        self.admit(rows)
        self.admit(rows[:1], key="retry")
        first = self.read(limit=2)
        second = self.read(limit=2, cursor=first["next_cursor"])
        self.assertEqual(len(first["items"]) + len(second["items"]), 3)
        self.assertFalse({row["id"] for row in first["items"]} & {row["id"] for row in second["items"]})
        self.assertEqual(len(self.read(source="github", event_type="issue")["items"]), 3)
        for changes in ({"viewer_id": "other"}, {"source": "github"}, {"cursor": first["next_cursor"] + "bad"}):
            with self.assertRaises(HTTPException) as error:
                self.read(limit=2, cursor=first["next_cursor"], **changes) if "cursor" not in changes else self.read(limit=2, **changes)
            self.assertEqual(error.exception.status_code, 409)

    def test_issue_drilldown_preserves_native_number_and_repository_scope(self):
        for scope in ("42", "43"):
            self.admit([self.record("connection", "story_issue", "global-" + scope) | {
                "source_system": "github", "source_scope": scope, "native_number": "7",
            }], key=scope)
        rows = self.read()["items"]
        self.assertEqual({row["story_ref"]["source_scope"] for row in rows}, {"42", "43"})
        self.assertTrue(all(row["story_ref"]["native_number"] == "7" for row in rows))
        self.assertTrue(all(row["story_ref"]["source_connection_id"] == "connection" for row in rows))
        self.authority.denied.add("connection")
        self.assertEqual(self.read()["items"], [])

    def test_issue_drilldown_does_not_guess_from_record_id(self):
        self.admit([self.record("github", "story_issue", "123") | {"source_scope": "42"}])
        self.assertNotIn("story_ref", self.read()["items"][0])

    def test_new_commit_invalidates_cursor_and_keeps_same_number_in_other_repository(self):
        first_record = self.record("github", "issue", "42") | {"source_scope": "repository-a"}
        second_record = self.record("github", "issue", "42") | {"source_scope": "repository-b"}
        self.admit([first_record, self.record("github", "issue", "43") | {"source_scope": "repository-a"}])
        first_page = self.read(limit=1)
        self.assertEqual(len(first_page["items"]), 1)
        self.assertIsNotNone(first_page["next_cursor"])
        self.admit([second_record], key="second-repository")
        with self.assertRaises(HTTPException) as error:
            self.read(limit=1, cursor=first_page["next_cursor"])
        self.assertEqual(error.exception.status_code, 409)
        current = self.read(limit=1)
        remaining = self.read(limit=1, cursor=current["next_cursor"])
        last = self.read(limit=1, cursor=remaining["next_cursor"])
        rows = current["items"] + remaining["items"] + last["items"]
        self.assertEqual({row["source_scope"] for row in rows},
                         {"repository-a", "repository-b"})
        self.assertEqual(len({row["id"] for row in rows}), 3)
        self.authority.denied.add("github")
        with self.assertRaises(HTTPException) as error:
            self.read(limit=1, cursor=current["next_cursor"])
        self.assertEqual(error.exception.status_code, 409)
        self.assertEqual(self.read()["items"], [])

    def test_other_product_revoked_sources_and_uncommitted_uploads_are_absent(self):
        self.admit([self.record("github", "issue", "allowed")])
        self.admit([self.record("gitlab", "issue", "other-product")], key="other", product="other")
        self.authority.denied.add("github")
        result = self.read()
        self.assertEqual(result["items"], [])
        self.assertEqual(result["sources"], [])
        self.assertEqual(self.read(project_id="foreign")["items"], [])

    def test_changed_bytes_fail_without_exposing_events(self):
        self.admit([self.record("github", "issue", "one")])
        key = next(key for key in self.storage.objects if "/objects/" in key)
        self.storage.objects[key] = self.storage.objects[key].replace(b'"one"', b'"two"')
        with self.assertRaisesRegex(ValueError, "digest mismatch"):
            self.read()

    def test_native_usage_and_committed_profile_facts(self):
        S3UsageSink(self.sink, "tenant", "project", "product").admit("a" * 64, {
            "line": {"tenant_id": "tenant", "project_id": "project", "source_event_id": "usage-1", "line_id": "line-1"}})
        fact = {**self.record("adp.profile", "product", "product"), "schema_version": "registry/1.0",
                "mapping_version": "profile/1", "normalized_revision": "b" * 64,
                "subject_ref": {"record_type": "product", "record_id": "product"}, "source_snapshot": {"product_id": "product"}}
        self.sink.admit(fact["normalized_revision"], fact)
        self.assertEqual({row["event_type"] for row in self.read()["items"]}, {"usage_line"})
        self.sink.commit_batch("tenant", "project", "adp.profile", "batch", [fact])
        self.assertEqual({row["event_type"] for row in self.read()["items"]}, {"usage_line", "product"})

    def test_repeated_observation_keeps_earliest_receipt_in_any_scan_order(self):
        reader = EventReader(self.sink, lambda source, scope: True, "secret")
        reader.read(**self.params)
        record = self.record("github", "issue", "one")
        reader.add(record, "2026-11-23T12:00:00Z", "later", "admitted")
        reader.add(record, "2026-11-22T12:00:00Z", "earliest", "admitted")
        reader.add(record, "2026-11-23T13:00:00Z", "latest", "admitted")
        self.assertEqual(len(reader.rows), 1)
        self.assertEqual(reader.rows[0]["receipt_id"], "earliest")
        self.assertEqual(reader.rows[0]["received_at"], "2026-11-22T12:00:00Z")
        with self.assertRaisesRegex(ValueError, "outside tenant/project"):
            reader.add(record | {"tenant_id": "foreign"}, "2026-11-23T13:00:00Z", "bad", "admitted")

    def test_repeated_pipeline_snapshots_still_validate_every_digest(self):
        from test_pipeline_publication import source_page, publisher, SOURCE_KEY, WINDOW
        exported, _, _ = source_page()
        for generation in (2, 3):
            exported, _, _ = source_page(generation=generation)
            content, manifest = publisher.project_batch([exported], tenant_id="example-tenant", project_id="example-project",
                cell_id="example-cell", generation=generation, window=WINDOW, observed_at=WINDOW["end"], source_keys=[SOURCE_KEY])
            publisher.store_projected_batch(self.storage, "bucket", parquet_bytes=content, manifest=manifest)
        self.assertEqual(self.read(tenant_id="example-tenant", project_id="example-project")["total_items"], 1)
        payloads = [key for key in self.storage.objects if key.endswith("/pipelines.parquet")]
        self.assertEqual(len(payloads), 2)
        self.storage.objects[payloads[-1]] += b"tampered"
        with self.assertRaises((ValueError, HTTPException)):
            self.read(tenant_id="example-tenant", project_id="example-project")

    def test_real_pipeline_projection_and_immutable_manifest(self):
        from test_pipeline_publication import source_page, publisher, SOURCE_KEY, WINDOW
        exported, _, _ = source_page()
        content, manifest = publisher.project_batch([exported], tenant_id="example-tenant", project_id="example-project",
            cell_id="example-cell", generation=2, window=WINDOW, observed_at=WINDOW["end"], source_keys=[SOURCE_KEY])
        publisher.store_projected_batch(self.storage, "bucket", parquet_bytes=content, manifest=manifest)
        result = self.read(tenant_id="example-tenant", project_id="example-project")
        self.assertEqual(len(result["items"]), 1)
        self.assertEqual(result["items"][0]["event_type"], "cicd_pipelines")
        self.assertEqual(result["items"][0]["stage"], "stored")
        self.assertEqual(result["items"][0]["native_number"], "7")

    def test_issue_filter_does_not_scan_unrelated_pipeline_history(self):
        from test_pipeline_publication import source_page, publisher, SOURCE_KEY, WINDOW
        exported, _, _ = source_page()
        for generation in (2, 3):
            exported, _, _ = source_page(generation=generation, revision=f"revision-{generation}")
            content, manifest = publisher.project_batch([exported], tenant_id="example-tenant", project_id="example-project",
                cell_id="example-cell", generation=generation, window=WINDOW, observed_at=WINDOW["end"], source_keys=[SOURCE_KEY])
            publisher.store_projected_batch(self.storage, "bucket", parquet_bytes=content, manifest=manifest)
        # A historical pipeline snapshot exceeds the allowed scan. The selected
        # issue feed must remain readable, while broad/pipeline reads fail closed.
        with patch("insights.worker.events.MAX_ROWS", 1):
            result = self.read(tenant_id="example-tenant", project_id="example-project", event_type="story_issue")
            self.assertEqual(result["items"], [])
            for event_type in (None, "cicd_pipelines"):
                with self.assertRaises(HTTPException) as error:
                    self.read(tenant_id="example-tenant", project_id="example-project", event_type=event_type)
                self.assertEqual(error.exception.status_code, 429)
        self.admit([self.record("connection", "story_issue", "issue") | {
            "source_system": "gitlab", "source_scope": "8", "native_number": "4",
        }])
        self.assertEqual(self.read(event_type="story_issue")["items"][0]["story_ref"]["native_number"], "4")
        self.authority.denied.add("connection")
        self.assertEqual(self.read(event_type="story_issue")["items"], [])

    def test_route_checks_tenant_product_and_disabled_feature(self):
        app = FastAPI()
        app.include_router(events_router(self.authority, self.sink, enabled=lambda: True))
        client = TestClient(app)
        params = {key: value for key, value in self.params.items() if key != "viewer_id"}
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "cursor-secret"}):
            result = client.get("/internal/v2/events", params=params, headers={"Authorization": "Bearer token"})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.headers["Cache-Control"], "no-store")
            self.assertEqual(client.get("/internal/v2/events", params=params | {"tenant_id": "other"}).status_code, 403)


if __name__ == "__main__":
    unittest.main()
