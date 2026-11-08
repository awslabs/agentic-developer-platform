"""Contract doubles for separate Product and sealed-cell collection readback."""

import copy
import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "poc/devlake"
sys.path.insert(0, str(SOURCE))
source = importlib.import_module("collection_result_source")


class CollectionResultSourceTests(unittest.TestCase):
    def setUp(self):
        self.revision = "a" * 40
        self.job_id = "job-123"
        self.attempt = "worker-attempt"
        self.batch_id = self.identity(self.job_id, self.attempt)
        self.config = {
            "source_revision": self.revision,
            "job": {"url": f"https://gateway.example.test/v1/products/product/projects/project/collection-jobs/{self.job_id}",
                    "authorization": "Bearer protected-observer", "allowed_hosts": ["gateway.example.test"],
                    "tenant_id": "tenant", "product_id": "product", "project_id": "project", "job_id": self.job_id},
            "database": {"cell": "cell"},
        }
        self.receipt = {"batch_id": self.batch_id, "content_digest": "b" * 64, "items": 2}
        self.observed = {"job_id": self.job_id, "tenant_id": "tenant", "product_id": "product", "project_id": "project",
                         "state": "succeeded", "cell_id": "cell", "attempt_id": self.attempt, "lease_fence": 1,
                         "created_at": "2025-12-31T23:00:00+00:00",
                         "attempt_started_at": "2025-12-31T23:30:00+00:00",
                         "completed_at": "2026-01-01T00:00:00+00:00", "receipt": self.receipt}
        keys = [json.dumps({"CellID": "cell", "TenantID": "tenant", "ProjectID": "project", "Tool": tool,
                            "ConnectionID": tool + "-connection", "Scope": "scope"}, separators=(",", ":"))
                for tool in ("github", "jira")]
        self.batch = {"batch_id": self.batch_id, "manifest_batch_id": self.batch_id, "cell_id": "cell",
                      "manifest_cell_id": "cell", "generation": 3, "manifest_generation": 3,
                      "item_count": 2, "actual_items": 2, "manifest_items": 2, "items_intact": True,
                      "manifest_bytes": 100, "sealed_batch_count": 2, "sealed_payload_bytes": 550,
                      "calculated_digest": "b" * 64, "stored_digest": "b" * 64, "source_keys": keys,
                      "source_bindings": {key: {"id": tool, "generation": 1, "revision": 1}
                                          for key, tool in zip(keys, ("github", "jira"))}}
        self.observed["selected_sources"] = [
            {"tool": tool, "connection_id": tool + "-connection", "scope": "scope",
             "binding_id": tool, "generation": 1, "revision": 1}
            for tool in ("github", "jira")
        ]
        self.calls = []

    @staticmethod
    def identity(job, attempt):
        value = hashlib.sha256((job + "\x00" + attempt).encode()).hexdigest()[:32]
        return "-".join((value[:8], value[8:12], value[12:16], value[16:20], value[20:]))

    def read(self, address, authorization, hosts):
        self.calls.append((address, authorization, hosts))
        raw = json.dumps(self.observed, sort_keys=True).encode()
        return copy.deepcopy(self.observed), hashlib.sha256(raw).hexdigest()

    def sealed(self, database, batch_id):
        self.calls.append((database, batch_id))
        return copy.deepcopy(self.batch)

    def run_source(self):
        return source.collect(self.config, self.revision, self.read, self.sealed)

    def test_distinct_readbacks_correlate_without_a_claimed_pass_or_private_ids(self):
        measured = self.run_source()
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.calls[1], (self.config["database"], self.batch_id))
        self.assertEqual(self.calls[2], self.calls[0])
        self.assertEqual(measured["observations"]["sealed_manifest_sha256"], self.receipt["content_digest"])
        self.assertEqual(measured["observations"]["source_count"], 2)
        self.assertEqual(measured["observations"]["job_completed_at"], self.observed["completed_at"])
        self.assertEqual(measured["observations"]["job_created_at"], self.observed["created_at"])
        self.assertEqual(measured["observations"]["attempt_started_at"], self.observed["attempt_started_at"])
        self.assertEqual(measured["observations"]["sealed_payload_bytes"], 550)
        self.assertEqual(measured["observations"]["sealed_batch_count"], 2)
        expected = hashlib.sha256(json.dumps(self.observed["selected_sources"], sort_keys=True,
                                            separators=(",", ":")).encode()).hexdigest()
        self.assertEqual(measured["observations"]["selected_sources_sha256"], expected)
        self.assertEqual(measured["scope"], "independent-collection-measurement")
        encoded = json.dumps(measured)
        for secret in (self.config["job"]["authorization"], self.batch_id, self.job_id, "tenant", "cell"):
            self.assertNotIn(secret, encoded)
        self.assertNotIn("pass", encoded)

    def test_missing_or_unqualified_cell_payload_refuses(self):
        for field, value in (("manifest_bytes", None), ("sealed_batch_count", 0),
                             ("sealed_payload_bytes", None),
                             ("sealed_payload_bytes", 99),
                             ("sealed_payload_bytes", True)):
            with self.subTest(field=field, value=value):
                original = self.batch[field]
                self.batch[field] = value
                with self.assertRaisesRegex(ValueError, "sealed batch"):
                    self.run_source()
                self.batch[field] = original

    def test_missing_naive_future_or_changed_job_completion_refuses(self):
        original = self.observed["completed_at"]
        for value in (None, "2026-01-01T00:00:00", "9999-01-01T00:00:00+00:00"):
            with self.subTest(value=value):
                self.observed["completed_at"] = value
                with self.assertRaisesRegex(ValueError, "job creation or completion time"):
                    self.run_source()
                self.assertEqual(len(self.calls), 1)
                self.calls.clear()
        self.observed["completed_at"] = original

        def changing_sealed(database, batch_id):
            result = self.sealed(database, batch_id)
            self.observed["completed_at"] = "2026-01-02T00:00:00+00:00"
            return result

        with self.assertRaisesRegex(ValueError, "changed during sealed readback"):
            source.collect(self.config, self.revision, self.read, changing_sealed)

    def test_missing_naive_late_or_changed_job_creation_refuses(self):
        original = self.observed["created_at"]
        for value in (None, "2025-12-31T23:00:00", "2026-01-02T00:00:00+00:00"):
            with self.subTest(value=value):
                self.observed["created_at"] = value
                with self.assertRaisesRegex(ValueError, "job creation or completion time"):
                    self.run_source()
                self.assertEqual(len(self.calls), 1)
                self.calls.clear()
        self.observed["created_at"] = original

        def changing_sealed(database, batch_id):
            result = self.sealed(database, batch_id)
            self.observed["created_at"] = "2025-12-31T22:00:00+00:00"
            return result

        with self.assertRaisesRegex(ValueError, "changed during sealed readback"):
            source.collect(self.config, self.revision, self.read, changing_sealed)

    def test_missing_naive_foreign_or_changed_attempt_start_refuses(self):
        original = self.observed["attempt_started_at"]
        for value in (None, "2025-12-31T23:30:00", "2025-12-31T22:00:00+00:00",
                      "2026-01-01T01:00:00+00:00"):
            with self.subTest(value=value):
                self.observed["attempt_started_at"] = value
                with self.assertRaisesRegex(ValueError, "job creation or completion time"):
                    self.run_source()
                self.assertEqual(len(self.calls), 1)
                self.calls.clear()
        self.observed["attempt_started_at"] = original

        def changing_sealed(database, batch_id):
            result = self.sealed(database, batch_id)
            self.observed["attempt_started_at"] = "2025-12-31T23:45:00+00:00"
            return result

        with self.assertRaisesRegex(ValueError, "changed during sealed readback"):
            source.collect(self.config, self.revision, self.read, changing_sealed)

    def test_changed_product_receipt_or_binding_during_sealed_read_refuses(self):
        for field, value in (("receipt", {**self.receipt, "items": 3}),
                             ("selected_sources", [{**self.observed["selected_sources"][0], "revision": 2},
                                                   self.observed["selected_sources"][1]]),
                             ("state", "cancelled")):
            with self.subTest(field=field):
                original = copy.deepcopy(self.observed)

                def changing_sealed(database, batch_id):
                    batch = self.sealed(database, batch_id)
                    self.observed[field] = value
                    return batch

                with self.assertRaisesRegex(ValueError, "changed during sealed readback"):
                    source.collect(self.config, self.revision, self.read, changing_sealed)
                self.assertEqual(len(self.calls), 3)
                self.observed = original
                self.receipt = self.observed["receipt"]
                self.calls.clear()

        def changing_digest(address, authorization, hosts):
            document, digest = self.read(address, authorization, hosts)
            return document, ("c" * 64 if len(self.calls) == 3 else digest)

        with self.assertRaisesRegex(ValueError, "changed during sealed readback"):
            source.collect(self.config, self.revision, changing_digest, self.sealed)

    def test_invalid_scope_or_receipt_refuses_before_cell_read(self):
        for index, change in enumerate((
            lambda: self.observed.update(state="running"),
            lambda: self.observed.update(tenant_id="other"),
            lambda: self.observed.update(cell_id="other-cell"),
            lambda: self.observed.update(job_id="other"),
            lambda: self.observed.update(attempt_id="other"),
            lambda: self.observed.update(lease_fence=0),
            lambda: self.receipt.update(items=3),
            lambda: self.receipt.update(batch_id="0" * 8 + self.batch_id[8:]),
            lambda: self.receipt.update(content_digest="upper-case"),
        )):
            with self.subTest(change=change):
                original = copy.deepcopy(self.observed)
                change()
                with self.assertRaisesRegex(ValueError, "job|receipt|batch"):
                    self.run_source()
                self.assertEqual(sum(isinstance(call[0], dict) for call in self.calls), int(index == 6))
                self.calls.clear()
                self.observed = original
                self.receipt = self.observed["receipt"]

    def test_changed_sealed_metadata_or_missing_source_refuses(self):
        for key, value in (("calculated_digest", "c" * 64), ("stored_digest", "c" * 64),
                           ("manifest_batch_id", "foreign"), ("manifest_generation", 4),
                           ("actual_items", 1), ("manifest_items", 1), ("items_intact", False),
                           ("source_keys", []), ("source_bindings", {})):
            with self.subTest(key=key):
                old = self.batch[key]
                self.batch[key] = value
                with self.assertRaisesRegex(ValueError, "sealed batch"):
                    self.run_source()
                self.batch[key] = old
        original = self.batch["source_keys"]
        self.batch["source_keys"] = [original[0], original[0]]
        with self.assertRaisesRegex(ValueError, "source coverage"):
            self.run_source()
        self.batch["source_keys"] = original
        self.batch["source_bindings"][original[0]]["generation"] = 0
        with self.assertRaisesRegex(ValueError, "source identity"):
            self.run_source()

    def test_source_selection_must_match_independent_product_job_and_sealed_batch(self):
        for field, value in (("tool", "other"), ("connection_id", "other"), ("scope", "other"),
                             ("binding_id", "other"), ("generation", 2), ("generation", True),
                             ("revision", 2), ("revision", True)):
            with self.subTest(field=field, value=value):
                original = copy.deepcopy(self.observed["selected_sources"])
                self.observed["selected_sources"][0][field] = value
                with self.assertRaisesRegex(ValueError, "source selection|batch sources"):
                    self.run_source()
                self.observed["selected_sources"] = original
        for selected in (None, [], [self.observed["selected_sources"][0]] * 2):
            with self.subTest(selected=selected):
                original = self.observed["selected_sources"]
                self.observed["selected_sources"] = selected
                with self.assertRaisesRegex(ValueError, "source selection|batch sources"):
                    self.run_source()
                self.observed["selected_sources"] = original
        first = self.batch["source_keys"][0]
        self.batch["source_bindings"][first]["id"] = "other-binding"
        with self.assertRaisesRegex(ValueError, "batch sources"):
            self.run_source()
        self.batch["source_bindings"][first]["id"] = "github"
        self.batch["source_bindings"][first]["revision"] = 2
        with self.assertRaisesRegex(ValueError, "batch sources"):
            self.run_source()

    def test_wrong_url_or_revision_refuses_before_any_read(self):
        for field, value in (("url", "https://elsewhere.test/other"), ("authorization", "Basic not-human"),
                             ("url", self.config["job"]["url"] + "?claim_key=private"),
                             ("url", self.config["job"]["url"].replace("example.test", "example.test:444"))):
            with self.subTest(field=field):
                original = self.config["job"][field]
                self.config["job"][field] = value
                with self.assertRaisesRegex(ValueError, "URL|selected"):
                    self.run_source()
                self.assertEqual(self.calls, [])
                self.config["job"][field] = original
        with self.assertRaisesRegex(ValueError, "release"):
            source.collect(self.config, "c" * 40, self.read, self.sealed)

    def test_physical_database_reader_requires_selected_role_cell_and_database(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("fixture-only")
            database = {"host": "db.example.rds.amazonaws.com", "database": "devlake", "cell": "cell",
                        "resource_id": "cluster-EXAMPLE", "username": "reader", "writer_username": "writer",
                        "ca_path": str(ca), "region": "us-east-1", "account": "123456789012",
                        "role": "observer-role", "worker_role": "worker-role", "label": "selected-reader"}
            calls = []

            def broker(label, *arguments):
                calls.append((label, arguments))
                if arguments[:2] == ("aws", "sts"):
                    return json.dumps({"Account": database["account"], "Arn":
                                       "arn:aws:sts::123456789012:assumed-role/observer-role/test-session"})
                return "synthetic-db-token"

            observed = {"database": database["database"], "reader": database["username"],
                        "cell_receipt": True, "physical_bytes": 1000}

            def execute(arguments, **options):
                self.assertIn("--set=cell=cell", arguments)
                self.assertIn("--set=resource=cluster-EXAMPLE", arguments)
                self.assertNotIn("--set=batch=" + self.batch_id, arguments)
                self.assertIn(b"pg_database_size(current_database())", options["input"])
                self.assertIn(b"cell_id = :'cell'", options["input"])
                self.assertIn(b"db_resource_id = :'resource'", options["input"])
                self.assertIn("default_transaction_read_only=on", options["env"]["PGOPTIONS"])
                self.assertEqual(options["env"]["PGPASSWORD"], "synthetic-db-token")
                return subprocess.CompletedProcess(arguments, 0, json.dumps(observed).encode())

            self.assertEqual(source.read_storage(database, broker, execute), 1000)
            self.assertEqual(len(calls), 2)
            for field, value in (("database", "foreign"), ("reader", "writer"),
                                 ("cell_receipt", False), ("physical_bytes", -1),
                                 ("physical_bytes", None)):
                with self.subTest(field=field, value=value):
                    original = observed[field]
                    observed[field] = value
                    with self.assertRaisesRegex(ValueError, "physical database readback differs"):
                        source.read_storage(database, broker, execute)
                    observed[field] = original
            database["role"] = "worker-role"
            with self.assertRaisesRegex(ValueError, "selected reader"):
                source.read_storage(database, broker, execute)

    def test_selected_reader_broker_and_bound_sql_use_no_worker_credentials(self):
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("fixture-only")
            database = {"host": "db.example.rds.amazonaws.com", "database": "devlake", "cell": "cell",
                        "resource_id": "cluster-EXAMPLE", "username": "reader", "writer_username": "writer",
                        "ca_path": str(ca), "region": "us-east-1", "account": "123456789012",
                        "role": "observer-role", "worker_role": "worker-role", "label": "selected-reader"}
            requests = []

            def broker(label, *command):
                requests.append((label, command))
                if command[:2] == ("aws", "sts"):
                    return json.dumps({"Account": database["account"], "Arn":
                                       "arn:aws:sts::123456789012:assumed-role/observer-role/test-session"})
                return "synthetic-db-token"

            def execute(arguments, **options):
                requests.append((arguments, options))
                self.assertEqual(options["env"]["PGPASSWORD"], "synthetic-db-token")
                self.assertEqual(options["env"]["PGSSLMODE"], "verify-full")
                self.assertNotIn("PGHOST", options["env"])
                self.assertIn("default_transaction_read_only=on", options["env"]["PGOPTIONS"])
                self.assertIn("--set=batch=" + self.batch_id, arguments)
                self.assertEqual(arguments[-2:], ["--file", "-"])
                self.assertIn(b"sha256(item.item_payload)", options["input"])
                self.assertIn(b"batch_id = :'batch'::uuid", options["input"])
                self.assertIn(b"FULL JOIN expected", options["input"])
                self.assertIn(b"count(DISTINCT item.item_key)", options["input"])
                self.assertIn(b"count(DISTINCT item_key) FROM expected", options["input"])
                self.assertIn(b"manifest.cell_id = :'cell'", options["input"])
                self.assertIn(b"collection_batch_items AS item", options["input"])
                return subprocess.CompletedProcess(arguments, 0, json.dumps(self.batch).encode())

            observed = source.read_batch(database, self.batch_id, broker, execute)
            self.assertEqual(observed, self.batch)
            self.assertEqual(requests[0][0], database["label"])
            self.assertEqual(requests[1][0], database["label"])
            self.assertEqual(len(requests), 3)
            database["role"] = database["worker_role"]
            with self.assertRaisesRegex(ValueError, "selected reader"):
                source.read_batch(database, self.batch_id, broker, execute)
            self.assertEqual(len(requests), 3)
            database["role"] = "observer-role"

            def wrong_role(label, *command):
                return json.dumps({"Account": database["account"], "Arn":
                                   "arn:aws:sts::123456789012:assumed-role/worker-role/test-session"})

            with self.assertRaisesRegex(ValueError, "role differs"):
                source.read_batch(database, self.batch_id, wrong_role, execute)
            self.assertEqual(len(requests), 3)
            with self.assertRaisesRegex(ValueError, "unbounded"):
                source.read_batch(database, self.batch_id, broker, lambda *a, **k:
                                  subprocess.CompletedProcess(a, 0, b"x" * (source.MAX_READBACK + 1)))


if __name__ == "__main__":
    unittest.main()
