"""A sealed story export reaches mounted admission only under current authority."""

import asyncio
import base64
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path

from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT.parent))
sys.path.insert(0, str(ROOT / "emitter"))
sys.path.insert(0, str(ROOT / "worker"))
sys.path.insert(0, str(ROOT / "tests"))

class StoryPublicationTest(unittest.TestCase):
    def test_publication_authority_uses_only_the_exact_private_gateway(self):
        from story_runtime import story_router
        from pipeline_runtime import pipeline_router

        for router in (lambda url: story_router(url, None, enabled=lambda: True),
                       lambda url: pipeline_router(url, None, "example-bucket")):
            router("http://bedrockgateway.adp-gateway.svc.cluster.local")
            for url in ("http://gateway.example", "http://127.0.0.1",
                        "http://bedrockgateway.adp-gateway.svc.cluster.local.evil",
                        "http://bedrockgateway.adp-gateway.svc.cluster.local:8080",
                        "http://user@bedrockgateway.adp-gateway.svc.cluster.local"):
                with self.assertRaises(ValueError):
                    router(url)

    def setUp(self):
        from s3_admission import S3Admission
        from story_runtime import story_router
        from test_admission_contract import AdmissionS3
        from test_story_history import TIME, native

        self.time = TIME
        self.native = native
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.store = AdmissionS3(self.directory.name)
        self.sink = S3Admission(self.store, "example-bucket", "example-key")
        self.source = {"CellID": "cell-a", "TenantID": "tenant-a", "ProjectID": "project-a",
                       "Tool": "github", "ConnectionID": "source-a", "Scope": "42"}
        self.scope = {"tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
                      "consumer": "registered-worker", "cell_id": "cell-a", "story_history": True,
                      "source_keys": [json.dumps(self.source, separators=(",", ":"))],
                      "window": {"end": self.time},
                      "receipt": {"batch_id": "01010101-0101-0101-0101-010101010101",
                                  "content_digest": "a" * 64, "items": 1}}
        self.scope["source_bindings"] = {self.scope["source_keys"][0]: {"id": "binding-a", "generation": 1, "revision": 1}}
        self.active = True
        self.reads = 0
        self.calls = 0

        def gateway(request, timeout):
            self.calls += 1
            if not self.active or request.get_header("Authorization") != "Bearer " + "t" * 43:
                raise ValueError("revoked")
            return io.BytesIO(json.dumps(self.scope).encode())

        self.app = FastAPI()
        self.app.include_router(story_router("https://gateway.example", self.sink, enabled=lambda: True, opener=gateway))

    def body(self):
        decoded = self.native("story_issue", 100)
        raw = base64.b64decode(decoded["Raw"])
        normalized = json.dumps(decoded, separators=(",", ":")).encode()
        reference = {"tenant_id": "tenant-a", "project_id": "project-a", "source_connection_id": "source-a",
                     "record_type": "story_issue", "record_id": "100", "record_revision": self.time}
        observation = {"source_native_key": {**self.source, "Kind": "story_issue", "NativeID": "100"},
                       "source_ref": reference, "subject_ref": reference, "source_revision": self.time,
                       "source_snapshot": {"batch_id": self.scope["receipt"]["batch_id"], "generation": 1,
                                           "manifest_sha256": "a" * 64, "item_sha256": "b" * 64},
                       "native_bytes": base64.b64encode(raw).decode(), "native_sha256": hashlib.sha256(raw).hexdigest(),
                       "normalized_bytes": base64.b64encode(normalized).decode(),
                       "normalized_sha256": hashlib.sha256(normalized).hexdigest(),
                       "field_map_version": "story-history/1", "source_policy_version": "policy-a",
                       "raw_data_origin": {"RawDataId": 1}}
        page = {"page": {"batch_id": self.scope["receipt"]["batch_id"], "manifest_sha256": "a" * 64,
                         "complete": True, "items": [{"item_sha256": "b" * 64, "observation": observation}]},
                "policies": [{"item_sha256": "b" * 64, "descriptor_sha256": "c" * 64}]}
        return {"generation": 1, "pages": [page]}

    def test_feed_qualified_story_source_preserves_readback_scope(self):
        from story_runtime import _selected, _records

        qualified = {**self.source, "FeedMode": "repository.story_history.v1", "BindingGeneration": 1}
        key = json.dumps(qualified, separators=(",", ":"))
        self.scope["source_keys"] = [key]
        self.scope["source_bindings"] = {key: {"id": "binding-a", "generation": 1, "revision": 1}}
        sources = _selected(self.scope, "tenant-a")
        assert len(_records(self.body()["pages"], self.scope, sources, 1)) == 1
        qualified["BindingGeneration"] = 2
        self.scope["source_keys"] = [json.dumps(qualified, separators=(",", ":"))]
        with self.assertRaises(PermissionError):
            _selected(self.scope, "tenant-a")

    def publish(self, body, token="t" * 43, tenant_id="tenant-a"):
        async def call():
            async with AsyncClient(transport=ASGITransport(app=self.app), base_url="http://test") as client:
                return await client.post("/internal/v1/stories/publish", params={"tenant_id": tenant_id, "job_id": "job-a"},
                                         headers={"Authorization": "Bearer " + token}, json=body)
        return asyncio.run(call())

    def next_window(self):
        self.scope["window"]["end"] = "2026-11-22T14:03:00Z"
        self.scope["receipt"]["batch_id"] = "02020202-0202-0202-0202-020202020202"
        self.scope["receipt"]["content_digest"] = "f" * 64
        body = self.body()
        page = body["pages"][0]["page"]
        page["batch_id"] = self.scope["receipt"]["batch_id"]
        page["manifest_sha256"] = self.scope["receipt"]["content_digest"]
        snapshot = page["items"][0]["observation"]["source_snapshot"]
        snapshot["batch_id"] = page["batch_id"]
        snapshot["manifest_sha256"] = page["manifest_sha256"]
        return body

    def test_same_revision_across_windows_retains_original_observation(self):
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        replay = self.publish(self.next_window())
        self.assertEqual(replay.status_code, 200, replay.text)
        manifests = list(Path(self.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text())
        record = json.loads(self.store.get_object(Key=manifest["objects"][0]["key"])["Body"].read())
        self.assertEqual(record["ingested_at"], self.time)
        self.assertEqual(manifest["receipt"]["state"], "admitted")

        changed = self.next_window()
        observation = changed["pages"][0]["page"]["items"][0]["observation"]
        decoded = json.loads(base64.b64decode(observation["normalized_bytes"]))
        decoded["Title"] = "Changed text at same revision"
        data = json.dumps(decoded, separators=(",", ":")).encode()
        observation["normalized_bytes"] = base64.b64encode(data).decode()
        observation["normalized_sha256"] = hashlib.sha256(data).hexdigest()
        conflict = self.publish(changed)
        self.assertEqual(conflict.status_code, 409, conflict.text)
        self.assertEqual(len(list(Path(self.directory.name).rglob("uploads/manifests/*.json"))), 1)

    def test_cleanup_denial_preserves_durable_admission_and_replay(self):
        from botocore.exceptions import ClientError

        def denied(**kwargs):
            raise ClientError({"Error": {"Code": "AccessDenied"}}, "DeleteObject")

        self.store.delete_object = denied
        with self.assertLogs("upload_sessions", level="WARNING") as logs:
            first = self.publish(self.body())
            replay = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(len(list(Path(self.directory.name).rglob("uploads/manifests/*.json"))), 1)
        self.assertTrue(all("admitted_staging_cleanup_deferred: AccessDenied" in entry for entry in logs.output))

    def test_pending_prior_revision_is_not_claimed_as_admitted(self):
        original_upload = self.sink.upload_object

        def lost_upload(session, index, data):
            raise RuntimeError("upload interrupted")

        self.sink.upload_object = lost_upload
        with self.assertRaisesRegex(RuntimeError, "upload interrupted"):
            self.publish(self.body())
        self.sink.upload_object = original_upload
        pending = self.publish(self.next_window())
        self.assertEqual(pending.status_code, 409, pending.text)
        self.assertEqual(list(Path(self.directory.name).rglob("uploads/manifests/*.json")), [])

    def test_incomplete_page_does_not_create_a_session(self):
        body = self.body()
        page = body["pages"][0]["page"]
        page["complete"] = False
        page["next_cursor"] = page["items"][-1]["item_sha256"]
        response = self.publish(body)
        self.assertEqual(response.status_code, 422, response.text)
        self.assertEqual(list(Path(self.directory.name).rglob("uploads/sessions/*.json")), [])
        self.assertEqual(list(Path(self.directory.name).rglob("uploads/manifests/*.json")), [])

    def test_observation_only_event_replays_with_original_event_time(self):
        body = self.body()
        observation = body["pages"][0]["page"]["items"][0]["observation"]
        decoded = json.loads(base64.b64decode(observation["normalized_bytes"]))
        decoded["Created"] = None
        decoded["Updated"] = None
        decoded["Revision"] = self.time
        decoded["Story"]["RevisionKind"] = "observation"
        data = json.dumps(decoded, separators=(",", ":")).encode()
        observation["normalized_bytes"] = base64.b64encode(data).decode()
        observation["normalized_sha256"] = hashlib.sha256(data).hexdigest()
        first = self.publish(body)
        self.assertEqual(first.status_code, 200, first.text)
        replay = self.next_window()
        replay["pages"][0]["page"]["items"][0]["observation"].update(
            normalized_bytes=observation["normalized_bytes"], normalized_sha256=observation["normalized_sha256"])
        second = self.publish(replay)
        self.assertEqual(second.status_code, 200, second.text)
        manifests = list(Path(self.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 1)
        record = json.loads(self.store.get_object(Key=json.loads(manifests[0].read_text())["objects"][0]["key"])["Body"].read())
        self.assertEqual((record["event_time"], record["ingested_at"]), (self.time, self.time))

    def test_sealed_story_admits_once_with_receipt_readback(self):
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        second = self.publish(self.body())
        self.assertEqual(second.status_code, 200, second.text)
        self.assertEqual(first.json(), second.json())
        manifests = list(Path(self.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 1)
        manifest = json.loads(manifests[0].read_text())
        self.assertEqual(manifest["receipt"]["state"], "admitted")
        self.assertEqual(manifest["sources"], ["source-a"])
        content = self.store.get_object(Key=manifest["objects"][0]["key"])["Body"].read()
        record = json.loads(content)
        self.assertEqual(record["native_id"], "100")
        self.assertEqual(record["historical_membership"], "unknown")
        self.assertEqual(record["gaps"], ["earlier_body_unavailable"])
        self.assertGreater(self.calls, 3)

    def test_foreign_and_revoked_export_has_no_admission_effect(self):
        body = self.body()
        body["pages"][0]["page"]["items"][0]["observation"]["source_native_key"]["ProjectID"] = "project-b"
        denied = self.publish(body)
        self.assertEqual(denied.status_code, 422, denied.text)
        self.active = False
        revoked = self.publish(self.body())
        self.assertEqual(revoked.status_code, 403, revoked.text)
        self.assertEqual(list(Path(self.directory.name).rglob("uploads/manifests/*.json")), [])

    def two_selected_repositories(self):
        other = {**self.source, "Scope": "43"}
        other_key = json.dumps(other, separators=(",", ":"))
        self.scope["source_keys"].append(other_key)
        self.scope["source_bindings"][other_key] = {"id": "binding-b", "generation": 1, "revision": 1}
        self.scope["receipt"]["items"] = 2
        body = self.body()
        second = json.loads(json.dumps(body["pages"][0]["page"]["items"][0]))
        observation = second["observation"]
        observation["source_native_key"] = {**other, "Kind": "story_issue", "NativeID": "100"}
        decoded = self.native("story_issue", 100)
        decoded["Story"]["SourceID"] = "43"
        normalized = json.dumps(decoded, separators=(",", ":")).encode()
        observation["normalized_bytes"] = base64.b64encode(normalized).decode()
        observation["normalized_sha256"] = hashlib.sha256(normalized).hexdigest()
        observation["raw_data_origin"] = {"RawDataId": 2}
        second["item_sha256"] = observation["source_snapshot"]["item_sha256"] = "d" * 64
        body["pages"][0]["page"]["items"].append(second)
        body["pages"][0]["policies"].append({"item_sha256": "d" * 64, "descriptor_sha256": "e" * 64})
        return body

    def test_selected_repositories_sharing_connection_keep_distinct_history(self):
        response = self.publish(self.two_selected_repositories())
        self.assertEqual(response.status_code, 200, response.text)
        manifests = list(Path(self.directory.name).rglob("uploads/manifests/*.json"))
        self.assertEqual(len(manifests), 2)
        records = [json.loads(self.store.get_object(Key=json.loads(path.read_text())["objects"][0]["key"])["Body"].read())
                   for path in manifests]
        self.assertEqual({record["source_scope"] for record in records}, {"42", "43"})
        self.assertEqual({record["native_id"] for record in records}, {"100"})
        self.assertEqual(len({record["record_id"] for record in records}), 2)

    def test_independent_story_admissions_overlap_and_replay_the_same_receipt(self):
        from threading import Barrier
        body = self.two_selected_repositories()
        original = self.sink.upload_object
        barrier = Barrier(2, timeout=2)

        def together(session, index, data):
            barrier.wait()
            return original(session, index, data)

        self.sink.upload_object = together
        first = self.publish(body)
        self.assertEqual(first.status_code, 200, first.text)
        self.sink.upload_object = original
        replay = self.publish(body)
        self.assertEqual(replay.status_code, 200, replay.text)
        self.assertEqual(replay.json(), first.json())
        self.assertEqual(len(list(Path(self.directory.name).rglob("uploads/manifests/*.json"))), 2)

    def test_colliding_repository_identity_cannot_cross_selected_scope(self):
        body = self.two_selected_repositories()
        second = body["pages"][0]["page"]["items"][1]["observation"]
        second["source_native_key"]["Scope"] = "44"
        denied = self.publish(body)
        self.assertEqual(denied.status_code, 422, denied.text)
        self.assertEqual(list(Path(self.directory.name).rglob("uploads/manifests/*.json")), [])

    def test_changed_bytes_at_same_native_revision_conflict_without_overwrite(self):
        first = self.publish(self.body())
        self.assertEqual(first.status_code, 200, first.text)
        changed = self.body()
        observation = changed["pages"][0]["page"]["items"][0]["observation"]
        decoded = json.loads(base64.b64decode(observation["normalized_bytes"]))
        decoded["Title"] = "Conflicting text"
        data = json.dumps(decoded, separators=(",", ":")).encode()
        observation["normalized_bytes"] = base64.b64encode(data).decode()
        observation["normalized_sha256"] = hashlib.sha256(data).hexdigest()
        denied = self.publish(changed)
        self.assertEqual(denied.status_code, 409, denied.text)
        self.assertEqual(len(list(Path(self.directory.name).rglob("uploads/manifests/*.json"))), 1)


if __name__ == "__main__":
    unittest.main()
