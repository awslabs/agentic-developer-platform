"""Versioned history checks using independently read committed admission objects."""

import io
import json
import unittest
from unittest.mock import patch

import pyarrow.parquet as parquet
from fastapi import FastAPI
from fastapi.testclient import TestClient

from modules.insights.datasets import publisher, story_trace


class StoryTraceDatasetTest(unittest.TestCase):
    def setUp(self):
        from modules.insights.tests.test_catalog_contract import CatalogContractTest, record

        self.fixture = CatalogContractTest()
        self.fixture.setUp()
        self.sink = self.fixture.sink
        self.storage = self.fixture.storage
        self.authority = self.fixture.authority
        self.client = self.fixture.client
        self.record = record

    def publish_history(self, admission_ids, generation):
        return self.client.post("/internal/v2/datasets/publish", json={
            "tenant_id": "tenant-a", "project_id": "project-a", "product_id": "product-a",
            "admission_ids": admission_ids, "generation": generation, "include_history": True,
        }, headers={"Authorization": "Bearer fixture-token"})

    def stage_history(self, admission_ids, generation):
        contents, manifest = story_trace.build(
            self.storage, self.sink.bucket, self.sink, tenant_id="tenant-a", project_id="project-a",
            product_id="product-a", admission_ids=admission_ids, generation=generation)
        version = publisher.store_dataset(self.storage, self.sink.bucket, self.sink,
                                          content=contents, manifest=manifest)
        return manifest, version

    def restart_worker(self, *, enabled=True):
        from modules.insights.worker.dataset_runtime import dataset_router

        app = FastAPI()
        app.include_router(dataset_router(self.authority, self.sink, enabled=lambda: enabled))
        self.client = TestClient(app)

    def test_history_reuses_verified_source_bytes_without_a_second_s3_read(self):
        admission = self.sink.admit(1, [self.record("story", 1)], revision="1")
        original = self.storage.get_object
        reads = []
        def counted(**kwargs):
            reads.append(kwargs["Key"])
            return original(**kwargs)
        with patch.object(self.storage, "get_object", side_effect=counted):
            contents, manifest = story_trace.build(self.storage, self.sink.bucket, self.sink,
                tenant_id="tenant-a", project_id="project-a", product_id="product-a",
                admission_ids=[admission], generation=1)
        self.assertEqual(manifest["history"]["row_count"], 1)
        self.assertEqual(len([key for key in reads if "/uploads/objects/" in key]), 1)
        self.assertEqual(parquet.read_table(io.BytesIO(contents["history.parquet"])).num_rows, 1)

    def test_mixed_report_admission_preserves_history_and_sealed_attachment(self):
        from modules.insights.tests.test_admission_contract import (
            AdmissionContractTests, BASE, PROJECT, PRODUCT, SOURCE, TENANT,
            report_declaration, trace_with_report,
        )
        from modules.insights.worker.dataset_runtime import dataset_router

        admission = AdmissionContractTests()
        admission.setUp()
        try:
            report = b'<testsuite tests="2" failures="1"><testcase name="failed"><failure/></testcase></testsuite>'
            trace = trace_with_report(report)
            session = admission.start(trace, report, payload=report_declaration(trace, report))
            self.assertEqual(session.status_code, 201, session.text)
            admission.uploaded(session, trace, report)
            session_id = session.json()["session_id"]
            path = BASE + f"/upload-sessions/{session_id}/finalize"
            self.assertEqual(admission.request("POST", path).status_code, 201)
            self.assertEqual(admission.request("POST", path).status_code, 200)
            sealed = admission.manifest(session_id)[0]
            self.assertEqual(sealed["record_count"], 1)

            class Authority:
                def authenticate(self, authorization):
                    if authorization != "Bearer fixture-token":
                        raise PermissionError("unauthenticated")
                    return "fixture-token", {"org_id": TENANT}

                def grant(self, token, actor, tenant_id, project_id, product_id, source):
                    return (tenant_id, project_id, product_id, source) == (TENANT, PROJECT, PRODUCT, SOURCE)

            worker = FastAPI()
            worker.include_router(dataset_router(Authority(), admission.sink, enabled=lambda: True))
            client = TestClient(worker)

            def publish(generation):
                return client.post("/internal/v2/datasets/publish", json={
                    "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
                    "admission_ids": [session_id], "generation": generation, "include_history": True,
                }, headers={"Authorization": "Bearer fixture-token"})

            published = publish(1)
            self.assertEqual(published.status_code, 200, published.text)
            self.assertEqual(publish(1).json(), published.json())
            version = published.json()["dataset_version"]
            manifest = publisher.verified_manifest(admission.storage, admission.sink.bucket, admission.sink,
                                                   TENANT, PROJECT, PRODUCT, version)
            self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (1, 1))
            source, attachment = manifest["inputs"][0]["objects"]
            self.assertEqual(source["row_count"], 1)
            self.assertEqual(attachment["row_count"], 0)
            self.assertEqual(attachment["report"], sealed["objects"][1]["report"])
            self.assertEqual(attachment["sha256"], sealed["objects"][1]["sha256"])
            base = publisher.prefix(admission.sink, TENANT, PROJECT, PRODUCT)
            body = admission.storage.get_object(Bucket=admission.sink.bucket,
                Key=base + f"versions/{version}/history.parquet")["Body"].read()
            row, = parquet.read_table(io.BytesIO(body)).to_pylist()
            self.assertEqual(json.loads(row["record_json"])["report"], {
                key: attachment["report"][key] for key in ("artifact_id", "version_id", "sha256")})
            self.assertEqual(admission.storage.get_object(Bucket=admission.sink.bucket,
                             Key=attachment["key"])["Body"].read(), report)

            original = admission.storage.get_object

            def tampered(*, Key, **kwargs):
                if Key == attachment["key"]:
                    return {"Body": io.BytesIO(b"altered report")}
                return original(Key=Key, **kwargs)

            with patch.object(admission.storage, "get_object", tampered):
                self.assertEqual(publish(2).status_code, 422)
            pointer, _ = publisher.document(admission.storage, admission.sink.bucket,
                                             base + "published.json")
            self.assertEqual(pointer, published.json())
        finally:
            admission.doCleanups()

    def test_history_preserves_non_string_optional_metadata(self):
        fields = {
            "record_revision": "record_revision", "record_type": "record_type",
            "event_time": "event_time", "ingested_at": "ingested_at",
            "aggregation_time": "aggregated_at", "historical_membership": "historical_membership",
        }
        values = [2, 1.5, True, False, {"status": "unknown"}, ["member", 2], None, "known"]
        expected = ["2", "1.5", "true", "false", '{"status":"unknown"}', '["member",2]', None, "known"]
        records = []
        for index, value in enumerate(values):
            record = self.record(str(index), 1)
            record.update({field: value for field in fields.values()})
            story_trace.catalog.RECORD_SCHEMA.validate(record)
            records.append(record)
        records.append(self.record("missing", 1))
        admission_id = self.sink.admit(1, records, revision="r1")
        latest = self.fixture.publish([admission_id], 1)
        self.assertEqual(latest.status_code, 200, latest.text)
        _, current = self.fixture.read_version(latest.json()["dataset_version"])

        result = self.publish_history([admission_id], 2)
        self.assertEqual(result.status_code, 200, result.text)
        version = result.json()["dataset_version"]
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        pointer, _ = publisher.document(self.storage, self.sink.bucket, base + "published.json")
        self.assertEqual(pointer, result.json())
        manifest, updated_current = self.fixture.read_version(version)
        self.assertEqual(updated_current, current)
        self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (len(records), len(records)))
        body = self.storage.get_object(Bucket=self.sink.bucket,
            Key=base + f"versions/{version}/history.parquet")["Body"].read()
        declaration = next(item for item in manifest["objects"] if item["name"] == "history.parquet")
        self.assertEqual(story_trace.catalog.digest(body), declaration["sha256"])
        history = parquet.read_table(io.BytesIO(body)).to_pylist()
        self.assertEqual([json.loads(row["record_json"]) for row in history], records)
        for index, row in enumerate(history[:-1]):
            with self.subTest(value=values[index]):
                for field in fields:
                    projection = "" if field == "record_type" and not isinstance(values[index], str) else expected[index]
                    self.assertEqual(row[field], projection, field)
        self.assertEqual(history[-1]["record_type"], "")
        self.assertEqual(history[-1]["record_revision"], "r1")
        for field in ("event_time", "ingested_at", "aggregation_time", "historical_membership"):
            self.assertIsNone(history[-1][field])

    def test_history_revision_order(self):
        first = self.sink.admit(1, [self.record("a", 1), self.record("b", 1)], revision="r1")
        later = self.record("a", 2)
        later.update(profile_revision="profile-2", binding={"id": "binding-a", "revision": 2},
                     source_schema_version="source-schema/1", attempt_id="run-2",
                     historical_membership="unknown", event_time="2025-09-01T01:00:00Z")
        second = self.sink.admit(2, [later, self.record("c", 1)], revision="r2")
        contents, manifest = story_trace.build(
            self.storage, self.sink.bucket, self.sink, tenant_id="tenant-a", project_id="project-a",
            product_id="product-a", admission_ids=[first, second], generation=2)
        current = parquet.read_table(io.BytesIO(contents["evidence.parquet"])).to_pylist()
        history = parquet.read_table(io.BytesIO(contents["history.parquet"])).to_pylist()
        self.assertEqual({row["record_id"]: json.loads(row["record_json"])["value"] for row in current},
                         {"a": "a@2", "b": "b@1", "c": "c@1"})
        self.assertEqual([(row["admission_id"], row["source_order"], json.loads(row["record_json"])["value"])
                          for row in history], [(first, 0, "a@1"), (first, 1, "b@1"),
                                               (second, 0, "a@2"), (second, 1, "c@1")])
        self.assertEqual([item["admission_id"] for item in manifest["inputs"]], [first, second])
        self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (3, 4))
        self.assertEqual(manifest["inputs"][1]["provenance"]["profile_revision"], ["profile-2"])
        self.assertEqual(manifest["inputs"][1]["provenance"]["source_schema_version"], ["source-schema/1"])
        self.assertEqual(manifest["inputs"][1]["provenance"]["attempt_id"], ["run-2"])
        self.assertEqual(manifest["inputs"][1]["provenance"]["binding"],
                         ['{"id":"binding-a","revision":2}'])
        self.assertEqual(manifest["inputs"][1]["policy_revision"], "policy-1")
        self.assertEqual(manifest["inputs"][1]["mapping_versions"], ["example-mapping-1"])
        self.assertEqual(manifest["inputs"][1]["source_order"], ["source-a"])
        self.assertEqual(history[2]["historical_membership"], "unknown")
        self.assertEqual(history[2]["event_time"], "2025-09-01T01:00:00Z")
        result = self.publish_history([first, second], 2)
        self.assertEqual(result.status_code, 200, result.text)
        version = result.json()["dataset_version"]
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        pointer, _ = publisher.document(self.storage, self.sink.bucket, base + "published.json")
        self.assertEqual(pointer["dataset_version"], version)
        pinned = publisher.verified_manifest(self.storage, self.sink.bucket, self.sink,
                                             "tenant-a", "project-a", "product-a", version)
        self.assertEqual(pinned, manifest)
        for item in manifest["objects"]:
            body = self.storage.get_object(Bucket=self.sink.bucket,
                                           Key=base + f"versions/{version}/{item['name']}")["Body"].read()
            self.assertEqual(story_trace.catalog.digest(body), item["sha256"])
            self.assertEqual(parquet.read_metadata(io.BytesIO(body)).num_rows, item["row_count"])

    def test_daily_slots_keep_grants_and_evidence_times_separate(self):
        self.fixture.test_case_02()
        self.authority.allowed = True
        observed = self.record("a", 1)
        observed.update(event_time="2025-09-01T01:00:00Z", ingested_at="2026-10-01T00:01:00Z")
        admitted = self.sink.admit(1, [observed], revision="source-r1")
        result = self.publish_history([admitted], 1)
        self.assertEqual(result.status_code, 200, result.text)
        self.assertTrue(result.json()["published_at"].endswith("Z"))
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        history_bytes = self.storage.get_object(Bucket=self.sink.bucket,
            Key=base + f"versions/{result.json()['dataset_version']}/history.parquet")["Body"].read()
        row, = parquet.read_table(io.BytesIO(history_bytes)).to_pylist()
        self.assertEqual((row["event_time"], row["ingested_at"], row["aggregation_time"]),
                         ("2025-09-01T01:00:00Z", "2026-10-01T00:01:00Z", None))
        self.assertNotEqual(result.json()["published_at"], row["ingested_at"])
        self.assertEqual(self.publish_history([admitted], 1).json(), result.json())

    def test_history_recovers_on_both_sides_of_pointer_commit(self):
        first = self.sink.admit(1, [self.record("a", 1)], revision="r1")
        second = self.sink.admit(2, [self.record("a", 2)], revision="r2")
        original = self.publish_history([first], 1).json()
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        pointer_key, pending_key = base + "published.json", base + "pending.json"

        def publish_at_barrier(generation, barrier):
            manifest, version = self.stage_history([first, second], generation)
            def interrupt(key):
                if key == pointer_key:
                    raise RuntimeError(barrier + " pointer")

            if barrier == "before":
                self.storage.before_put = interrupt
            else:
                self.storage.after_put = interrupt
            try:
                with self.assertRaisesRegex(RuntimeError, barrier + " pointer"):
                    publisher.publish(self.storage, self.sink.bucket, self.sink,
                                      manifest=manifest, authorize=lambda value: True)
            finally:
                self.storage.before_put = None
                self.storage.after_put = None
            pending, _ = publisher.document(self.storage, self.sink.bucket, pending_key)
            self.assertEqual((pending["state"], pending["pointer"]["dataset_version"]), ("pending", version))
            return pending["pointer"]

        pending_v2 = publish_at_barrier(2, "before")
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], original)
        self.restart_worker()
        recovered = self.publish_history([first, second], 2)
        self.assertEqual(recovered.status_code, 200, recovered.text)
        self.assertEqual(recovered.json(), pending_v2)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pending_key)[0]["state"], "completed")

        pending_v3 = publish_at_barrier(3, "after")
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], pending_v3)
        writes = self.storage.writes
        self.restart_worker()
        reconciled = self.publish_history([first, second], 3)
        self.assertEqual(reconciled.status_code, 200, reconciled.text)
        self.assertEqual(reconciled.json(), pending_v3)
        self.assertEqual(self.storage.writes, writes + 1)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pending_key)[0]["state"], "completed")
        for pointer in (original, pending_v2, pending_v3):
            pinned = publisher.verified_manifest(self.storage, self.sink.bucket, self.sink,
                                                 "tenant-a", "project-a", "product-a",
                                                 pointer["dataset_version"])
            self.assertEqual(pinned["history"]["row_count"], 1 if pointer == original else 2)

    def test_late_generation_and_damaged_history_cannot_replace_visible_pointer(self):
        first = self.sink.admit(1, [self.record("a", 1)], revision="r1")
        second = self.sink.admit(2, [self.record("a", 2)], revision="r2")
        original = self.publish_history([first], 1).json()
        manifest, version = self.stage_history([first, second], 2)
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        pointer_key = base + "published.json"
        history_key = base + f"versions/{version}/history.parquet"
        history_bytes = self.storage.objects.pop((self.sink.bucket, history_key))
        with self.assertRaisesRegex(RuntimeError, "not found"):
            publisher.publish(self.storage, self.sink.bucket, self.sink,
                              manifest=manifest, authorize=lambda value: True)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], original)
        self.storage.objects[self.sink.bucket, history_key] = history_bytes + b"corrupt"
        with self.assertRaisesRegex(ValueError, "pinned dataset object digest"):
            publisher.publish(self.storage, self.sink.bucket, self.sink,
                              manifest=manifest, authorize=lambda value: True)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], original)
        self.storage.objects[self.sink.bucket, history_key] = history_bytes
        second_key = manifest["inputs"][1]["objects"][0]["key"]
        second_bytes = self.storage.objects[self.sink.bucket, second_key]
        self.storage.objects[self.sink.bucket, second_key] = second_bytes + b"corrupt"
        with self.assertRaisesRegex(ValueError, "pinned input digest"):
            publisher.publish(self.storage, self.sink.bucket, self.sink,
                              manifest=manifest, authorize=lambda value: True)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], original)
        self.storage.objects[self.sink.bucket, second_key] = second_bytes
        promoted = self.publish_history([first, second], 2)
        self.assertEqual((promoted.status_code, promoted.json()["dataset_version"]), (200, version))
        writes = self.storage.writes
        self.assertEqual(self.publish_history([first], 1).json(), promoted.json())
        self.assertEqual(self.storage.writes, writes)
        self.restart_worker(enabled=False)
        self.assertEqual(self.publish_history([first], 1).status_code, 403)
        self.assertEqual(publisher.document(self.storage, self.sink.bucket, pointer_key)[0], promoted.json())
        self.assertEqual(publisher.verified_manifest(self.storage, self.sink.bucket, self.sink,
                         "tenant-a", "project-a", "product-a", original["dataset_version"])["history"]["row_count"], 1)

    def test_denied_source_does_not_advance_pointer_or_expose_history(self):
        first = self.sink.admit(1, [self.record("a", 1)], revision="r1")
        visible = self.publish_history([first], 1)
        self.assertEqual(visible.status_code, 200, visible.text)
        second = self.sink.admit(2, [self.record("b", 1)], revision="r2")
        self.sink.manifests["tenant-a", "project-a", second][0]["sources"] = ["source-b"]
        denied = self.publish_history([first, second], 2)
        self.assertEqual((denied.status_code, denied.json()["detail"]), (403, "access_denied"))
        base = publisher.prefix(self.sink, "tenant-a", "project-a", "product-a")
        pointer, _ = publisher.document(self.storage, self.sink.bucket, base + "published.json")
        self.assertEqual(pointer, visible.json())
        self.assertFalse(any(key.startswith(base + "versions/") and pointer["dataset_version"] not in key
                             for _, key in self.storage.objects))

    def test_history_rejects_admission_count_and_total_input_bytes(self):
        from insights.datasets import catalog as runtime_catalog

        first = self.sink.admit(1, [self.record("a", 1)], revision="r1")
        second = self.sink.admit(2, [self.record("b", 1)], revision="r2")
        self.assertEqual(story_trace.catalog.MAX_INPUT_BYTES, 64 * 1024 * 1024)
        for admission_ids in ([first] * 101, [first, second] * 51):
            with self.subTest(admission_ids=len(admission_ids)):
                response = self.publish_history(admission_ids, 1)
                self.assertEqual(response.status_code, 422)
        first_size = self.sink.manifests["tenant-a", "project-a", first][0]["objects"][0]["size"]
        second_size = self.sink.manifests["tenant-a", "project-a", second][0]["objects"][0]["size"]
        with patch.object(runtime_catalog, "MAX_INPUT_BYTES", first_size + second_size - 1):
            self.assertEqual(self.publish_history([first, second], 1).status_code, 422)
        self.assertFalse(any("datasets/v2/" in key for _, key in self.storage.objects))


if __name__ == "__main__":
    unittest.main()
