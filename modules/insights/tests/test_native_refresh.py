"""SCN-CONT-01/02/03: mounted native consumption with independent object and record oracles."""

import io
import json
import sys
import tempfile
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.error import HTTPError
from urllib.parse import parse_qs, urlsplit
from unittest.mock import patch

import httpx
from botocore.credentials import Credentials
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT.parent), str(ROOT), str(ROOT / "worker"), str(ROOT / "emitter")]

from continuous_runtime import ServiceGateway
from lineage_export import LineageS3
from native_refresh import refresh_scope
from source_refresh import source_router
from s3_admission import S3Admission
from insights.adapters import native_lineage, usage_lineage
from insights.datasets.catalog import digest, encoded
from insights.scripts.publish_ci_evidence import publish_native_page, publish_usage_page
from insights.worker.events import EventReader
from test_lineage_export import FixtureSource
from test_registry_runtime import SharedS3
from test_usage_contract import line, page as usage_page
from upload_sessions import UploadSessions, upload_router


class ClockedStorage(SharedS3):
    def __init__(self, directory, now):
        super().__init__(directory)
        self.now = now

    def get_object(self, **kwargs):
        return {**super().get_object(**kwargs), "LastModified": self.now}

    def delete_object(self, *, Key, **kwargs):
        self._file(Key).unlink(missing_ok=True)

    def paginate(self, **kwargs):
        for page in super().paginate(**kwargs):
            yield {"Contents": [{**item, "LastModified": self.now} for item in page["Contents"]]}


