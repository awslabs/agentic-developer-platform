"""Mounted native story publication through the retained history reader."""

import base64
import copy
import hashlib
import json
import pathlib
import sys
import unittest

from fastapi import FastAPI
from fastapi.testclient import TestClient

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))
from modules.insights.worker.dataset_runtime import dataset_router
from modules.insights.worker.story_trace import accounting, selected_story, trace_router


class StoryTraceIntegrationTest(unittest.TestCase):
    def test_gitlab_instance_collision(self):
        selected = {"source_connection_id": "gitlab-connection-a", "source_system": "gitlab",
                    "source_scope": "42", "native_number": "3"}
        root = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                "source_connection_id": "gitlab-connection-a", "source_system": "gitlab",
                "source_scope": "42", "native_number": "3", "native_id": "100",
                "record_type": "story_issue", "record_id": "gitlab:42:story_issue:100", "record_revision": "1"}
        nodes = [{**root, "source_connection_id": "adp.delivery", "record_type": "native_node",
                  "record_id": f"node-{index}", "record_revision": "1", "flow_id": f"flow-{index}",
                  "node_id": f"node-{index}", "payload": {"repository_connection": {
                      "provider": "gitlab", "instance": f"https://gitlab-{index}.example", "project_id": 42},
                      "provider_repository_id": 42, "issue_ref": "3"}}
                 for index in (1, 2)]
        chosen, _, _, _ = selected_story([root, *nodes], selected, "product-a", "https://gitlab-1.example")
        self.assertEqual([row["record_id"] for row in chosen], [root["record_id"], "node-1"])
        unknown, _, _, _ = selected_story([root, *nodes], selected, "product-a")
        self.assertEqual([row["record_id"] for row in unknown], [root["record_id"]])

    def test_replayed_native_evidence_is_one_node_without_losing_revisions(self):
        from modules.insights.worker.story_trace import distinct_pipeline_observations, story_edges

        node = {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "adp.delivery",
                "record_type": "native_node", "record_id": "node-1", "record_revision": "1",
                "flow_id": "flow-1", "node_id": "node-1"}
        decision = {**node, "record_type": "native_decision", "record_id": "decision-1",
                    "payload": {"outcome": "retry"}}
        changed = {**decision, "record_revision": "2", "payload": {"outcome": "proceed"}}
        other_source = {**decision, "source_connection_id": "other-source"}
        records = [node, decision, copy.deepcopy(node), copy.deepcopy(decision), changed, other_source]
        actual = distinct_pipeline_observations(records)
        self.assertEqual(actual, [node, decision, changed, other_source])
        edges, _ = story_edges(actual, actual)
        self.assertEqual(sum(edge["kind"] == "delivery_task" for edge in edges), 2)
        self.assertEqual(len(records), 6)  # Display projection never mutates retained input.

    def test_accounting_follows_admission_order_not_revision_label(self):
        earlier = {"record_type": "usage_line", "product_id": "product-a", "source_connection_id": "adp.usage",
                   "record_id": "line-1", "record_revision": "usage-9", "currency": "USD", "basis": "metered",
                   "amount_state": "known", "amount": "1.10"}
        correction = {**earlier, "record_revision": "usage-10", "amount": "1.35"}
        self.assertEqual(accounting([earlier, correction], "product-a"), {"USD": {"metered": {
            "known_subtotal": "1.35", "complete": True}}})
        self.assertEqual(accounting([earlier, earlier, correction], "product-a"),
                         accounting([earlier, correction], "product-a"))

    def test_observed_deployment_status_vocabulary(self):
        from modules.insights.adapters import deployment_evidence
        from modules.insights.tests.test_deployment_evidence import observed
        from modules.insights.tests.test_admission_contract import TENANT, PROJECT, SOURCE
        from modules.insights.worker.story_trace import deployment_unverified

        success = deployment_evidence.normalize(observed(
            "A2", "Succeeded", "2026-11-01T11:00:00Z", "2026-11-01T11:04:00Z"),
            tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE)
        unknown = deployment_evidence.normalize(observed(
            "A3", "Running", "2026-11-01T12:00:00Z", None),
            tenant_id=TENANT, project_id=PROJECT, source_connection_id=SOURCE)
        self.assertEqual(success[0]["outcome"], "succeeded")
        self.assertFalse(deployment_unverified(success))
        self.assertTrue(deployment_unverified(success + unknown))

    def test_revocation(self):
        from unittest.mock import patch
        import os

        self._publish_historical_trace()
        token = base64.urlsafe_b64encode(json.dumps({"source_connection_id": "source-a",
            "source_system": "github", "source_scope": "42", "native_number": "3"}).encode()).decode().rstrip("=")
        params = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                  "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z", "limit": 1}
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
            first = self.client.get(f"/internal/v2/stories/{token}/trace", params=params)
            self.assertEqual(first.status_code, 200, first.text)
            cursor = first.json()["next_cursor"]
            self.assertIsNotNone(cursor)
            self.allowed = False
            denied = self.client.get(f"/internal/v2/stories/{token}/trace", params={**params, "cursor": cursor})
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn("nodes", denied.text)
            self.allowed = True
            manifests = list(pathlib.Path(self.source.directory.name).rglob("uploads/manifests/*.json"))
            admissions = [json.loads(path.read_text())["receipt"]["admission_id"] for path in sorted(manifests)]
            newer = self.client.post("/internal/v2/datasets/publish", json={
                "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                "admission_ids": admissions, "generation": 2, "include_history": True,
            })
            self.assertEqual(newer.status_code, 200, newer.text)
            stale = self.client.get(f"/internal/v2/stories/{token}/trace", params={**params, "cursor": cursor})
            self.assertEqual(stale.status_code, 409)
            self.assertNotIn("nodes", stale.text)
    def test_unrelated_revoked_source_is_not_a_story_dependency(self):
        import os
        from unittest.mock import patch
        from insights.datasets import publisher
        import pyarrow.parquet as parquet

        self._publish_historical_trace()
        selected = {"source_connection_id": "source-a", "source_system": "github",
                    "source_scope": "42", "native_number": "3"}
        token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
        params = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                  "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z"}
        original_upload = self.source.sink.upload_manifest
        original_manifest = publisher.verified_manifest
        original_table = parquet.read_table
        linked = False

        def upload(*args, **kwargs):
            value, receipt = original_upload(*args, **kwargs)
            return {**value, "sources": [*value["sources"], "source-b"]}, receipt

        def manifest(*args, **kwargs):
            value = original_manifest(*args, **kwargs)
            value["history"]["row_count"] += 1
            return value

        def table(*args, **kwargs):
            rows = original_table(*args, **kwargs).to_pylist()
            root = json.loads(rows[0]["record_json"])
            extra = {**root, "source_connection_id": "source-b", "source_scope": "99",
                     "record_id": "other-issue", "native_number": "99"}
            if linked:
                extra["parent_ref"] = {key: root[key] for key in (
                    "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")}
            rows.append({"record_json": json.dumps(extra)})
            class History:
                def to_pylist(self):
                    return rows
            return History()

        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}), \
                patch.object(self.source.sink, "upload_manifest", side_effect=upload), \
                patch.object(publisher, "verified_manifest", side_effect=manifest), \
                patch.object(parquet, "read_table", side_effect=table):
            response = self.client.get(f"/internal/v2/stories/{token}/trace", params=params)
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual(response.json()["dependencies"], ["source-a"])
            self.assertNotIn("other-issue", response.text)
            linked = True
            denied = self.client.get(f"/internal/v2/stories/{token}/trace", params=params)
            self.assertEqual(denied.status_code, 403)
            self.assertNotIn("nodes", denied.text)
            self.allowed_sources.add("source-b")
            allowed = self.client.get(f"/internal/v2/stories/{token}/trace", params=params)
            self.assertEqual(allowed.status_code, 200, allowed.text)
            self.assertEqual(allowed.json()["dependencies"], ["source-a", "source-b"])
            self.allowed_sources.remove("source-b")
            self.assertEqual(self.client.get(f"/internal/v2/stories/{token}/trace", params=params).status_code, 403)

    def test_native_admission_accepts_continuation_and_rejects_foreign_pages(self):
        from insights.adapters.native_lineage import normalize
        from modules.insights.tests.test_lineage_export import FixtureSource

        page = FixtureSource().page("product-a", "project-a", limit=50, cursor=None)
        page["product_id"] = "product-a"
        page["items"][0]["payload"].update(issue_ref="3", provider_repository_id=42,
            repository_connection={"provider": "github", "installation_id": 1})
        page["complete"] = False
        page["next_cursor"] = "continuation"
        self.assertGreater(len(normalize(page, tenant_id="tenant-a", project_id="project-a",
                                         source_connection_id="adp.delivery")), 0)
        connection = {"provider": "gitlab", "instance": "https://gitlab.example", "project_id": 42}
        page["items"][0]["payload"]["repository_connection"] = connection
        records = normalize(page, tenant_id="tenant-a", project_id="project-a", source_connection_id="adp.delivery")
        projected = next(record for record in records if record["record_type"] == "native_node")
        self.assertEqual(projected["payload"]["repository_connection"], {
            "provider": "gitlab", "instance": "https://gitlab.example", "provider_repository_id": 42})
        self.assertEqual(connection["project_id"], 42)
        connection["project_id"] = 99
        with self.assertRaisesRegex(ValueError, "repository identity mismatch"):
            normalize(page, tenant_id="tenant-a", project_id="project-a", source_connection_id="adp.delivery")
        connection["project_id"] = 42
        page["complete"], page["next_cursor"] = True, None
        page["items"][0]["project_id"] = "foreign"
        with self.assertRaisesRegex(ValueError, "outside selected scope"):
            normalize(page, tenant_id="tenant-a", project_id="project-a", source_connection_id="adp.delivery")

    def test_native_continuation_replay_and_story_free_page(self):
        from modules.insights.scripts.publish_ci_evidence import publish_native_page
        from modules.insights.tests.test_lineage_export import FixtureSource, RecordingSink
        from lineage_export import emit_page
        from upload_sessions import UploadSessions, upload_router

        self.app.include_router(upload_router(UploadSessions(
            self.authority, self.source.sink, enabled=lambda: True)))
        self.client = TestClient(self.app, headers={"Authorization": "Bearer fixture-token"})
        native = FixtureSource()
        native.items[0]["payload"].update(issue_ref="3", provider_repository_id=42,
            repository_connection={"provider": "gitlab", "instance": "https://gitlab.example", "project_id": 42})
        for item in native.items:
            item["event_time"] = "2026-11-21T14:03:00Z"
        pages = (native.items[:1], native.items[1:])
        seen = []

        def page(product_id, project_id, *, limit, cursor):
            seen.append(cursor)
            return {"schema_version": "lineage-source-v1", "source_stream": "project", "tenant_id": "tenant-a",
                    "project_id": "project-a", "items": pages[0 if cursor is None else 1],
                    "next_cursor": "page-two" if cursor is None else None,
                    "high_watermark": "2026-11-21T14:04:00Z", "complete": cursor is not None}

        native.page = page

        class InterruptedSink(RecordingSink):
            fail_once = True

            def advance(self, tenant_id, project_id, next_cursor, previous_etag):
                if self.fail_once:
                    self.fail_once = False
                    raise OSError("interrupted after admission")
                super().advance(tenant_id, project_id, next_cursor, previous_etag)

        sink = InterruptedSink()
        receipts = []

        def publish(selected):
            receipt = publish_native_page(selected, product_id="product-a", policy_revision="native-policy-1",
                base_url="https://gateway.example", token="fixture-token", client=self.client)
            receipts.append(receipt)
            return receipt

        def emit():
            return emit_page(native, sink, tenant_id="tenant-a", product_id="product-a",
                             project_id="project-a", enabled=True, publish_trace=publish)

        with self.assertRaisesRegex(OSError, "interrupted after admission"):
            emit()
        self.assertIsNone(sink.cursor)
        first = emit()
        self.assertEqual(first["next_cursor"], "page-two")
        self.assertEqual(receipts[0]["admission_id"], receipts[1]["admission_id"])
        self.assertEqual(sink.cursor, "page-two")
        second = emit()
        self.assertTrue(second["complete"])
        self.assertNotEqual(first["trace_admission_id"], second["trace_admission_id"])
        self.assertEqual(seen, [None, None, "page-two"])
        manifests = list(pathlib.Path(self.source.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 2)

        other = copy.deepcopy(native.items[0])
        other["payload"]["node_kind"] = "other"
        empty = {**page("product-a", "project-a", limit=50, cursor="page-two"), "items": [other]}
        self.assertEqual(publish(empty), {"state": "no_story_facts"})
        self.assertEqual(len(list(pathlib.Path(self.source.directory.name).rglob(
            "uploads/manifests/*.json"))), 2)

    def setUp(self):
        from modules.insights.tests.test_story_runtime import StoryPublicationTest

        self.source = StoryPublicationTest()
        self.source.setUp()
        self.addCleanup(self.source.doCleanups)
        self.allowed = True
        self.allowed_source = "source-a"
        self.allowed_sources = {"source-a", "adp.delivery"}
        self.tenant_id = "tenant-a"
        self.project_id = "project-a"
        self.product_id = "product-a"
        self.calls = 0

        class Authority:
            def __init__(authority_self, fixture):
                authority_self.fixture = fixture

            def authenticate(authority_self, authorization):
                if authorization != "Bearer fixture-token":
                    raise PermissionError("unauthenticated")
                return "fixture-token", {"org_id": authority_self.fixture.tenant_id, "user_id": "reader-a"}

            def grant(authority_self, token, actor, tenant_id, project_id, product_id, source):
                authority_self.fixture.calls += 1
                return (authority_self.fixture.allowed and source in authority_self.fixture.allowed_sources
                        and (tenant_id, project_id, product_id) ==
                        (authority_self.fixture.tenant_id, authority_self.fixture.project_id,
                         authority_self.fixture.product_id))

        self.authority = Authority(self)
        self.app = FastAPI()
        self.app.include_router(dataset_router(self.authority, self.source.sink, enabled=lambda: True))
        self.app.include_router(trace_router(self.authority, self.source.sink, enabled=lambda: True))
        self.client = TestClient(self.app, headers={"Authorization": "Bearer fixture-token"})

    def test_limits_and_recovery(self):
        import os
        from unittest.mock import patch
        from insights.datasets import publisher

        selected = {"source_connection_id": "source-a", "source_system": "github",
                    "source_scope": "42", "native_number": "3"}
        token = base64.urlsafe_b64encode(json.dumps(selected).encode()).decode().rstrip("=")
        path = f"/internal/v2/stories/{token}/trace"
        params = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                  "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z", "limit": 1}
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
            pending = self.client.get(path, params=params)
            self.assertEqual(pending.status_code, 409)
            self.assertNotIn("nodes", pending.text)
            calls = self.calls
            off = FastAPI()
            off.include_router(trace_router(self.authority, self.source.sink, enabled=lambda: False))
            with patch.object(publisher, "document", side_effect=AssertionError("disabled reader touched storage")):
                disabled = TestClient(off, headers={"Authorization": "Bearer fixture-token"}).get(path, params=params)
            self.assertEqual(disabled.status_code, 503)
            self.assertEqual(self.calls, calls)
            self._publish_historical_trace()
            base = publisher.prefix(self.source.sink, "tenant-a", "project-a", "product-a")
            pointer, _ = publisher.document(self.source.sink.client, self.source.sink.bucket, base + "published.json")
            original_manifest = publisher.verified_manifest
            with patch.object(publisher, "verified_manifest", side_effect=lambda *args, **kwargs:
                              original_manifest(*args, **{**kwargs, "max_input_bytes": 1})):
                capped = self.client.get(path, params=params)
            self.assertEqual(capped.status_code, 429)
            self.assertNotIn("nodes", capped.text)
            deadline = FastAPI()
            ticks = iter([0, 21])
            deadline.include_router(trace_router(self.authority, self.source.sink, enabled=lambda: True,
                                                 clock=lambda: next(ticks)))
            timed_out = TestClient(deadline, headers={"Authorization": "Bearer fixture-token"}).get(path, params=params)
            self.assertEqual(timed_out.status_code, 503)
            self.assertNotIn("nodes", timed_out.text)
            # Source authorization and sealed reads may exceed ten seconds while
            # still completing inside the bounded worker/Gateway request budget.
            delayed = FastAPI()
            ticks = iter([0])
            delayed.include_router(trace_router(self.authority, self.source.sink, enabled=lambda: True,
                                                clock=lambda: next(ticks, 15)))
            completed = TestClient(delayed, headers={"Authorization": "Bearer fixture-token"}).get(path, params=params)
            self.assertEqual(completed.status_code, 200, completed.text)
            self.assertEqual(self.client.get(path, params={**params, "limit": 101}).status_code, 422)
            first = self.client.get(path, params=params)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertIsNotNone(first.json()["next_cursor"])
            second = self.client.get(path, params={**params, "cursor": first.json()["next_cursor"]})
            self.assertEqual(second.status_code, 200, second.text)
            self.assertNotEqual(first.json()["nodes"], second.json()["nodes"])
            interrupted = {"schema_version": "dataset-pending/2.0", "state": "pending",
                           "pointer": {**pointer, "generation": pointer["generation"] + 1,
                                       "dataset_version": "f" * 64, "manifest_sha256": "f" * 64}}
            _, pending_etag = publisher.document(self.source.sink.client, self.source.sink.bucket, base + "pending.json")
            publisher.put(self.source.sink.client, self.source.sink.bucket, base + "pending.json", interrupted, pending_etag)
            recovered = self.client.get(path, params=params)
            self.assertEqual(recovered.status_code, 200, recovered.text)
            self.assertEqual(recovered.json()["dataset_version"], first.json()["dataset_version"])
            self.assertEqual(publisher.document(self.source.sink.client, self.source.sink.bucket,
                                                base + "published.json")[0], pointer)
            self._assert_slice_cap_and_continuation(first.json()["nodes"][0], path, params, selected)

    def _assert_slice_cap_and_continuation(self, root, path, params, selected):
        import hmac
        import os
        from unittest.mock import patch

        import pyarrow.parquet as parquet
        from insights.datasets import publisher

        old = [{**root, "event_time": "2025-01-01T00:00:00Z", "record_revision": f"old-{index:04d}"}
               for index in range(1000)]
        newest = {**root, "event_time": "2026-11-22T12:00:00Z", "record_revision": "new-1000"}
        records = [*old, newest]
        linked, _, _, _ = selected_story(records, selected, "product-a")
        self.assertEqual(len(linked), 1001)
        actual_manifest = publisher.verified_manifest

        def manifest(*args, **kwargs):
            value = actual_manifest(*args, **kwargs)
            value["history"]["row_count"] = len(records)
            return value

        class History:
            def to_pylist(self):
                return [{"record_json": json.dumps(record)} for record in records]

        window = {**params, "start": "2026-11-01T00:00:00Z", "end": "2026-11-23T00:00:00Z", "limit": 100}
        with patch.object(publisher, "verified_manifest", side_effect=manifest), patch.object(parquet, "read_table", return_value=History()):
            visible = self.client.get(path, params=window)
            self.assertEqual(visible.status_code, 200, visible.text)
            self.assertEqual([node["record_revision"] for node in visible.json()["nodes"]], ["new-1000"])
            self.assertNotIn("trace_capped", visible.json()["gaps"])
            self.assertIsNone(visible.json()["next_cursor"])

            records[:] = [{**record, "event_time": "2026-11-22T12:00:00Z"} for record in records]
            first = self.client.get(path, params=window)
            self.assertEqual(first.status_code, 200, first.text)
            self.assertEqual(len(first.json()["nodes"]), 100)
            self.assertIn("trace_capped", first.json()["gaps"])
            self.assertIsNotNone(first.json()["next_cursor"])

            part, _ = first.json()["next_cursor"].split(".", 1)
            position = json.loads(base64.urlsafe_b64decode(part + "=" * (-len(part) % 4)))
            position["offset"] = 999
            part = base64.urlsafe_b64encode(json.dumps(position).encode()).decode().rstrip("=")
            cursor = part + "." + hmac.new(os.environ["INSIGHTS_PIPELINE_CURSOR_SECRET"].encode(), part.encode(), hashlib.sha256).hexdigest()
            boundary = self.client.get(path, params={**window, "cursor": cursor})
            self.assertEqual(boundary.status_code, 200, boundary.text)
            self.assertEqual([node["record_revision"] for node in boundary.json()["nodes"]], ["old-0998"])
            self.assertIsNotNone(boundary.json()["next_cursor"])
            continued = self.client.get(path, params={**window, "cursor": boundary.json()["next_cursor"]})
            self.assertEqual(continued.status_code, 200, continued.text)
            self.assertEqual([node["record_revision"] for node in continued.json()["nodes"]], ["old-0999"])

    def test_historical_trace(self):
        from modules.insights.scripts.publish_ci_evidence import publish, publish_native_action, publish_native_page
        from modules.insights.tests.test_lineage_export import FixtureSource, RecordingSink
        from modules.insights.tests.test_report_evidence import EXPECTED, JUNIT, context
        from insights.adapters import report_evidence
        from lineage_export import emit_page
        from upload_sessions import UploadSessions, upload_router
        from unittest.mock import patch
        import os

        self._publish_historical_trace()
        self.app.include_router(upload_router(UploadSessions(
            self.authority, self.source.sink, enabled=lambda: True)))
        self.client = TestClient(self.app, headers={"Authorization": "Bearer fixture-token"})
        native = FixtureSource()
        native.items[0]["payload"].update(issue_ref="3", provider_repository_id=42,
            repository_connection={"provider": "github", "installation_id": 1})
        native.items[4]["payload"].update(provider="github", provider_repository_id=42,
                                          head_sha="a" * 40)
        foreign = copy.deepcopy(native.items[0])
        foreign.update(record_id="node-b", node_id="node-b")
        foreign["payload"]["provider_repository_id"] = 43
        native.items.append(foreign)
        unrelated = copy.deepcopy(native.items[2])
        unrelated.update(record_id="run-other", flow_id="flow-other")
        native.items.append(unrelated)
        for item in native.items:
            item["event_time"] = "2026-11-21T14:03:00Z"
        original_page = native.page

        def page(product_id, project_id, *, limit, cursor):
            return {**original_page(product_id, project_id, limit=limit, cursor=cursor),
                    "high_watermark": "2026-11-21T14:04:00Z"}

        native.page = page
        receipt = emit_page(native, RecordingSink(), tenant_id="tenant-a", product_id="product-a",
                            project_id="project-a", enabled=True,
                            publish_trace=lambda selected: publish_native_page(
                                selected, product_id="product-a", policy_revision="native-policy-1",
                                base_url="https://gateway.example", token="fixture-token", client=self.client))
        self.assertEqual(receipt["records"], 9)
        self.assertEqual(len(receipt["trace_admission_id"]), 64)
        qualified = {**EXPECTED, "source_system": "github", "source_scope": "42"}
        report_document, report_object = report_evidence.capture(
            context("junit", JUNIT, source_system="github", source_scope="42"), JUNIT,
            expected=qualified)
        ci_receipt = publish(report_document, product_id="product-a", base_url="https://gateway.example",
                             token="fixture-token", client=self.client, report_object=report_object)
        self.assertEqual(ci_receipt["state"], "admitted")
        missing, missing_bytes = report_evidence.capture(
            context("junit", JUNIT, source_system="github", source_scope="42",
                    source_revision="revision-missing", run_id="run-missing"), None,
            expected={**qualified, "run_id": "run-missing"})
        self.assertIsNone(missing_bytes)
        self.assertEqual(missing["report_details"]["gaps"], ["report_missing"])
        publish(missing, product_id="product-a", base_url="https://gateway.example",
                token="fixture-token", client=self.client)
        coverage_bytes = b'<coverage lines-covered="8" lines-valid="10"/>'
        coverage_context = context("cobertura", coverage_bytes, source_system="github", source_scope="42",
                                   source_revision="coverage-revision", run_id="coverage-run")
        coverage_context["report"] = {**coverage_context["report"], "artifact_id": "coverage-report"}
        coverage_document, coverage_raw = report_evidence.capture(
            coverage_context, coverage_bytes, expected={**qualified, "run_id": "coverage-run"})
        publish(coverage_document, product_id="product-a", base_url="https://gateway.example",
                token="fixture-token", client=self.client, report_object=coverage_raw)
        deployment = publish_native_action(native.items[5], source_connection_id="adp.delivery",
            policy_revision="native-policy-1", base_url="https://gateway.example", token="fixture-token",
            product_id="product-a", client=self.client)
        self.assertEqual(len(deployment), 1)
        foreign_expected = {**EXPECTED, "subject_sha": "b" * 40, "run_id": "run-foreign"}
        foreign_report = {**context("junit", JUNIT, subject_sha="b" * 40, run_id="run-foreign",
                                    source_revision="revision-foreign")}
        foreign_report["report"] = {**foreign_report["report"], "artifact_id": "foreign-report"}
        unrelated_document, unrelated_raw = report_evidence.capture(
            foreign_report, JUNIT, expected=foreign_expected)
        publish(unrelated_document, product_id="product-a", base_url="https://gateway.example",
                token="fixture-token", client=self.client, report_object=unrelated_raw)
        same_sha_foreign = {**EXPECTED, "source_system": "github", "source_scope": "43",
                            "run_id": "foreign-repo-run"}
        foreign_context = context("junit", JUNIT, source_system="github", source_scope="43",
                                  source_revision="revision-foreign-repo", run_id="foreign-repo-run")
        foreign_context["report"] = {**foreign_context["report"], "artifact_id": "foreign-repo-report"}
        foreign_document, foreign_raw = report_evidence.capture(
            foreign_context, JUNIT, expected=same_sha_foreign)
        publish(foreign_document, product_id="product-a", base_url="https://gateway.example",
                token="fixture-token", client=self.client, report_object=foreign_raw)
        old_context = context("junit", JUNIT, source_revision="legacy-revision", run_id="legacy-run")
        old_context["report"] = {**old_context["report"], "artifact_id": "legacy-report"}
        old_document, old_raw = report_evidence.capture(
            old_context, JUNIT, expected={**EXPECTED, "run_id": "legacy-run"})
        publish(old_document, product_id="product-a", base_url="https://gateway.example",
                token="fixture-token", client=self.client, report_object=old_raw)
        manifests = list(pathlib.Path(self.source.directory.name).rglob("uploads/manifests/*.json"))
        ids = [json.loads(path.read_text())["receipt"]["admission_id"] for path in manifests]
        published = self.client.post("/internal/v2/datasets/publish", json={
            "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
            "admission_ids": ids, "generation": 2, "include_history": True})
        self.assertEqual(published.status_code, 200, published.text)
        token = base64.urlsafe_b64encode(json.dumps({"source_connection_id": "source-a",
            "source_system": "github", "source_scope": "42", "native_number": "3"}).encode()).decode().rstrip("=")
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
            response = self.client.get(f"/internal/v2/stories/{token}/trace", params={
                "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z"})
        self.assertEqual(response.status_code, 200, response.text)
        records = response.json()["nodes"]
        self.assertEqual(len(records), 24)
        self.assertEqual([(item["payload"]["attempt"], item["payload"]["terminal_receipt"]["outcome"])
                          for item in records if item["record_type"] == "native_run_report"],
                         [(1, "failed"), (2, "complete")])
        self.assertEqual([item["payload"]["detail"]["deployment_receipt"]["operation_key"]
                          for item in records if item["record_type"] == "native_action"
                          and item["payload"]["action_kind"] == "deployment_verification"], ["deploy-1"])
        self.assertEqual([(item["attempt"], item["outcome"]) for item in records
                          if item["record_type"] == "test_result" and item["run_test_ref"]["record_id"].endswith("/first")],
                         [(1, "failed"), (2, "passed")])
        self.assertEqual({item["report"]["sha256"] for item in records
                          if item["record_type"] == "source_evidence"},
                         {hashlib.sha256(JUNIT).hexdigest(), hashlib.sha256(coverage_bytes).hexdigest()})
        self.assertEqual([item["coverage"] for item in records if item["record_type"] == "source_evidence"
                          and item["coverage"] is not None], [{"covered": 8, "total": 10}])
        self.assertEqual([item["deployment_id"] for item in records
                          if item["record_type"] == "deployment_attempt"], ["deploy-1"])
        self.assertNotIn("foreign-repo-run", json.dumps(response.json()))
        self.assertNotIn("legacy-run", json.dumps(response.json()))
        self.assertIn("ci_repository_unqualified", response.json()["gaps"])
        self.assertIn("report_missing", response.json()["gaps"])
        self.assertIn("deployment_unverified", response.json()["gaps"])
        self.assertEqual(response.json()["dependencies"], ["adp.delivery", "source-a"])

    def _publish_historical_trace(self):
        body = self.source.body()
        original = body["pages"][0]
        self.source.scope["receipt"]["items"] = 3
        for index, kind, parent in ((1, "story_merge", "100"), (2, "story_review", "200")):
            identifier = str((index + 1) * 100)
            native = self.source.native(kind, int(identifier), parent=parent,
                                        review_sha="a" * 40 if kind == "story_review" else "",
                                        merge_sha="b" * 40 if kind == "story_merge" else "")
            item = copy.deepcopy(original["page"]["items"][0])
            observation = item["observation"]
            encoded = json.dumps(native, separators=(",", ":")).encode()
            raw = base64.b64decode(native["Raw"])
            item["item_sha256"] = f"{index + 1:064x}"
            observation["source_native_key"].update(Kind=kind, NativeID=identifier)
            observation["source_ref"].update(record_type=kind, record_id=identifier)
            observation["subject_ref"].update(record_type=kind, record_id=identifier)
            observation["source_snapshot"]["item_sha256"] = item["item_sha256"]
            observation.update(native_bytes=base64.b64encode(raw).decode(), native_sha256=hashlib.sha256(raw).hexdigest(),
                               normalized_bytes=base64.b64encode(encoded).decode(),
                               normalized_sha256=hashlib.sha256(encoded).hexdigest())
            original["page"]["items"].append(item)
            original["policies"].append({"item_sha256": item["item_sha256"], "descriptor_sha256": "c" * 64})
        admitted = self.source.publish(body)
        self.assertEqual(admitted.status_code, 200, admitted.text)
        manifests = list(pathlib.Path(self.source.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 3)
        admission_ids = [json.loads(path.read_text())["receipt"]["admission_id"] for path in sorted(manifests)]
        published = self.client.post("/internal/v2/datasets/publish", json={
            "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
            "admission_ids": admission_ids, "generation": 1, "include_history": True,
        }, headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(published.status_code, 200, published.text)
        token = base64.urlsafe_b64encode(json.dumps({
            "source_connection_id": "source-a", "source_system": "github", "source_scope": "42",
            "native_number": "3",
        }).encode()).decode().rstrip("=")
        import os
        from unittest.mock import patch
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
            response = self.client.get(f"/internal/v2/stories/{token}/trace", params={
                "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                "start": "2026-11-01T00:00:00Z", "end": "2026-11-22T00:00:00Z",
            }, headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(response.status_code, 200, response.text)
        result = response.json()
        self.assertEqual(result["dataset_version"], published.json()["dataset_version"])
        self.assertEqual(result["dependencies"], ["source-a"])
        self.assertEqual([(node["record_type"], node["record_id"], node["historical_membership"])
                          for node in result["nodes"]], [("story_issue", "github:42:story_issue:100", "unknown"),
                                                            ("story_merge", "github:42:story_merge:200", "unknown"),
                                                            ("story_review", "github:42:story_review:300", "unknown")])
        self.assertEqual(result["nodes"][2]["reviewed_sha"], "a" * 40)
        self.assertEqual([(edge["from"]["record_type"], edge["to"]["record_type"], edge["kind"])
                          for edge in result["edges"]], [
            ("story_issue", "story_merge", "native_parent"),
            ("story_merge", "story_review", "native_parent"),
        ])
        self.assertEqual(result["nodes"][1]["merge_sha"], "b" * 40)
        self.assertEqual(result["nodes"][0]["event_time"], "2026-11-21T14:03:00Z")
        self.assertEqual(result["nodes"][0]["native_sha256"], hashlib.sha256(base64.b64decode(
            self.source.native("story_issue", 100)["Raw"])).hexdigest())
        self.assertGreaterEqual(self.calls, 2)

    def test_historical_trace_with_report(self):
        from modules.insights.tests.test_admission_contract import (
            AdmissionContractTests, BASE, PRODUCT, PROJECT, SOURCE, TENANT, report_declaration, trace_with_report,
        )
        from unittest.mock import patch
        import os

        fixture = AdmissionContractTests()
        fixture.setUp()
        try:
            report = b'<testsuite tests="1"><testcase name="pass"/></testsuite>'
            record = json.loads(trace_with_report(report))
            record.update(record_id="github:42:story_issue:100", record_type="story_issue",
                          source_system="github", source_scope="42", native_id="100", native_number="3",
                          event_time="2025-09-01T01:00:00Z", record_revision="story-r1",
                          historical_membership="unknown")
            trace = json.dumps(record).encode() + b"\n"
            session = fixture.start(trace, report, payload=report_declaration(trace, report))
            self.assertEqual(session.status_code, 201, session.text)
            fixture.uploaded(session, trace, report)
            admission_id = session.json()["session_id"]
            self.assertEqual(fixture.request("POST", BASE + f"/upload-sessions/{admission_id}/finalize").status_code, 201)
            self.tenant_id, self.project_id, self.product_id = TENANT, PROJECT, PRODUCT
            self.allowed_source = SOURCE
            self.allowed_sources = {SOURCE}
            app = FastAPI()
            app.include_router(dataset_router(self.authority, fixture.sink, enabled=lambda: True))
            app.include_router(trace_router(self.authority, fixture.sink, enabled=lambda: True))
            client = TestClient(app)
            headers = {"Authorization": "Bearer fixture-token"}
            published = client.post("/internal/v2/datasets/publish", headers=headers, json={
                "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                "admission_ids": [admission_id], "generation": 1, "include_history": True,
            })
            self.assertEqual(published.status_code, 200, published.text)
            token = base64.urlsafe_b64encode(json.dumps({"source_connection_id": SOURCE,
                "source_system": "github", "source_scope": "42", "native_number": "3"}).encode()).decode().rstrip("=")
            with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
                response = client.get(f"/internal/v2/stories/{token}/trace", headers=headers, params={
                    "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                    "start": "2025-09-01T00:00:00Z", "end": "2025-09-02T00:00:00Z",
                })
            self.assertEqual(response.status_code, 200, response.text)
            result = response.json()
            self.assertEqual(result["dataset_version"], published.json()["dataset_version"])
            self.assertEqual([item["record_id"] for item in result["nodes"]], ["github:42:story_issue:100"])
            self.assertEqual(result["nodes"][0]["report"]["sha256"], fixture.manifest(admission_id)[0]["objects"][1]["sha256"])
            self.assertEqual(result["nodes"][0]["historical_membership"], "unknown")
            corrected_report = b'<testsuite tests="1"><testcase name="corrected"/></testsuite>'
            corrected_record = {**record, "record_revision": "story-r2", "event_time": "2025-09-01T01:01:00Z",
                                "report": {**record["report"], "version_id": "attempt-2",
                                           "sha256": hashlib.sha256(corrected_report).hexdigest()}}
            corrected_trace = json.dumps(corrected_record).encode() + b"\n"
            corrected_declaration = report_declaration(corrected_trace, corrected_report)
            corrected_declaration["source_revision"] = "source-fixed-2"
            corrected_declaration["idempotency_key"] = "run-fixed-2"
            corrected_declaration["objects"][1]["report"]["version_id"] = "attempt-2"
            second = fixture.start(corrected_trace, corrected_report, payload=corrected_declaration)
            self.assertEqual(second.status_code, 201, second.text)
            fixture.uploaded(second, corrected_trace, corrected_report)
            second_id = second.json()["session_id"]
            self.assertEqual(fixture.request("POST", BASE + f"/upload-sessions/{second_id}/finalize").status_code, 201)
            corrected = client.post("/internal/v2/datasets/publish", headers=headers, json={
                "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                "admission_ids": [admission_id, second_id], "generation": 2, "include_history": True,
            })
            self.assertEqual(corrected.status_code, 200, corrected.text)
            query = {"tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                     "start": "2025-09-01T00:00:00Z", "end": "2025-09-02T00:00:00Z"}
            with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
                history = client.get(f"/internal/v2/stories/{token}/trace", headers=headers, params=query)
                self.assertEqual(history.status_code, 200, history.text)
                self.assertEqual([(node["record_revision"], node["report"]["sha256"])
                                  for node in history.json()["nodes"]], [
                    ("story-r1", hashlib.sha256(report).hexdigest()),
                    ("story-r2", hashlib.sha256(corrected_report).hexdigest()),
                ])
                for node, expected in zip(history.json()["nodes"], (report, corrected_report), strict=True):
                    reference = {key: node[key] for key in (
                        "tenant_id", "project_id", "source_connection_id", "record_type", "record_id", "record_revision")}
                    reference.update(dataset_version=corrected.json()["dataset_version"],
                                     report_sha256=node["report"]["sha256"])
                    record_token = base64.urlsafe_b64encode(json.dumps(reference).encode()).decode().rstrip("=")
                    evidence = client.get(f"/internal/v2/stories/{token}/evidence/{record_token}",
                                          headers=headers, params=query)
                    self.assertEqual(evidence.status_code, 200, evidence.text)
                    self.assertEqual(evidence.content, expected)
        finally:
            fixture.doCleanups()

    def test_updates_and_gaps(self):
        from modules.insights.tests.test_admission_contract import (
            AdmissionContractTests, BASE, PRODUCT, PROJECT, SOURCE, TENANT, declaration,
        )
        from modules.insights.tests.test_lineage_export import FixtureSource
        from modules.insights.tests.test_usage_contract import line, page
        from modules.insights.scripts.publish_ci_evidence import publish_native_page, publish_usage_page
        from upload_sessions import UploadSessions, upload_router
        from unittest.mock import patch
        import os

        fixture = AdmissionContractTests()
        fixture.setUp()
        try:
            self.tenant_id, self.project_id, self.product_id = TENANT, PROJECT, PRODUCT
            self.allowed_sources = {SOURCE, "adp.delivery", "adp.usage"}
            app = FastAPI()
            app.include_router(dataset_router(self.authority, fixture.sink, enabled=lambda: True))
            app.include_router(trace_router(self.authority, fixture.sink, enabled=lambda: True))
            app.include_router(upload_router(UploadSessions(self.authority, fixture.sink, enabled=lambda: True)))
            client = TestClient(app, headers={"Authorization": "Bearer fixture-token"})
            story = {"tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                     "source_connection_id": SOURCE, "source_system": "github", "source_scope": "42",
                     "native_number": "3", "native_id": "100", "record_type": "story_issue",
                     "record_id": "github:42:story_issue:100", "record_revision": "story-1",
                     "event_time": "2025-09-01T01:00:00Z", "historical_membership": "unknown"}
            trace = json.dumps(story).encode() + b"\n"
            session = fixture.start(trace, payload=declaration(trace))
            self.assertEqual(session.status_code, 201, session.text)
            fixture.uploaded(session, trace)
            admission_id = session.json()["session_id"]
            self.assertEqual(fixture.request("POST", BASE + f"/upload-sessions/{admission_id}/finalize").status_code, 201)
            native = FixtureSource()
            native.items[0]["payload"].update(issue_ref="3", provider_repository_id=42,
                repository_connection={"provider": "github", "installation_id": 1})
            native.items = native.items[:3]
            for item in native.items:
                item.update(tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT,
                            event_time="2025-09-01T01:00:00Z")
            native_page = native.page("product-a", "project-a", limit=50, cursor=None)
            native_page.update(tenant_id=TENANT, project_id=PROJECT, high_watermark="2025-09-01T02:00:00Z")
            native_receipt = publish_native_page(native_page, product_id=PRODUCT,
                policy_revision="native-1", base_url="https://gateway.example", token="fixture-token", client=client)
            admitted_lines = page([line("usage-9", 1, "metered", "1.10", project=PROJECT),
                                   line("unknown-1", 2, "metered", None, state="unknown", project=PROJECT),
                                   line("zero-1", 3, "settled", "0.00", project=PROJECT)], project=PROJECT)
            admitted_lines["tenant_id"] = TENANT
            for item in admitted_lines["items"]:
                item["tenant_id"] = TENANT
            first_usage = publish_usage_page(admitted_lines, product_id=PRODUCT,
                observed_at="2025-09-01T02:00:00Z", base_url="https://gateway.example",
                token="fixture-token", client=client)
            admissions = [admission_id, native_receipt["admission_id"], first_usage["admission_id"]]

            def publish_dataset(generation):
                published = client.post("/internal/v2/datasets/publish", json={
                    "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                    "admission_ids": admissions, "generation": generation, "include_history": True,
                })
                self.assertEqual(published.status_code, 200, published.text)
                return published.json()["dataset_version"]

            token = base64.urlsafe_b64encode(json.dumps({"source_connection_id": SOURCE,
                "source_system": "github", "source_scope": "42", "native_number": "3"}).encode()).decode().rstrip("=")

            def read():
                result = client.get(f"/internal/v2/stories/{token}/trace", params={
                    "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                    "start": "2025-09-01T00:00:00Z", "end": "2025-09-02T00:00:00Z",
                })
                self.assertEqual(result.status_code, 200, result.text)
                return result.json()

            with patch.dict(os.environ, {"INSIGHTS_PIPELINE_CURSOR_SECRET": "fixture-secret"}):
                old_version = publish_dataset(1)
                before = read()
                correction = line("usage-10", 4, "metered", "1.35", project=PROJECT)
                correction["line_id"] = "usage-9"
                correction["tenant_id"] = TENANT
                corrected_page = page([correction], project=PROJECT)
                corrected_page["tenant_id"] = TENANT
                second_usage = publish_usage_page(corrected_page, product_id=PRODUCT,
                    observed_at="2025-09-01T04:00:00Z", base_url="https://gateway.example",
                    token="fixture-token", client=client)
                self.assertEqual(publish_usage_page(corrected_page, product_id=PRODUCT,
                    observed_at="2025-09-01T04:00:00Z", base_url="https://gateway.example",
                    token="fixture-token", client=client)["admission_id"], second_usage["admission_id"])
                admissions.append(second_usage["admission_id"])
                new_version = publish_dataset(2)
                after = read()
                import pyarrow.parquet as parquet

                original_read = parquet.read_table

                def tied_history(content):
                    rows = original_read(content).to_pylist()
                    for row in rows:
                        record = json.loads(row["record_json"])
                        if (record["record_type"] == "usage_line" and record["record_id"] == "usage-9"
                                and record["record_revision"] == "usage-9"):
                            record["event_time"] = "2025-09-01T04:00:00Z"
                            row["record_json"] = json.dumps(record)

                    class History:
                        def to_pylist(self):
                            return rows

                    return History()

                with patch.object(parquet, "read_table", side_effect=tied_history):
                    same_time = read()
            self.assertEqual(before["dataset_version"], old_version)
            self.assertEqual(after["dataset_version"], new_version)
            self.assertNotEqual(old_version, new_version)
            self.assertEqual([node["record_revision"] for node in after["nodes"] if node["record_id"] == "usage-9"],
                             ["usage-9", "usage-10"])
            self.assertEqual(before["accounting_by_currency_and_basis"], {"USD": {
                "metered": {"known_subtotal": "1.10", "complete": False},
                "settled": {"known_subtotal": "0.00", "complete": True}}})
            self.assertEqual(after["accounting_by_currency_and_basis"]["USD"]["metered"],
                             {"known_subtotal": "1.35", "complete": False})
            tied = [node for node in same_time["nodes"] if node["record_id"] == "usage-9"]
            self.assertEqual([node["record_revision"] for node in tied], ["usage-10", "usage-9"])
            self.assertEqual(tied[0]["event_time"], tied[1]["event_time"])
            self.assertEqual(same_time["accounting_by_currency_and_basis"]["USD"]["metered"],
                             {"known_subtotal": "1.35", "complete": False})
            self.assertIn("ci_evidence_unavailable", after["gaps"])
            self.assertIn("cost_incomplete", after["gaps"])
            self.assertEqual(after["freshness"]["source_observed_at"], "2025-09-01T04:00:00Z")
            self.assertIsNone(after["freshness"]["aggregated_at"])
            self.assertIsNotNone(after["freshness"]["published_at"])
        finally:
            fixture.doCleanups()


if __name__ == "__main__":
    unittest.main()
