"""Independent bounded-paging oracle over real published Parquet bytes."""

import unittest
from unittest.mock import Mock, patch

import hashlib
import json
import os
import pyarrow as arrow

from insights.pipelines import publisher, reader
from test_pipeline_publication import MemoryStorage, SOURCE_KEY, WINDOW, source_page

JENKINS_KEY = SOURCE_KEY.replace('"Tool":"gitlab"', '"Tool":"jenkins"')


class PipelineReaderTest(unittest.TestCase):
    def setUp(self):
        self.storage = MemoryStorage()
        exported = source_page()[0]
        exported["page"]["items"] = []
        exported["policies"] = []
        for native_id in ("9", "7", "8"):
            page = source_page(native_id=native_id)[0]
            exported["page"]["items"].extend(page["page"]["items"])
            exported["policies"].extend(page["policies"])
        data, manifest = publisher.project_batch(
            [exported],
            tenant_id="example-tenant",
            project_id="example-project",
            cell_id="example-cell",
            generation=2,
            window=WINDOW,
            observed_at=WINDOW["end"],
            source_keys=[SOURCE_KEY, JENKINS_KEY],
        )
        publisher.store_projected_batch(
            self.storage, "example-bucket", parquet_bytes=data, manifest=manifest
        )
        publisher.publish_version(
            self.storage, "example-bucket", manifest=manifest, authorize=lambda: True
        )
        self.reader = reader.PipelineReader(
            self.storage, "example-bucket", "test-secret"
        )
        self.request = dict(
            tenant_id="example-tenant",
            viewer_id="example-viewer",
            product_id="example-product",
            project_id="example-project",
            sources=[SOURCE_KEY, JENKINS_KEY],
            start=WINDOW["start"],
            end=WINDOW["end"],
            authorized=lambda: True,
            limit=2,
        )

    def test_paged_pipeline_history(self):
        before = self.storage.writes
        first = self.reader.read(**self.request)
        second = self.reader.read(**self.request, cursor=first["next_cursor"])
        self.assertEqual(
            [item["native_id"] for page in (first, second) for item in page["items"]],
            ["7", "8", "9"],
        )
        self.assertEqual(first["coverage"]["status"], "complete")
        self.assertEqual(first["window"], WINDOW)
        self.assertEqual(
            first["items"][0]["source_ref"]["record_revision"], "source-r2"
        )
        self.assertIsNone(first["items"][0]["started_at"])
        self.assertIsNone(second["next_cursor"])
        self.assertEqual(self.storage.writes, before)

    def test_legacy_pair_with_offset_window_remains_readable(self):
        manifest_key = next(key for key in self.storage.objects if key[1].endswith("manifest.json"))
        data_key = next(key for key in self.storage.objects if key[1].endswith("pipelines.parquet"))
        manifest = json.loads(self.storage.objects[manifest_key])
        manifest["generation"] += 1
        manifest["window"] = {name: value.replace("Z", "+00:00") for name, value in WINDOW.items()}
        publisher.store_projected_batch(self.storage, "example-bucket", parquet_bytes=self.storage.objects[data_key], manifest=manifest)
        publisher.publish_version(self.storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        response = self.reader.read(**self.request)
        self.assertEqual(response["coverage"]["status"], "complete")
        self.assertEqual(response["coverage"]["sources"], sorted(self.request["sources"]))
        self.assertNotIn("source_bindings", response["coverage"])

    def test_disabled_and_missing_dataset_do_not_claim_empty_coverage(self):
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_ENABLED": "false"}):
            with patch.object(self.storage, "get_object", wraps=self.storage.get_object) as fetch:
                with self.assertRaises(reader.ReadError) as disabled:
                    self.reader.read(**self.request)
                self.assertEqual((disabled.exception.status, disabled.exception.code), (503, "feature_disabled"))
                fetch.assert_not_called()
        pointer_key = next(key for key in self.storage.objects if key[1].endswith("published.json"))
        self.storage.objects.pop(pointer_key)
        with self.assertRaises(reader.ReadError) as missing:
            self.reader.read(**self.request)
        self.assertEqual((missing.exception.status, missing.exception.code), (503, "dataset_unavailable"))

    def test_valid_empty_dataset_has_complete_coverage(self):
        storage = MemoryStorage()
        exported = source_page()[0]
        exported["page"]["items"] = []
        exported["policies"] = []
        data, manifest = publisher.project_batch(
            [exported],
            tenant_id="example-tenant",
            project_id="example-project",
            cell_id="example-cell",
            generation=2,
            window=WINDOW,
            observed_at=WINDOW["end"],
            source_keys=[SOURCE_KEY, JENKINS_KEY],
        )
        publisher.store_projected_batch(storage, "example-bucket", parquet_bytes=data, manifest=manifest)
        publisher.publish_version(storage, "example-bucket", manifest=manifest, authorize=lambda: True)
        result = reader.PipelineReader(storage, "example-bucket", "test-secret").read(**self.request)
        self.assertEqual(result["items"], [])
        self.assertEqual(result["coverage"], {"status": "complete", "reasons": [], "sources": sorted(self.request["sources"]), "refresh": None})

    def test_failed_refresh_retains_last_good_rows_and_receipts(self):
        previous = self.reader.read(**self.request)
        pointer_key = next(key for key in self.storage.objects if key[1].endswith("published.json"))
        pointer = json.loads(self.storage.objects[pointer_key])
        pointer["refresh"] = {"state": "failed", "content_digest": "e" * 64, "reason": "collection_failed"}
        self.storage.objects[pointer_key] = json.dumps(pointer).encode()
        last_good = self.reader.read(**self.request)
        self.assertEqual(last_good["items"], previous["items"])
        self.assertEqual(last_good["dataset_version"], previous["dataset_version"])
        self.assertEqual(last_good["coverage"]["status"], "stale")
        self.assertEqual(last_good["coverage"]["reasons"], ["refresh_failed"])
        self.assertEqual(last_good["coverage"]["refresh"], pointer["refresh"])
        self.assertEqual(last_good["coverage"]["sources"], previous["coverage"]["sources"])
        pointer["refresh"]["reason"] = "../../untrusted"
        self.storage.objects[pointer_key] = json.dumps(pointer).encode()
        with self.assertRaises(reader.ReadError) as malformed:
            self.reader.read(**self.request)
        self.assertEqual(malformed.exception.status, 409)

    def test_window_outside_published_coverage_is_incomplete(self):
        result = self.reader.read(**{**self.request, "start": "2026-09-30T00:00:00Z"})
        self.assertEqual(result["coverage"]["status"], "incomplete")
        self.assertEqual(result["coverage"]["reasons"], ["window_not_covered"])

    def test_corrupt_manifest_object_is_never_read_as_rows(self):
        key = next(
            key for key in self.storage.objects if key[1].endswith("pipelines.parquet")
        )
        self.storage.objects[key] = b"tampered"
        with self.assertRaises(reader.ReadError) as raised:
            self.reader.read(**self.request)
        self.assertEqual(raised.exception.status, 409)

    def test_foreign_cursor_and_mid_read_revocation_release_no_rows(self):
        first = self.reader.read(**self.request)
        foreign_request = {**self.request, "viewer_id": "foreign-viewer"}
        with self.assertRaises(reader.ReadError) as mismatch:
            self.reader.read(**foreign_request, cursor=first["next_cursor"])
        self.assertEqual(mismatch.exception.status, 409)
        before = self.storage.get_object
        calls = []

        def trace(**params):
            calls.append(params["Key"])
            return before(**params)

        self.storage.get_object = trace
        with self.assertRaises(reader.ReadError) as denied:
            self.reader.read(
                **{**foreign_request, "authorized": lambda: False},
                cursor=first["next_cursor"],
            )
        self.assertEqual(denied.exception.status, 404)
        self.assertEqual(calls, [])
        checks = iter((True, False))
        with self.assertRaises(reader.ReadError) as revoked:
            self.reader.read(**{**self.request, "authorized": lambda: next(checks)})
        self.assertEqual(revoked.exception.status, 404)
        self.assertTrue(any(key.endswith("pipelines.parquet") for key in calls))

    def test_selection_and_cursor_reject_foreign_or_changed_source_sets(self):
        first = self.reader.read(**self.request)
        self.assertIsNotNone(first["next_cursor"])
        with self.assertRaises(reader.ReadError) as mismatched:
            self.reader.read(**{**self.request, "sources": [SOURCE_KEY]})
        self.assertEqual((mismatched.exception.status, mismatched.exception.code), (409, "snapshot_incomplete"))

        pointer_key = next(key for key in self.storage.objects if key[1].endswith("published.json"))
        pointer = json.loads(self.storage.objects[pointer_key])
        pointer["sources"] = [SOURCE_KEY]
        self.storage.objects[pointer_key] = json.dumps(pointer).encode()
        with self.assertRaises(reader.ReadError) as cursor:
            self.reader.read(**{**self.request, "sources": [SOURCE_KEY]}, cursor=first["next_cursor"])
        self.assertEqual((cursor.exception.status, cursor.exception.code), (409, "cursor_invalidated"))

    def test_reader_rejects_rows_outside_signed_selection(self):
        original = reader.parquet.read_table
        for field, value in (("connection_id", "unselected-connection"), ("scope", "unselected-repository")):
            def foreign_table(*args, **kwargs):
                table = original(*args, **kwargs)
                rows = table.to_pylist()
                rows[0][field] = value
                return arrow.Table.from_pylist(rows, schema=table.schema)

            with self.subTest(field=field), patch.object(reader.parquet, "read_table", side_effect=foreign_table):
                with self.assertRaises(reader.ReadError) as foreign:
                    self.reader.read(**self.request)
                self.assertEqual((foreign.exception.status, foreign.exception.code), (409, "snapshot_incomplete"))

    def test_scan_limit_rejects_manifest_before_fetching_parquet(self):
        key = next(
            key for key in self.storage.objects if key[1].endswith("manifest.json")
        )
        manifest = json.loads(self.storage.objects[key])
        manifest["objects"][0]["size"] = reader.MAX_SCAN_BYTES + 1
        encoded = publisher._encoded(manifest)
        version = hashlib.sha256(encoded).hexdigest()
        self.storage.objects[key[0], key[1].replace(key[1].split("/")[-2], version)] = (
            encoded
        )
        pointer_key = next(
            key for key in self.storage.objects if key[1].endswith("published.json")
        )
        pointer = json.loads(self.storage.objects[pointer_key])
        pointer["dataset_version"] = pointer["manifest_sha256"] = version
        self.storage.objects[pointer_key] = publisher._encoded(pointer)
        before = self.storage.get_object
        calls = []

        def trace(**params):
            calls.append(params["Key"])
            return before(**params)

        self.storage.get_object = trace
        with self.assertRaises(reader.ReadError) as raised:
            self.reader.read(**self.request)
        self.assertEqual(
            (raised.exception.status, raised.exception.code), (422, "query_limit")
        )
        self.assertFalse(any(key.endswith("pipelines.parquet") for key in calls))

    def test_named_limits_reject_invalid_values_and_lower_scan_before_fetch(self):
        ceilings = {
            "INSIGHTS_PIPELINE_QUERY_MAX_SCAN_BYTES": reader.MAX_SCAN_BYTES,
            "INSIGHTS_PIPELINE_QUERY_MAX_MEMORY_BYTES": reader.MAX_WORKER_BYTES,
            "INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": reader.QUERY_DEADLINE_SECONDS,
        }
        for name, maximum in ceilings.items():
            for value in ("0", str(maximum + 1), "-1", "1.5"):
                with self.subTest(setting=name, value=value), patch.dict(os.environ, {name: value}):
                    with self.assertRaisesRegex(ValueError, name):
                        reader.PipelineReader(self.storage, "example-bucket", "test-secret")
        with patch.dict(os.environ, {"INSIGHTS_PIPELINE_QUERY_MAX_SCAN_BYTES": "1"}):
            limited = reader.PipelineReader(self.storage, "example-bucket", "test-secret")
            with patch.object(self.storage, "get_object", wraps=self.storage.get_object) as fetch:
                with self.assertRaises(reader.ReadError) as over_budget:
                    limited.read(**self.request)
            self.assertEqual((over_budget.exception.status, over_budget.exception.code), (422, "query_limit"))
            self.assertFalse(any(call.kwargs["Key"].endswith("pipelines.parquet") for call in fetch.call_args_list))

    def test_named_worker_limits_apply_to_isolated_execution(self):
        parameters = {key: value for key, value in self.request.items() if key != "authorized"}
        limits = {
            "INSIGHTS_PIPELINE_QUERY_MAX_MEMORY_BYTES": str(384 * 1024 * 1024),
            "INSIGHTS_PIPELINE_QUERY_TIMEOUT_SECONDS": "1",
        }
        channel = Mock()
        with patch.dict(os.environ, limits), patch.object(reader.resource, "setrlimit") as set_limit:
            reader._child_read(channel, self.storage, "example-bucket", "test-secret", parameters)
        self.assertEqual(channel.send.call_args.args[0][0], 200)
        self.assertIn((reader.resource.RLIMIT_AS, (384 * 1024 * 1024, 384 * 1024 * 1024)), [call.args for call in set_limit.call_args_list])
        self.assertIn((reader.resource.RLIMIT_CPU, (1, 1)), [call.args for call in set_limit.call_args_list])
        with patch.dict(os.environ, limits), patch.object(reader, "wait", return_value=[]) as wait:
            with self.assertRaises(reader.ReadError) as deadline:
                reader.run_isolated(self.storage, "example-bucket", "test-secret", parameters)
        self.assertEqual((deadline.exception.status, deadline.exception.code), (503, "reader_deadline"))
        self.assertTrue(all(0 < call.kwargs["timeout"] <= 1 for call in wait.call_args_list))

    def test_isolated_reader_enforces_process_limits_and_capacity(self):
        parameters = {
            key: value for key, value in self.request.items() if key != "authorized"
        }
        channel = Mock()
        with patch.object(reader.resource, "setrlimit") as set_limit:
            reader._child_read(
                channel, self.storage, "example-bucket", "test-secret", parameters
            )
        self.assertEqual(channel.send.call_args.args[0][0], 200)
        self.assertIn(
            (
                reader.resource.RLIMIT_AS,
                (reader.MAX_WORKER_BYTES, reader.MAX_WORKER_BYTES),
            ),
            [call.args for call in set_limit.call_args_list],
        )
        self.assertIn(
            (
                reader.resource.RLIMIT_CPU,
                (reader.QUERY_DEADLINE_SECONDS, reader.QUERY_DEADLINE_SECONDS),
            ),
            [call.args for call in set_limit.call_args_list],
        )
        self.assertTrue(reader.READ_SLOTS.acquire(blocking=False))
        self.assertTrue(reader.READ_SLOTS.acquire(blocking=False))
        try:
            with self.assertRaises(reader.ReadError) as full:
                reader.run_isolated(
                    self.storage, "example-bucket", "test-secret", parameters
                )
            self.assertEqual(full.exception.status, 429)
        finally:
            reader.READ_SLOTS.release()
            reader.READ_SLOTS.release()
        with self.assertRaises(reader.ReadError) as deadline:
            reader.run_isolated(
                self.storage, "example-bucket", "test-secret", parameters, deadline=0
            )
        self.assertEqual(
            (deadline.exception.status, deadline.exception.code),
            (503, "reader_deadline"),
        )
        with (
            patch.object(reader.resource, "setrlimit"),
            patch.object(reader.PipelineReader, "read", side_effect=MemoryError),
        ):
            reader._child_read(
                channel, self.storage, "example-bucket", "test-secret", parameters
            )
        self.assertEqual(channel.send.call_args.args[0], (503, "reader_memory"))


if __name__ == "__main__":
    unittest.main()