class NativeRefreshTest(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.now = datetime(2026, 1, 1, tzinfo=UTC)
        self.storage = ClockedStorage(self.directory.name, self.now)
        self.evidence = S3Admission(self.storage, "fixture-bucket", "fixture-key")
        self.revoked = set()
        self.foreign = False
        self.stream = "project"
        self.crash = False
        self.later_adjustment = False
        self.published = {}
        self.reads = []
        self.jobs = {}
        self.scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                      "cell_id": "cell-a", "generation": "1", "interval_seconds": 600,
                      "feeds": [{"source_id": "source-a", "grant_id": "source-a", "binding_generation": 2,
                                 "feed": "pipeline.runs.v1"}],
                      "native_delegations": {"adp.delivery": "delivery-grant", "adp.usage": "usage-grant"}}
        self.scopes = [self.scope]
        self.native = FixtureSource().page("product-a", "project-a", limit=50, cursor=None)
        self.native["items"] = [item for item in self.native["items"] if item["record_type"] != "node"]
        next(item for item in self.native["items"] if item["record_type"] == "decision")["payload"]["decision_kind"] = "review_approved"
        self.native.update(source_stream="project", policy_revision="delegation:delivery-grant:1")
        self.usage = usage_page([line("amount-1", 1, "settled", "2.00"),
                                 line("adjust-1", 2, "settled", "-0.25", adjustment_of="amount-1")])
        self.usage["policy_revision"] = "delegation:usage-grant:1"

        fixture = self

        class Authority:
            def authenticate(self, authorization):
                if authorization != "Bearer fixture-token":
                    raise PermissionError("unauthorized")
                return "fixture-token", {"org_id": "tenant-a", "user_id": "fixture-user"}

            def get(self, path, token):
                if path.endswith("/insights-policy"):
                    return {"enabled": True, "revision": 1}
                raise AssertionError(path)

            def grant(self, token, actor, tenant, project, product, source):
                return (product, source) not in fixture.revoked

        self.authority = Authority()
        self.uploads = UploadSessions(self.authority, self.evidence, enabled=lambda: True, clock=lambda: self.now)
        admission_app = FastAPI()
        admission_app.include_router(upload_router(self.uploads))
        self.admission_client = TestClient(admission_app, headers={"Authorization": "Bearer fixture-token"})
        self.addCleanup(self.admission_client.close)
        self.admission_error = None
        post = self.admission_client.post

        def admission_post(url, **kwargs):
            if kwargs.get("json", {}).get("product_id") == "product-a" and self.admission_error is not None:
                if isinstance(self.admission_error, httpx.HTTPStatusError):
                    return self.admission_error.response
                raise self.admission_error
            return post(url, **kwargs)

        publisher_transport = patch.object(self.admission_client, "post", side_effect=admission_post)
        publisher_transport.start()
        self.addCleanup(publisher_transport.stop)

        def opener(request, timeout):
            self.assertEqual(timeout, 30)
            self.assertTrue(request.get_header("Authorization", "").startswith("AWS4-HMAC-SHA256 "))
            path = urlsplit(request.full_url)
            params = parse_qs(path.query)
            if path.path.endswith("/insights-selections"):
                return io.BytesIO(json.dumps({"items": self.scopes, "next_cursor": None}).encode())
            if path.path.endswith("/insights-admission"):
                product = json.loads(request.data)["product_id"]
                job_id = "job-" + product
                self.jobs[job_id] = product
                return io.BytesIO(json.dumps({"job_id": job_id}).encode())
            if path.path.endswith("/insights-readback"):
                job_id = path.path.split("/")[-2]
                return io.BytesIO(json.dumps({"job_id": job_id, "product_id": self.jobs[job_id],
                                              "project_id": "project-a", "state": "running"}).encode())
            source = "adp.delivery" if path.path.endswith("/insights/export") else "adp.usage"
            product = params["product_id"][0]
            selected = next(scope for scope in self.scopes if scope["product_id"] == product)
            self.assertEqual(request.get_header("X-l5-delegation-id"), selected["native_delegations"][source])
            self.reads.append((source, params.get("cursor")))
            if ("product-a", source) in self.revoked:
                raise HTTPError(request.full_url, 403, "denied", {}, None)
            page = dict(self.native if source == "adp.delivery" else self.usage)
            page["policy_revision"] = "delegation:" + selected["native_delegations"][source] + ":1"
            if source == "adp.usage" and not self.later_adjustment:
                page["items"] = page["items"][:1]
            if self.foreign and product == "product-a":
                page["project_id"] = "project-b"
            if source == "adp.delivery":
                if product == "product-a" and self.stream is None:
                    page.pop("source_stream", None)
                else:
                    page["source_stream"] = self.stream if product == "product-a" else "project"
                page["items"] = [{**item, "product_id": product} for item in page["items"]]
            return io.BytesIO(json.dumps(page).encode())

        self.gateway = ServiceGateway("https://gateway.example", "us-east-1", opener=opener,
                                      export_base_url="https://gateway.example",
                                      credentials=Credentials("fixture-key", "fixture-secret"))

        def native_publisher(page, **kwargs):
            receipt = publish_native_page(page, **kwargs, client=self.admission_client)
            records = native_lineage.normalize({**page, "product_id": kwargs["product_id"]},
                                               tenant_id="tenant-a", project_id="project-a",
                                               source_connection_id="adp.delivery")
            for record in records:
                self.published[("native", record["record_id"], record["record_revision"])] = record
            return receipt

        def usage_publisher(page, **kwargs):
            receipt = publish_usage_page(page, **kwargs, client=self.admission_client)
            records = usage_lineage.normalize({"page": page, "product_id": kwargs["product_id"],
                                                "observed_at": kwargs["observed_at"]},
                                               tenant_id="tenant-a", project_id="project-a",
                                               source_connection_id="adp.usage")
            for record in records:
                self.published[("usage", record["record_id"], record["record_revision"])] = record
            if self.crash:
                raise RuntimeError("process lost after admission before cursor acknowledgement")
            return receipt

        def consume(*args, **kwargs):
            return refresh_scope(*args, **kwargs, native_publisher=native_publisher,
                                 usage_publisher=usage_publisher)

        app = FastAPI()
        app.include_router(source_router(self.authority, self.evidence, enabled=lambda: True,
                                         interval_seconds=lambda: 600, selection=lambda: self.scope,
                                         clock=lambda: self.now, opener=lambda *_: None,
                                         service_gateway=self.gateway,
                                         native_admission_url="https://admission.example", native_consumer=consume))
        self.client = TestClient(app)

    def tick(self):
        return self.client.post("/internal/v2/sources/continuous/tick", json={"cell_id": "cell-a"},
                                headers={"Authorization": "Bearer fixture-token"})

    def test_ci_03_01(self):
        for index in range(2):
            self.later_adjustment = index == 1
            response = self.tick()
            self.assertEqual(response.status_code, 200, response.text)
            self.assertEqual([entry["state"] for entry in response.json()["feeds"][-2:]],
                             ["admitted", "admitted"])
            self.assertTrue(all(len(entry["admission_id"]) == 64 for entry in response.json()["feeds"][-2:]))
        self.assertIn(("native", "run_report:run-1"), {(kind, identifier) for kind, identifier, _ in self.published})
        self.assertIn(("native", "run_report:run-2"), {(kind, identifier) for kind, identifier, _ in self.published})
        self.assertEqual({record["payload"]["attempt"] for record in self.published.values()
                          if record["record_type"] == "native_run_report"}, {1, 2})
        self.assertIn(("native_decision", "decision:decision-1", "review_approved"),
                      {(record["record_type"], record["record_id"], record["payload"]["decision_kind"])
                       for record in self.published.values() if record["record_type"] == "native_decision"})
        self.assertEqual({(record["attempt_id"], record["amount"]) for record in self.published.values()
                          if record["record_type"] == "usage_line"}, {("attempt-1", "2.00"), ("attempt-1", "-0.25")})
        self.assertEqual(len([key for key in self.published if key[0] == "usage"]), 2)
        self.assertEqual(len([key for key in self.published if key[0] == "native"]), len(self.native["items"]))
        self.assertEqual(len(list(Path(self.directory.name).rglob("cursor.json"))), 1)
        self.assertEqual(len(list(Path(self.directory.name).rglob("scope=*.json"))), 1)
        self.scope["feeds"] = []
        native_only = self.tick()
        self.assertEqual(native_only.status_code, 200, native_only.text)
        self.assertEqual({feed["source"] for feed in native_only.json()["feeds"]}, {"adp.delivery", "adp.usage"})
        events = self.events("product-a")
        self.assertEqual({(event["event_type"], event["record_id"]) for event in events["items"]
                          if event["event_type"] in ("native_run_report", "native_decision", "usage_line")},
                         {("native_run_report", "run_report:run-1"),
                          ("native_run_report", "run_report:run-2"),
                          ("native_decision", "decision:decision-1"),
                          ("usage_line", "amount-1"), ("usage_line", "adjust-1")})

    def test_ci_03_02(self):
        self.crash = True
        with self.assertRaisesRegex(RuntimeError, "process lost"):
            self.tick()
        checkpoints = list(Path(self.directory.name).rglob("cursor.json"))
        self.assertTrue(all(json.loads(path.read_text())["cursor"] is None for path in checkpoints))
        self.assertEqual({record["record_id"] for record in self.published.values()
                          if record["record_type"] == "usage_line"}, {"amount-1"})
        self.crash = False
        self.now += timedelta(minutes=10)
        self.assertEqual(self.tick().status_code, 200)
        self.later_adjustment = True
        for _ in range(2):
            self.assertEqual(self.tick().status_code, 200)
        self.assertEqual({record["record_id"] for record in self.published.values()
                          if record["record_type"] == "usage_line"}, {"amount-1", "adjust-1"})
        self.assertEqual(len([key for key in self.published if key[0] == "usage"]), 2)
        self.assertEqual(len([event for event in self.events("product-a")["items"]
                              if event["event_type"] == "usage_line"]), 2)

    def test_admission_httpx_failures_isolate_products(self):
        self.scope["native_delegations"] = {"adp.usage": "usage-grant"}
        self.scopes.append({**self.scope, "product_id": "product-b",
                            "native_delegations": {"adp.usage": "usage-grant-b"}})
        request = httpx.Request("POST", "https://admission.example/upload-sessions")
        failures = [(httpx.HTTPStatusError("denied", request=request,
                                         response=httpx.Response(403, request=request)), "skipped", "denied"),
                    (httpx.HTTPStatusError("unavailable", request=request,
                                         response=httpx.Response(503, request=request)), "deferred", "admission_unavailable"),
                    (httpx.ReadTimeout("unavailable", request=request), "deferred", "admission_unavailable")]
        for failure, state, reason in failures:
            with self.subTest(failure=type(failure).__name__, reason=reason):
                self.admission_error = failure
                response = self.tick()
                self.assertEqual(response.status_code, 200, response.text)
                feeds = [feed for feed in response.json()["feeds"] if feed.get("source") == "adp.usage"]
                self.assertEqual(feeds[0], {"source": "adp.usage", "state": state, "reason": reason})
                self.assertEqual(feeds[1]["state"], "admitted")
                self.assertEqual(self.events("product-a")["items"], [])
                self.assertEqual(len(self.events("product-b")["items"]), 1)
                namespace = digest(encoded(["tenant-a", "project-a", "product-a", "1", "adp.usage", "usage-grant"]))
                checkpoint = self.evidence._read(
                    f"lineage/v1/tenant=tenant-a/project=project-a/usage/source=adp.usage/scope={namespace}/cursor.json")
                self.assertIsNone(checkpoint[0]["cursor"])

    def test_expired_committed_page_replays_then_admits_adjustment(self):
        self.scope["feeds"] = []
        self.scope["native_delegations"] = {"adp.usage": "usage-grant"}
        self.crash = True
        with self.assertRaisesRegex(RuntimeError, "process lost"):
            self.tick()
        checkpoints = list(Path(self.directory.name).rglob("cursor.json"))
        pending = json.loads(checkpoints[0].read_text())
        self.assertIn("pending", pending)
        original = list(self.published.values())
        reads = list(self.reads)
        self.crash = False
        self.now += timedelta(minutes=16)
        self.later_adjustment = True
        with patch.object(self.admission_client, "put", wraps=self.admission_client.put) as upload:
            response = self.tick()
            self.assertEqual(response.json()["feeds"][0]["state"], "admitted", response.text)
            upload.assert_not_called()
        self.assertEqual(self.reads, reads)
        self.assertEqual(list(self.published.values()), original)
        self.assertEqual(json.loads(checkpoints[0].read_text()), {"cursor": None})
        response = self.tick()
        self.assertEqual(response.json()["feeds"][0]["state"], "admitted", response.text)
        self.assertEqual({event["record_id"] for event in self.events("product-a")["items"]},
                         {"amount-1", "adjust-1"})
        self.assertEqual(len(self.events("product-a")["items"]), 2)

    def test_non_projected_native_items_still_require_valid_scope_and_type(self):
        item = self.native["items"][0]
        for kind, changes in (("flow", {"tenant_id": "tenant-b"}),
                              ("execution", {"project_id": "project-b"}),
                              ("flow", {"product_id": "product-b"}),
                              ("unknown", {})):
            with self.subTest(kind=kind, changes=changes):
                page = {**self.native, "items": [{**item, "record_type": kind, **changes}]}
                with self.assertRaisesRegex(ValueError, "outside selected scope"):
                    publish_native_page(page, product_id="product-a", policy_revision=page["policy_revision"],
                                        base_url="https://admission.example", token="fixture-token",
                                        client=self.admission_client)
        self.assertEqual(self.events("product-a")["items"], [])

    def test_expired_committed_replay_requires_matching_receipt_and_current_authority(self):
        self.scope["feeds"] = []
        self.scope["native_delegations"] = {"adp.usage": "usage-grant"}
        self.crash = True
        with self.assertRaisesRegex(RuntimeError, "process lost"):
            self.tick()
        checkpoint = next(Path(self.directory.name).rglob("cursor.json"))
        pending = checkpoint.read_bytes()
        self.crash = False
        self.now += timedelta(minutes=16)
        get = self.admission_client.get
        for changes in ({"digest": "0" * 64}, {"admission_id": "0" * 64}, {"state": "pending"}, None):
            with self.subTest(changes=changes):
                def read_receipt(url, **kwargs):
                    if changes is None:
                        self.revoked.add(("product-a", "adp.usage"))
                    response = get(url, **kwargs)
                    if changes is not None:
                        return httpx.Response(200, json={**response.json(), **changes}, request=response.request)
                    return response

                with patch.object(self.admission_client, "get", side_effect=read_receipt), \
                        patch.object(self.admission_client, "put", wraps=self.admission_client.put) as upload:
                    response = self.tick()
                    self.assertEqual(response.json()["feeds"][0]["reason"],
                                     "denied" if changes is None else "invalid_source_page")
                    upload.assert_not_called()
                self.assertEqual(checkpoint.read_bytes(), pending)
                self.assertEqual(len(self.events("product-a")["items"]), 1)

    def test_snapshot_cursor_replay_keeps_pending_bytes_and_timestamp(self):
        self.scope["feeds"] = []
        self.scope["native_delegations"] = {"adp.usage": "usage-grant"}
        self.usage.update(complete=False, next_cursor="snapshot-1")
        self.assertEqual(self.tick().json()["feeds"][0]["next_cursor"], "snapshot-1")
        self.usage = {**self.usage, "items": self.usage["items"][1:], "complete": True, "next_cursor": None}
        self.later_adjustment = True
        self.crash = True
        with self.assertRaisesRegex(RuntimeError, "process lost"):
            self.tick()
        published = json.loads(json.dumps(list(self.published.values())))
        reads = list(self.reads)
        checkpoints = list(Path(self.directory.name).rglob("cursor.json"))
        self.assertEqual(json.loads(checkpoints[0].read_text())["cursor"], "snapshot-1")
        self.now += timedelta(minutes=10)
        self.crash = False
        self.foreign = True
        self.revoked.add(("product-a", "adp.usage"))
        self.assertEqual(self.tick().json()["feeds"][0]["state"], "skipped")
        self.revoked.clear()
        self.assertEqual(self.tick().json()["feeds"][0]["state"], "admitted")
        self.assertEqual(self.reads, reads)
        self.assertEqual(list(self.published.values()), published)
        self.assertEqual(json.loads(checkpoints[0].read_text()), {"cursor": None})
        self.assertEqual({event["record_id"] for event in self.events("product-a")["items"]},
                         {"amount-1", "adjust-1"})

    def test_ci_12_03_service_restart_replays_pending_native_upload_without_new_bytes(self):
        from service_admission import ServiceAdmissionClient

        self.scope["feeds"] = []
        self.scope["native_delegations"] = {"adp.usage": "usage-grant"}
        def controller(consumer=refresh_scope):
            return source_router(self.authority, self.evidence, enabled=lambda: True,
                                 interval_seconds=lambda: 600, selection=lambda: self.scope,
                                 clock=lambda: self.now, opener=lambda *_: None,
                                 service_gateway=self.gateway,
                                 native_admission_url="https://insights.invalid",
                                 native_consumer=consumer)

        def lose_acknowledgement(page, **kwargs):
            publish_usage_page(page, **kwargs)
            raise RuntimeError("controller lost upload acknowledgement")

        def interrupted(*arguments, **kwargs):
            return refresh_scope(*arguments, **kwargs, usage_publisher=lose_acknowledgement)

        with self.assertRaisesRegex(RuntimeError, "lost upload acknowledgement"):
            controller(interrupted).run_service_tick("cell-a")
        checkpoint = next(Path(self.directory.name).rglob("cursor.json"))
        pending = checkpoint.read_bytes()
        self.assertIn("pending", json.loads(pending))
        admitted = self.events("product-a")["items"]
        self.assertEqual(len(admitted), 1)
        self.now += timedelta(minutes=10)
        self.scopes = []
        denied = controller().run_service_tick("cell-a")
        self.assertEqual(denied["feeds"], [])
        self.assertEqual(checkpoint.read_bytes(), pending)
        self.scopes = [self.scope]
        with patch.object(ServiceAdmissionClient, "put", side_effect=AssertionError("replay uploaded bytes")):
            replay = controller().run_service_tick("cell-a")
        self.assertEqual(replay["feeds"][0]["state"], "admitted")
        self.assertEqual(json.loads(checkpoint.read_text()), {"cursor": None})
        self.assertEqual(self.events("product-a")["items"], admitted)

    def test_ci_03_03(self):
        selected = self.scope["native_delegations"]
        self.scope["native_delegations"] = {}
        self.assertEqual(self.tick().status_code, 200)
        self.assertFalse(self.published)
        self.assertEqual(self.reads, [])
        self.scope["native_delegations"] = selected
        self.revoked.add(("product-a", "adp.delivery"))
        self.revoked.add(("product-a", "adp.usage"))
        self.assertEqual([entry["state"] for entry in self.tick().json()["feeds"][-2:]], ["skipped", "skipped"])
        self.assertFalse(self.published)
        self.revoked.clear()
        other = {**self.scope, "product_id": "product-b", "native_delegations": {
            "adp.delivery": "delivery-grant-b", "adp.usage": "usage-grant-b"}}
        self.scopes.append(other)
        self.foreign = True
        response = self.tick()
        self.assertEqual(response.status_code, 200, response.text)
        self.assertIn({"source": "adp.delivery", "state": "deferred", "reason": "invalid_source_page"},
                      response.json()["feeds"])
        self.assertTrue(any(record.get("product_id") == "product-b" for record in self.published.values()))
        self.assertFalse(any(record.get("product_id") == "product-a" for record in self.published.values()))
        self.assertEqual(self.events("product-a")["items"], [])
        self.assertTrue(self.events("product-b")["items"])
        self.foreign = False
        for stream in (None, "tenant-reconciliation"):
            with self.subTest(stream=stream):
                self.stream = stream
                self.published.clear()
                self.tick()
                self.assertFalse(any(record.get("product_id") == "product-a" and record["record_type"].startswith("native_")
                                     for record in self.published.values()))
                self.assertEqual({event["event_type"] for event in self.events("product-a")["items"]}, {"usage_line"})
                for source, delegation in self.scope["native_delegations"].items():
                    namespace = digest(encoded(["tenant-a", "project-a", "product-a", "1", source, delegation]))
                    if source == "adp.delivery":
                        scoped = LineageS3(self.storage, "fixture-bucket", "fixture-key")
                        scoped.cursor_scope = namespace
                        self.assertEqual(scoped.checkpoint("tenant-a", "project-a"), (None, None))
                    else:
                        key = f"lineage/v1/tenant=tenant-a/project=project-a/usage/source=adp.usage/scope={namespace}/cursor.json"
                        self.assertIsNotNone(self.evidence._read(key))

    def events(self, product):
        reader = EventReader(self.evidence, lambda source, scope: True, "fixture-secret")
        return reader.read(tenant_id="tenant-a", project_id="project-a", product_id=product,
                           viewer_id="fixture-user", start="2025-12-31T00:00:00Z",
                           end="2026-01-02T00:00:00Z")
