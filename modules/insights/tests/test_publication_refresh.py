"""Committed admission discovery and publication recovery fixtures."""

import io
import json
import sys
import unittest
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import patch

import pyarrow.parquet as parquet
from fastapi import FastAPI
from fastapi.testclient import TestClient

import test_admission_contract as admission_contract
from test_admission_contract import AdmissionS3, BASE, PROJECT, PRODUCT, SOURCE, TENANT, declaration, records

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))
sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "worker"))
from dataset_runtime import dataset_router
from insights.datasets import catalog, publisher, story_trace
from publication_refresh import refresh

S3Admission = admission_contract.S3Admission


class IndexedStorage(AdmissionS3):
    def list_objects_v2(self, *, Prefix, MaxKeys, ContinuationToken=None, **kwargs):
        keys = sorted(str(path.relative_to(self.directory)) for path in self.directory.rglob("*.json")
                      if str(path.relative_to(self.directory)).startswith(Prefix))
        start = int(ContinuationToken) if ContinuationToken else 0
        result = {"Contents": [{"Key": key} for key in keys[start:start + MaxKeys]]}
        if start + MaxKeys < len(keys):
            result["NextContinuationToken"] = str(start + MaxKeys)
        return result


class CommittedIndexTest(unittest.TestCase):
    def setUp(self):
        self.fixture = admission_contract.AdmissionContractTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        clock = patch.object(admission_contract.upload_sessions, "datetime", wraps=datetime)
        self.clock = clock.start()
        self.addCleanup(clock.stop)
        self.clock.now.return_value = datetime(2026, 11, 24, tzinfo=UTC)
        self.sink = S3Admission(IndexedStorage(self.fixture.directory.name), "example-bucket", "example-key")
        self.authority = PublicationAuthority()
        app = FastAPI()
        app.include_router(dataset_router(self.authority, self.sink, enabled=lambda: True))
        self.worker = TestClient(app)

    def start(self, record_id, run_id, *, revision=None):
        self.clock.now.return_value += timedelta(seconds=1)
        record = json.loads(records(record_id))
        if revision is not None:
            record["record_revision"] = f"record-{revision}"
        record["event_time"] = "2026-10-01T00:00:00Z" if run_id == "run-first" else "2026-10-02T00:00:00Z"
        record["ingested_at"] = "2026-10-03T00:00:00Z"
        content = json.dumps(record).encode() + b"\n"
        payload = {**declaration(content), "idempotency_key": run_id}
        if revision is not None:
            payload["source_revision"] = f"source-{revision}"
        session = self.fixture.start(content, payload=payload)
        self.assertEqual(session.status_code, 201, session.text)
        self.fixture.uploaded(session, content)
        return session.json()["session_id"]

    def finalize(self, admission_id):
        return self.fixture.request("POST", BASE + f"/upload-sessions/{admission_id}/finalize")

    def publish(self, admission_ids, generation):
        return self.worker.post("/internal/v2/datasets/publish", json={
            "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
            "admission_ids": admission_ids, "generation": generation, "include_history": True,
        }, headers={"Authorization": "Bearer fixture-token"})

    def wake(self):
        return self.worker.post("/internal/v2/datasets/refresh", json={
            "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
        }, headers={"Authorization": "Bearer fixture-token"})

    def restart_worker(self):
        self.sink = S3Admission(IndexedStorage(self.fixture.directory.name), "example-bucket", "example-key")
        app = FastAPI()
        app.include_router(dataset_router(self.authority, self.sink, enabled=lambda: True))
        self.worker = TestClient(app)

    def pointer(self):
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
        return publisher.document(self.sink.client, self.sink.bucket, base + "published.json")[0]

    def seed_update(self):
        first = self.start("shared", "run-first")
        self.assertEqual(self.finalize(first).status_code, 201)
        initial = self.publish([first], 1)
        self.assertEqual(initial.status_code, 200, initial.text)
        second = self.start("shared", "run-second")
        self.assertEqual(self.finalize(second).status_code, 201)
        return first, second, initial.json()

    def assert_complete_update(self, first, second, initial, *, generation=2):
        visible = self.pointer()
        self.assertEqual(visible["generation"], generation)
        self.assertEqual(self.wake().json(), visible)
        manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                               TENANT, PROJECT, PRODUCT, visible["dataset_version"])
        self.assertEqual([item["admission_id"] for item in manifest["inputs"]], [first, second])
        self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (1, 2))
        old = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                          TENANT, PROJECT, PRODUCT, initial["dataset_version"])
        self.assertEqual((old["row_count"], old["history"]["row_count"]), (1, 1))
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
        history = parquet.read_table(io.BytesIO(self.sink.client.get_object(
            Bucket=self.sink.bucket, Key=base + f"versions/{visible['dataset_version']}/history.parquet")
            ["Body"].read())).to_pylist()
        self.assertEqual([row["admission_id"] for row in history], [first, second])

    def repair(self, limit=100):
        cursor = None
        for _ in range(20):
            cursor = self.sink.repair_committed_index(TENANT, PROJECT, PRODUCT, cursor=cursor, limit=limit)
            if cursor is None:
                return
        self.fail("repair did not finish within bounded pages")

    def test_refresh_repairs_backlog_across_restarts_without_blocking_new_data(self):
        lost = []
        with patch.object(S3Admission, "_index_committed_upload", side_effect=RuntimeError("index lost")):
            for index in range(11):
                admission_id = self.start(f"lost-{index}", f"lost-run-{index}")
                self.assertEqual(self.finalize(admission_id).status_code, 500)
                lost.append(admission_id)
        fresh = self.start("fresh", "fresh-run")
        self.assertEqual(self.finalize(fresh).status_code, 201)
        first = self.wake()
        self.assertEqual(first.status_code, 200, first.text)
        manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                               TENANT, PROJECT, PRODUCT, first.json()["dataset_version"])
        initial = {item["admission_id"] for item in manifest["inputs"]}
        self.assertIn(fresh, initial)
        self.assertLess(len(initial), 12)
        for _ in range(4):
            self.restart_worker()
            second = self.wake()
            self.assertEqual(second.status_code, 200, second.text)
            manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                                   TENANT, PROJECT, PRODUCT, second.json()["dataset_version"])
            if {item["admission_id"] for item in manifest["inputs"]} == {fresh, *lost}:
                break
        else:
            self.fail("checkpointed repair did not recover the backlog")

    def test_ci_10_02_uncommitted_and_lost_index_write_repair(self):
        admission_id = self.start("first", "run-first")
        self.repair()
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT), ([], None))
        with patch.object(S3Admission, "_index_committed_upload", side_effect=RuntimeError("index lost")):
            self.assertEqual(self.finalize(admission_id).status_code, 500)
        self.assertIsNotNone(self.sink.upload_manifest(TENANT, PROJECT, admission_id))
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT), ([], None))
        self.repair(limit=1)
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT), ([admission_id], None))
        self.assertEqual(self.finalize(admission_id).status_code, 200)
        self.repair()
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT), ([admission_id], None))
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, "other-product"), ([], None))

    def test_ci_10_02_indexed_replay_and_bounded_pages(self):
        first = self.start("first", "run-first")
        self.assertEqual(self.finalize(first).status_code, 201)
        second = self.start("second", "run-second")
        original = S3Admission.commit_upload

        def committed_then_lost(sink, session, manifest):
            original(sink, session, manifest)
            raise RuntimeError("ack lost")

        with patch.object(S3Admission, "commit_upload", committed_then_lost):
            self.assertEqual(self.finalize(second).status_code, 500)
        self.repair(limit=1)
        first_page, cursor = self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT, limit=1)
        second_page, last = self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT,
                                                                cursor=cursor, limit=1)
        self.assertEqual((set(first_page + second_page), last), ({first, second}, None))
        self.assertEqual(self.finalize(second).status_code, 200)
        from threading import Barrier
        barrier = Barrier(2, timeout=2)
        original_read = self.sink._read

        def simultaneous_index_read(key):
            if f"/pending/product={PRODUCT}/" in key:
                barrier.wait()
            return original_read(key)

        with patch.object(self.sink, "_read", side_effect=simultaneous_index_read):
            combined, cursor = self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT)
        self.assertEqual((combined, cursor), (first_page + second_page, None))
        index_file = next(Path(self.fixture.directory.name).rglob(f"pending/product={PRODUCT}/{first}.json"))
        record = json.loads(index_file.read_text())
        record["manifest_sha256"] = "0" * 64
        index_file.write_text(json.dumps(record))
        with self.assertRaisesRegex(ValueError, "index does not match manifest"):
            self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT)

    def test_ci_10_02_admitted_state_repairs_before_manifest_write(self):
        admission_id = self.start("first", "run-first")
        original = S3Admission._put

        def lose_manifest(sink, key, data, **condition):
            if "/uploads/manifests/" in key:
                raise RuntimeError("manifest write lost")
            return original(sink, key, data, **condition)

        with patch.object(S3Admission, "_put", lose_manifest):
            self.assertEqual(self.finalize(admission_id).status_code, 500)
        prefix = self.sink._upload_prefix(TENANT, PROJECT)
        self.assertIsNone(self.sink._read(prefix + f"manifests/{admission_id}.json"))
        self.assertEqual(self.sink.upload_manifest(TENANT, PROJECT, admission_id)[0]["receipt"]["state"],
                         "admitted")
        self.repair(limit=1)
        self.assertEqual(self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT), ([admission_id], None))
        self.assertEqual(self.finalize(admission_id).status_code, 200)

    def test_ci_10_01_wake_publishes_every_page_and_preserves_history(self):
        first = self.start("shared", "run-first")
        self.assertEqual(self.finalize(first).status_code, 201)
        initial = self.publish([first], 1)
        self.assertEqual(initial.status_code, 200, initial.text)
        added = []
        for index in range(100):
            admission_id = self.start("shared" if index == 0 else f"new-{index}", f"run-{index}")
            self.assertEqual(self.finalize(admission_id).status_code, 201)
            added.append(admission_id)
        refreshed = self.wake()
        self.assertEqual(refreshed.status_code, 200, refreshed.text)
        self.assertEqual(refreshed.json()["generation"], 2)
        self.assertEqual(self.wake().json(), refreshed.json())
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
        pointer, _ = publisher.document(self.sink.client, self.sink.bucket, base + "published.json")
        self.assertEqual(pointer, refreshed.json())
        version = refreshed.json()["dataset_version"]
        manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                               TENANT, PROJECT, PRODUCT, version)
        self.assertEqual(set(item["admission_id"] for item in manifest["inputs"]), {first, *added})
        self.assertEqual((len(manifest["inputs"]), manifest["row_count"], manifest["history"]["row_count"]),
                         (101, 100, 101))
        history = parquet.read_table(io.BytesIO(self.sink.client.get_object(
            Bucket=self.sink.bucket, Key=base + f"versions/{version}/history.parquet")["Body"].read())).to_pylist()
        latest = parquet.read_table(io.BytesIO(self.sink.client.get_object(
            Bucket=self.sink.bucket, Key=base + f"versions/{version}/evidence.parquet")["Body"].read())).to_pylist()
        self.assertEqual({row["record_id"] for row in latest}, {"shared", *(f"new-{index}" for index in range(1, 100))})
        self.assertEqual(json.loads(next(row["record_json"] for row in latest if row["record_id"] == "shared"))
                         ["event_time"], "2026-10-02T00:00:00Z")
        self.assertEqual(history[0]["admission_id"], first)
        self.assertEqual(history[0]["event_time"], "2026-10-01T00:00:00Z")
        self.assertEqual({row["event_time"] for row in history[1:]}, {"2026-10-02T00:00:00Z"})
        self.assertNotEqual(refreshed.json()["published_at"], history[0]["event_time"])
        self.assertEqual(len({row["admission_id"] for row in history}), 101)
        old = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                                          TENANT, PROJECT, PRODUCT, initial.json()["dataset_version"])
        self.assertEqual((old["generation"], old["history"]["row_count"]), (1, 1))

    def test_ci_10_02_repair_progress_survives_wakes_with_unrelated_terminal_uploads(self):
        indexed = self.start("indexed", "run-first")
        missing = self.start("recovered", "run-second")
        unfinished = self.start("unfinished", "run-unfinished")
        for admission_id in (indexed, missing):
            self.assertEqual(self.finalize(admission_id).status_code, 201)
        prefix = self.sink._upload_prefix(TENANT, PROJECT)
        for suffix in (f"pending/product={PRODUCT}/{missing}.json", f"manifests/{missing}.json"):
            self.sink.client.delete_object(Bucket=self.sink.bucket, Key=prefix + suffix)
        for index in range(210):
            admission_id = f"{index:064x}"
            self.sink._put(prefix + f"sessions/{admission_id}.json", {
                "product_id": "other-product", "session_id": admission_id})
            self.sink._put(prefix + f"states/{admission_id}.json", {"state": "expired"})
        self.sink.set_upload_state(self.sink.upload_session(TENANT, PROJECT, unfinished)[0], "expired")
        checkpoint_key = prefix + f"repair/product={PRODUCT}.json"
        cursors = []
        for wake_number in range(24):
            self.restart_worker()
            with patch.object(self.sink, "repair_committed_index",
                              wraps=self.sink.repair_committed_index) as repair:
                result = refresh(self.sink, tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT,
                                 authorized=lambda manifest: True, clock=lambda: 0)
            self.assertLessEqual(repair.call_count, 2)
            self.assertEqual(result, self.pointer())
            manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
                TENANT, PROJECT, PRODUCT, result["dataset_version"])
            admissions = {item["admission_id"] for item in manifest["inputs"]}
            self.assertNotIn(unfinished, admissions)
            if wake_number == 0:
                self.assertEqual(admissions, {indexed})
            checkpoint = self.sink._read(checkpoint_key)[0]
            cursors.append(checkpoint["cursor"])
            if missing in admissions:
                self.assertEqual(admissions, {indexed, missing})
                self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (2, 2))
                break
        else:
            self.fail("bounded wakes did not recover the committed admission")
        self.assertGreater(len(cursors), 1)
        self.assertNotEqual(cursors[0], cursors[1])
        self.assertIsNone(self.sink._read(prefix + "repair/product=other-product.json"))
        self.assertEqual(self.wake().json(), result)

    def test_ci_10_01_late_finalization_and_discovery_keep_newer_revision_current(self):
        for delayed_discovery in (False, True):
            with self.subTest(delayed_discovery=delayed_discovery):
                older = self.start("shared", f"old-{delayed_discovery}", revision=1)
                newer = self.start("shared", f"new-{delayed_discovery}", revision=2)
                if delayed_discovery:
                    self.assertEqual(self.finalize(older).status_code, 201)
                self.assertEqual(self.finalize(newer).status_code, 201)
                if delayed_discovery:
                    with patch.object(self.sink, "list_committed_admissions", return_value=([newer], None)):
                        self.assertEqual(self.wake().status_code, 200)
                else:
                    self.assertEqual(self.wake().status_code, 200)
                    self.assertEqual(self.finalize(older).status_code, 201)
                response = self.wake()
                self.assertEqual(response.status_code, 200, response.text)
                base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
                version = response.json()["dataset_version"]
                latest = parquet.read_table(io.BytesIO(self.sink.client.get_object(
                    Bucket=self.sink.bucket, Key=base + f"versions/{version}/evidence.parquet")
                    ["Body"].read())).to_pylist()
                history = parquet.read_table(io.BytesIO(self.sink.client.get_object(
                    Bucket=self.sink.bucket, Key=base + f"versions/{version}/history.parquet")
                    ["Body"].read())).to_pylist()
                self.assertEqual(len(latest), 1)
                self.assertEqual((latest[0]["admission_id"], latest[0]["source_revision"]), (newer, "source-2"))
                self.assertEqual(json.loads(latest[0]["record_json"])["record_revision"], "record-2")
                self.assertEqual({row["admission_id"] for row in history} & {older, newer}, {older, newer})
                self.assertEqual(len(history), 4 if delayed_discovery else 2)
                self.assertEqual(self.wake().json(), response.json())

    def test_ci_10_02_lost_repair_checkpoint_replays_without_duplicate_admissions(self):
        admission_id = self.start("recovered", "run-first")
        self.assertEqual(self.finalize(admission_id).status_code, 201)
        prefix = self.sink._upload_prefix(TENANT, PROJECT)
        self.sink.client.delete_object(Bucket=self.sink.bucket,
            Key=prefix + f"pending/product={PRODUCT}/{admission_id}.json")
        original = self.sink._put

        def lose_checkpoint(key, *args, **kwargs):
            if key == prefix + f"repair/product={PRODUCT}.json":
                raise RuntimeError("lost repair checkpoint")
            return original(key, *args, **kwargs)

        with patch.object(self.sink, "_put", side_effect=lose_checkpoint):
            with self.assertRaisesRegex(RuntimeError, "lost repair checkpoint"):
                self.sink.repair_pending_admissions(TENANT, PROJECT, PRODUCT)
        self.restart_worker()
        self.assertEqual(self.wake().status_code, 200)
        manifest = publisher.verified_manifest(self.sink.client, self.sink.bucket, self.sink,
            TENANT, PROJECT, PRODUCT, self.pointer()["dataset_version"])
        self.assertEqual([item["admission_id"] for item in manifest["inputs"]], [admission_id])
        self.assertEqual((manifest["row_count"], manifest["history"]["row_count"]), (1, 1))

    def test_ci_10_02_late_repair_checkpoint_cannot_rewind_progress(self):
        first = self.start("first", "run-first")
        second = self.start("second", "run-second")
        for admission_id in (first, second):
            self.assertEqual(self.finalize(admission_id).status_code, 201)
        original = self.sink.repair_committed_index
        checkpoint_key = self.sink._upload_prefix(TENANT, PROJECT) + f"repair/product={PRODUCT}.json"
        winner = []

        def advance_competitor(*args, **kwargs):
            cursor = original(*args, **kwargs)
            with patch.object(self.sink, "repair_committed_index", side_effect=original):
                self.sink.repair_pending_admissions(TENANT, PROJECT, PRODUCT, limit=1)
                self.sink.repair_pending_admissions(TENANT, PROJECT, PRODUCT, limit=1)
            winner.append(self.sink._read(checkpoint_key))
            return cursor

        with patch.object(self.sink, "repair_committed_index", side_effect=advance_competitor):
            self.sink.repair_pending_admissions(TENANT, PROJECT, PRODUCT, limit=1)
        self.assertEqual(self.sink._read(checkpoint_key), winner[0])
        self.assertEqual(winner[0][0], {"generation": 2, "cursor": {"phase": "states", "token": None}})

    def test_ci_10_03_scope_denied_before_any_storage_access(self):
        for populated in (False, True):
            with self.subTest(populated=populated):
                if populated:
                    admission_id = self.start("private", "run-private")
                    self.assertEqual(self.finalize(admission_id).status_code, 201)
                self.authority.allowed = False
                with patch.object(self.sink.client, "get_object", wraps=self.sink.client.get_object) as read, \
                        patch.object(self.sink.client, "put_object", wraps=self.sink.client.put_object) as write, \
                        patch.object(self.sink.client, "list_objects_v2",
                                     wraps=self.sink.client.list_objects_v2) as listing:
                    response = self.wake()
                self.assertEqual(response.status_code, 403)
                self.assertEqual(response.json(), {"detail": "access_denied"})
                read.assert_not_called()
                write.assert_not_called()
                listing.assert_not_called()

    def test_ci_10_03_scope_access_does_not_replace_source_authority(self):
        admission_id = self.start("private", "run-private")
        self.assertEqual(self.finalize(admission_id).status_code, 201)
        with patch.object(self.authority, "grant", side_effect=lambda *args: args[-1] == "adp.profile"):
            self.assertEqual(self.wake().status_code, 403)
        self.assertIsNone(self.pointer())

    def test_ci_10_02_dataset_write_before_pointer_recovers_on_restart(self):
        first, second, initial = self.seed_update()
        original = publisher.store_dataset

        def stored_then_lost(*args, **kwargs):
            original(*args, **kwargs)
            raise RuntimeError("lost response after dataset write")

        with patch.object(publisher, "store_dataset", stored_then_lost):
            with self.assertRaisesRegex(RuntimeError, "lost response after dataset write"):
                self.wake()
        self.assertEqual(self.pointer(), initial)
        self.restart_worker()
        result = self.wake()
        self.assertEqual(result.status_code, 200, result.text)
        self.assert_complete_update(first, second, initial)

    def test_ci_10_02_pointer_write_before_ack_reconciles_on_restart(self):
        first, second, initial = self.seed_update()
        storage = self.sink.client
        original = storage.put_object

        def pointer_then_lost(**kwargs):
            result = original(**kwargs)
            if kwargs["Key"].endswith("/published.json"):
                raise RuntimeError("lost response after pointer commit")
            return result

        with patch.object(storage, "put_object", pointer_then_lost):
            with self.assertRaisesRegex(RuntimeError, "lost response after pointer commit"):
                self.wake()
        committed = self.pointer()
        self.assertEqual(committed["generation"], 2)
        base = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT)
        pending_key = base + "pending.json"
        self.assertEqual(publisher.document(storage, self.sink.bucket, pending_key)[0]["state"], "pending")
        self.restart_worker()
        self.assertEqual(self.wake().json(), committed)
        self.assertEqual(publisher.document(self.sink.client, self.sink.bucket, pending_key)[0]["state"], "completed")
        self.assert_complete_update(first, second, initial)

    def test_ci_10_03_revoked_source_cannot_publish_or_read_pending_counts(self):
        first = self.start("shared", "run-first")
        self.assertEqual(self.finalize(first).status_code, 201)
        self.authority.allowed = False
        denied = self.wake()
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(first, denied.text)
        self.assertNotIn("row_count", denied.text)
        self.assertIsNone(self.pointer())
        self.authority.allowed = True
        published = self.wake()
        self.assertEqual(published.status_code, 200, published.text)
        self.assertEqual(published.json()["generation"], 1)
        second = self.start("new", "run-second")
        self.assertEqual(self.finalize(second).status_code, 201)
        original = self.sink.client.put_object

        def stop_before_commit(**kwargs):
            if kwargs["Key"].endswith("/published.json"):
                raise RuntimeError("before pointer commit")
            return original(**kwargs)

        with patch.object(self.sink.client, "put_object", stop_before_commit):
            with self.assertRaisesRegex(RuntimeError, "before pointer commit"):
                self.wake()
        self.authority.allowed = False
        self.restart_worker()
        denied = self.wake()
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(second, denied.text)
        self.assertNotIn("row_count", denied.text)
        self.assertEqual(self.pointer(), published.json())
        self.assertEqual(publisher.document(self.sink.client, self.sink.bucket,
            publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + "pending.json")[0]["state"], "pending")
        self.authority.allowed = True
        self.assertEqual(self.wake().status_code, 200)
        self.assertEqual(self.pointer()["generation"], 2)

    def test_ci_10_03_denied_tenant_and_disabled_consumer_release_no_records(self):
        admission_id = self.start("shared", "run-first")
        self.assertEqual(self.finalize(admission_id).status_code, 201)
        payload = {"tenant_id": "other-tenant", "project_id": PROJECT, "product_id": PRODUCT}
        denied = self.worker.post("/internal/v2/datasets/refresh", json=payload,
                                  headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(denied.status_code, 403)
        self.assertNotIn(admission_id, denied.text)
        disabled = FastAPI()
        disabled.include_router(dataset_router(self.authority, self.sink, enabled=lambda: False))
        response = TestClient(disabled).post("/internal/v2/datasets/refresh", json={
            "tenant_id": TENANT, "project_id": PROJECT, "product_id": PRODUCT,
        }, headers={"Authorization": "Bearer fixture-token"})
        self.assertEqual(response.status_code, 403)
        self.assertIsNone(self.pointer())

    def test_ci_10_03_competing_generation_wins_then_pending_work_recovers(self):
        first, second, initial = self.seed_update()
        storage = self.sink.client
        original = storage.put_object
        pointer_key = publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + "published.json"
        competing = []

        def competing_commit(**kwargs):
            if kwargs["Key"] == pointer_key and not competing:
                content, manifest = story_trace.build(storage, self.sink.bucket, self.sink,
                    tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT,
                    admission_ids=[first], generation=2)
                version = publisher.store_dataset(storage, self.sink.bucket, self.sink,
                                                  content=content, manifest=manifest)
                winner = {"schema_version": "dataset-pointer/2.0", "dataset_version": version,
                          "generation": 2, "manifest_sha256": version,
                          "published_at": "2026-10-04T00:00:00Z"}
                original(Bucket=self.sink.bucket, Key=pointer_key, Body=catalog.encoded(winner),
                         ContentType="application/json", IfMatch=kwargs["IfMatch"])
                competing.append(winner)
            return original(**kwargs)

        with patch.object(storage, "put_object", competing_commit):
            first_wake = self.wake()
        self.assertEqual(first_wake.status_code, 200, first_wake.text)
        self.assertEqual(self.pointer(), competing[0])
        self.assertEqual(first_wake.json(), competing[0])
        self.restart_worker()
        result = self.wake()
        self.assertEqual(result.status_code, 200, result.text)
        self.assertEqual(self.pointer()["generation"], 3)
        self.assert_complete_update(first, second, initial, generation=3)
        self.assertEqual(publisher.document(self.sink.client, self.sink.bucket,
            publisher.prefix(self.sink, TENANT, PROJECT, PRODUCT) + "pending.json")[0]["state"], "completed")
        self.assertEqual(self.publish([first], 1).json(), self.pointer())

    def test_ci_10_03_byte_page_and_time_limits_preserve_pointer(self):
        first, second, initial = self.seed_update()
        with patch.object(catalog, "MAX_INPUT_BYTES", 1):
            self.assertEqual(self.wake().status_code, 422)
        self.assertEqual(self.pointer(), initial)
        with patch.object(self.sink, "repair_committed_index", return_value=None), \
                patch.object(catalog, "MAX_ADMISSIONS", 1):
            self.assertEqual(self.wake().status_code, 503)
        self.assertEqual(self.pointer(), initial)
        with self.assertRaisesRegex(ValueError, "page limit"):
            self.sink.list_committed_admissions(TENANT, PROJECT, PRODUCT, limit=101)
        with self.assertRaisesRegex(publisher.CapacityError, "time budget"):
            refresh(self.sink, tenant_id=TENANT, project_id=PROJECT, product_id=PRODUCT,
                    authorized=lambda manifest: True, clock=iter([0, 31]).__next__)
        self.assertEqual(self.pointer(), initial)


class PublicationAuthority:
    allowed = True

    def authenticate(self, authorization):
        if authorization != "Bearer fixture-token":
            raise PermissionError("unauthenticated")
        return "fixture-token", {"org_id": TENANT}

    def grant(self, token, actor, tenant_id, project_id, product_id, source):
        return self.allowed and (tenant_id, project_id, product_id) == (
            TENANT, PROJECT, PRODUCT) and source in (SOURCE, "adp.profile")


if __name__ == "__main__":
    unittest.main()
