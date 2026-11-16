"""Contract doubles for separate Product and sealed-cell collection readback."""

import copy
import base64
import hashlib
import importlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc import test_closure_campaign, test_s07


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

    def test_replayed_batch_from_prior_attempt_cannot_be_measured(self):
        self.assertEqual(self.run_source()["observations"]["batch_id_sha256"],
                         hashlib.sha256(self.batch_id.encode()).hexdigest())
        self.calls.clear()
        self.observed["attempt_id"] = "restarted-attempt"
        with self.assertRaisesRegex(ValueError, "batch does not belong to Product attempt"):
            self.run_source()
        self.assertEqual(len(self.calls), 1)

    def test_foreign_cell_and_source_scope_cannot_be_measured(self):
        self.assertEqual(self.run_source()["observations"]["source_count"], 2)
        for field in ("cell_id", "manifest_cell_id"):
            with self.subTest(field=field):
                self.batch[field] = "foreign-cell"
                with self.assertRaisesRegex(ValueError, "sealed batch differs"):
                    self.run_source()
                self.batch[field] = "cell"
        key = self.batch["source_keys"][0]
        scoped = json.loads(key)
        scoped["Scope"] = "foreign-repository"
        foreign = json.dumps(scoped, separators=(",", ":"))
        self.batch["source_keys"][0] = foreign
        self.batch["source_bindings"][foreign] = self.batch["source_bindings"].pop(key)
        with self.assertRaisesRegex(ValueError, "batch sources differ from Product selection"):
            self.run_source()

    def test_missing_sealed_batch_cannot_produce_a_receipt(self):
        self.assertEqual(self.run_source()["observations"]["sealed_items"], 2)
        self.calls.clear()
        with self.assertRaisesRegex(ValueError, "independently read sealed batch"):
            source.collect(self.config, self.revision, self.read,
                           lambda database, batch_id: None)
        self.assertEqual(len(self.calls), 1)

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

    def test_expanded_providers_share_the_same_sealed_readback(self):
        providers = ("sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack")
        for tool in providers:
            key = json.dumps({"CellID": "cell", "TenantID": "tenant", "ProjectID": "project", "Tool": tool,
                              "ConnectionID": tool + "-connection", "Scope": "scope"}, separators=(",", ":"))
            self.batch["source_keys"].append(key)
            self.batch["source_bindings"][key] = {"id": tool, "generation": 1, "revision": 1}
            self.observed["selected_sources"].append({"tool": tool, "connection_id": tool + "-connection",
                                                       "scope": "scope", "binding_id": tool,
                                                       "generation": 1, "revision": 1})
        for name in ("items",):
            self.receipt[name] = 9
        for name in ("item_count", "actual_items", "manifest_items"):
            self.batch[name] = 9
        measured = self.run_source()
        self.assertEqual(measured["observations"]["source_count"], 9)
        self.assertEqual(measured["observations"]["sealed_items"], 9)
        self.assertEqual(measured["observations"]["sealed_manifest_sha256"], self.receipt["content_digest"])
        self.batch["source_keys"][8] = self.batch["source_keys"][7]
        with self.assertRaisesRegex(ValueError, "source coverage"):
            self.run_source()

    def normalized_fixture(self, tools=None):
        providers = ("sonarqube", "jenkins", "argocd", "gitlab", "pagerduty", "linear", "slack")
        for tool in providers:
            key = json.dumps({"CellID": "cell", "TenantID": "tenant", "ProjectID": "project", "Tool": tool,
                              "ConnectionID": tool + "-connection", "Scope": "scope"}, separators=(",", ":"))
            self.batch["source_keys"].append(key)
            self.batch["source_bindings"][key] = {"id": tool, "generation": 1, "revision": 1}
            self.observed["selected_sources"].append({"tool": tool, "connection_id": tool + "-connection",
                                                       "scope": "scope", "binding_id": tool,
                                                       "generation": 1, "revision": 1})
        self.receipt["items"] = 9
        for name in ("item_count", "actual_items", "manifest_items"):
            self.batch[name] = 9
        records = []
        self.config["native_samples"] = []
        digests = []
        selected_keys = self.batch["source_keys"] if tools is None else [
            next(key for key in self.batch["source_keys"] if json.loads(key)["Tool"] == tool) for tool in tools]
        for index, source_key in enumerate(selected_keys):
            key = {**json.loads(source_key), "Kind": "pipeline", "NativeID": "record-" + str(index)}
            raw = {"status": "verified", "id": key["NativeID"]}
            field = "status"
            table = "_raw_" + key["Tool"] + "_events"
            if key["Tool"] == "linear":
                key.update(Kind="issue_boards", NativeID="linear:LinearTeam:1:scope")
                raw = {"id": "scope", "name": "verified"}
                field, table = "name", "_raw_linear_teams"
            mapped = {"OriginalStatus": "verified", "id": "record"}
            native_bytes = json.dumps(raw, sort_keys=True).encode()
            normalized_bytes = json.dumps(mapped, sort_keys=True).encode()
            item = {"Key": key, "Revision": "r1", "NativeConnectionID": 1,
                    "NativeBytes": base64.b64encode(native_bytes).decode(),
                    "NormalizedBytes": base64.b64encode(normalized_bytes).decode(),
                    "RawDataOrigin": {"_raw_data_table": table,
                                      "_raw_data_id": 1, "_raw_data_params": '{"connectionId":1}'},
                    "Links": [], "PolicyVersion": "policy-v1", "FieldMapVersion": "map-v1",
                    "SchemaVersion": "schema-v2"}
            payload = json.dumps(item, separators=(",", ":")).encode()
            digest = hashlib.sha256(payload).hexdigest()
            digests.append({"Key": key, "SHA256": digest})
            records.append({"key": json.dumps(key, separators=(",", ":")), "payload": base64.b64encode(payload).decode(),
                            "native": item["NativeBytes"], "normalized": item["NormalizedBytes"], "sha256": digest})
            path = "/graphql" if key["Tool"] == "linear" else "/" + raw["id"]
            self.config["native_samples"].append({"key": key, "url": "https://" + key["Tool"] + ".example.test" + path,
                                                   "authorization": "Bearer native-source", "allowed_hosts": [key["Tool"] + ".example.test"],
                                                   "fields": [{"native": field, "normalized": "OriginalStatus"}]})
        rows = {"cell_id": "cell", "manifest_sha256": "b" * 64, "items": records,
                "manifest_item_digests": digests}

        def native(url, authorization, hosts, *, body=None):
            self.assertEqual(authorization, "Bearer native-source")
            self.assertEqual(hosts, [url.split("/")[2]])
            if hosts == ["linear.example.test"]:
                self.assertEqual(body, {"query": 'query { team(id: "scope") { id name } }'})
                return {"data": {"team": {"id": "scope", "name": "verified"}}}, "a" * 64
            self.assertIsNone(body)
            return {"id": url.rsplit("/", 1)[1], "status": "verified"}, "a" * 64

        return rows, native

    def test_postgresql_wrapped_base64_preserves_strict_payload_validation(self):
        rows, native = self.normalized_fixture()
        for row in rows["items"]:
            for field in ("payload", "native", "normalized"):
                encoded = row[field]
                row[field] = "\n".join(encoded[offset:offset + 76] for offset in range(0, len(encoded), 76))
        self.assertGreater(rows["items"][0]["payload"].count("\n"), 1)
        measured = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                             lambda *args: copy.deepcopy(rows), native)
        self.assertEqual(measured["observations"]["normalized_rows"], 9)
        for field in ("payload", "native", "normalized"):
            for corruption in ("!", " ", "\t"):
                with self.subTest(field=field, corruption=corruption):
                    changed = copy.deepcopy(rows)
                    changed["items"][0][field] += corruption
                    with self.assertRaisesRegex(ValueError, "normalized payload or original bytes differ"):
                        source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                                  lambda *args: changed, native)

    def test_linear_native_team_uses_graphql_transport_and_response_envelope(self):
        rows, native = self.normalized_fixture()
        sample = next(sample for sample in self.config["native_samples"] if sample["key"]["Tool"] == "linear")
        sample["authorization"] = "API-KEY fixture-only"
        opener = mock.Mock()

        def read(url, authorization, hosts, **options):
            if hosts == ["linear.example.test"]:
                return source.provider_profile_source.read_json(url, authorization, hosts, **options)
            return native(url, authorization, hosts, **options)

        envelopes = [
            ({"data": {"team": {"id": "scope", "name": "verified"}}}, True),
            ({"data": {"team": {"id": "other", "name": "verified"}}}, False),
            ({"data": {"team": None}}, False),
            ({"errors": [{"message": "denied"}], "data": {"team": {"id": "scope", "name": "verified"}}}, False),
        ]
        for envelope, valid in envelopes:
            with self.subTest(envelope=envelope):
                response = io.BytesIO(json.dumps(envelope).encode())
                response.status = 200
                opener.open.return_value = response
                with mock.patch.object(source.provider_profile_source, "build_opener", return_value=opener):
                    if valid:
                        measured = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                                             lambda *args: copy.deepcopy(rows), read)
                        self.assertEqual(measured["observations"]["normalized_rows"], 9)
                    else:
                        with self.assertRaisesRegex(ValueError, "native.*(differs|unavailable)"):
                            source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                                      lambda *args: copy.deepcopy(rows), read)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.full_url, sample["url"])
                self.assertEqual(request.get_header("Authorization"), "fixture-only")
                self.assertEqual(request.get_header("Content-type"), "application/json")
                self.assertEqual(json.loads(request.data), {"query": 'query { team(id: "scope") { id name } }'})

    def test_linear_native_issue_is_selected_from_its_team_without_ambiguous_matches(self):
        rows, native = self.normalized_fixture()
        index = next(index for index, sample in enumerate(self.config["native_samples"])
                     if sample["key"]["Tool"] == "linear")
        sample = self.config["native_samples"][index]
        sample["key"].update(Kind="issues", NativeID='linear:LinearIssue:1:issue-"one"')
        sample["fields"] = [{"native": "title", "normalized": "OriginalStatus"}]
        row = rows["items"][index]
        raw = {"id": 'issue-"one"', "title": "verified", "state": {"type": "started"}}
        item = json.loads(base64.b64decode(row["payload"]))
        item["Key"] = sample["key"]
        item["RawDataOrigin"]["_raw_data_table"] = "_raw_linear_issues"
        item["NativeBytes"] = row["native"] = base64.b64encode(json.dumps(raw).encode()).decode()
        payload = json.dumps(item, separators=(",", ":")).encode()
        row.update(key=json.dumps(item["Key"]), payload=base64.b64encode(payload).decode(),
                   sha256=hashlib.sha256(payload).hexdigest())
        rows["manifest_item_digests"][index] = {"Key": item["Key"], "SHA256": row["sha256"]}
        envelope = {"data": {"team": {"id": "scope", "issues": {
            "nodes": [raw], "pageInfo": {"hasNextPage": False, "endCursor": None}}}}}
        invalid = []
        for change in ("missing", "duplicate", "foreign", "paged", "wrong-team", "errors"):
            changed = copy.deepcopy(envelope)
            issues = changed["data"]["team"]["issues"]
            if change == "missing":
                issues["nodes"] = []
            elif change == "duplicate":
                issues["nodes"].append(raw)
            elif change == "foreign":
                issues["nodes"][0]["id"] = "other"
            elif change == "paged":
                issues["pageInfo"]["hasNextPage"] = True
            elif change == "wrong-team":
                changed["data"]["team"]["id"] = "other"
            else:
                changed["errors"] = [{"message": "denied"}]
            invalid.append((change, changed))

        def read(url, authorization, hosts, **options):
            if hosts == ["linear.example.test"]:
                return source.provider_profile_source.read_json(url, authorization, hosts, **options)
            return native(url, authorization, hosts, **options)

        for name, document in [("valid", envelope)] + invalid:
            with self.subTest(response=name):
                response = io.BytesIO(json.dumps(document).encode())
                response.status = 200
                opener = mock.Mock()
                opener.open.return_value = response
                with mock.patch.object(source.provider_profile_source, "build_opener", return_value=opener):
                    if name == "valid":
                        measured = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                                             lambda *args: copy.deepcopy(rows), read)
                        self.assertEqual(measured["observations"]["normalized_rows_by_provider"]["linear"], 1)
                    else:
                        with self.assertRaisesRegex(ValueError, "native Linear event differs"):
                            source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                                      lambda *args: copy.deepcopy(rows), read)
                request = opener.open.call_args.args[0]
                self.assertEqual(request.get_method(), "POST")
                self.assertEqual(request.get_header("Authorization"), "Bearer native-source")
                query = json.loads(request.data)["query"]
                self.assertTrue(query.startswith('query { team(id: "scope")'))
                self.assertIn('issues(first: 2, filter: { id: { eq: ' + json.dumps(raw["id"]) + ' } })', query)
                self.assertIn("state { id name type }", query)
                self.assertIn("pageInfo { hasNextPage endCursor }", query)

    def test_normalized_rows_cannot_borrow_a_declared_source_scope(self):
        rows, native = self.normalized_fixture()
        for field in ("CellID", "TenantID", "ProjectID", "ConnectionID", "Scope"):
            with self.subTest(field=field):
                config = copy.deepcopy(self.config)
                changed = copy.deepcopy(rows)
                config["native_samples"][0]["key"][field] = "foreign"
                item = json.loads(base64.b64decode(changed["items"][0]["payload"]))
                item["Key"][field] = "foreign"
                payload = json.dumps(item, separators=(",", ":")).encode()
                changed["items"][0].update(key=json.dumps(item["Key"]),
                                           payload=base64.b64encode(payload).decode(),
                                           sha256=hashlib.sha256(payload).hexdigest())
                changed["manifest_item_digests"][0] = {"Key": item["Key"], "SHA256": hashlib.sha256(payload).hexdigest()}
                with self.assertRaisesRegex(ValueError, "row source scope differs"):
                    source.collect_normalized(config, self.revision, self.read, self.sealed,
                                              lambda *args: changed, native)

    def test_normalized_rows_match_independent_native_events(self):
        rows, native = self.normalized_fixture()

        measured = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                             lambda database, batch_id: copy.deepcopy(rows), native)
        self.assertEqual(measured["scope"], "independent-normalized-collection-measurement")
        self.assertEqual(measured["observations"]["normalized_rows"], 9)
        self.assertEqual(len(measured["observations"]["normalized_rows_sha256"]), 64)
        self.assertNotIn("native-source", json.dumps(measured))
        from provider_evidence import PROVIDERS
        provider_selection = {"source_revision": self.revision, "providers": {
            tool: {"tenant_id": "tenant", "project_id": "project", "connection_id": tool + "-connection",
                   "connection_revision": 1, "binding_id": tool, "binding_revision": 1,
                   "source_generation": 1, "record_id": "record", "record_type": "pipeline",
                   "record_revision": "r1"} for tool in PROVIDERS}}
        selected = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                             lambda database, batch_id: copy.deepcopy(rows), native,
                                             provider_selection=provider_selection)
        self.assertEqual(selected["observations"]["normalized_rows_sha256"],
                         measured["observations"]["normalized_rows_sha256"])
        self.batch["source_keys"] = self.batch["source_keys"][:2]
        self.batch["source_bindings"] = {key: self.batch["source_bindings"][key]
                                         for key in self.batch["source_keys"]}
        rows["manifest_item_digests"] = rows["manifest_item_digests"][:2]
        self.observed["selected_sources"] = self.observed["selected_sources"][:2]
        self.config["native_samples"] = self.config["native_samples"][:2]
        self.receipt["items"] = 2
        for name in ("item_count", "actual_items", "manifest_items"):
            self.batch[name] = 2
        two_tool = source.collect_normalized(self.config, self.revision, self.read, self.sealed,
                                             lambda database, batch_id: {**rows, "items": copy.deepcopy(rows["items"][:2])}, native)
        self.assertEqual(two_tool["observations"]["normalized_rows"], 2)
        self.assertEqual(two_tool["observations"]["source_count"], 2)

    def test_changed_normalized_payload_and_invented_join_cannot_be_measured(self):
        rows, native = self.normalized_fixture()
        measure = lambda read_rows: source.collect_normalized(
            self.config, self.revision, self.read, self.sealed, read_rows, native)
        self.assertEqual(measure(lambda database, batch_id: copy.deepcopy(rows))["observations"]["normalized_rows"], 9)
        for change, reason in (("normalized", "normalized payload or original bytes"),
                               ("native-value", "native field differs"),
                               ("invented-join", "normalized raw lineage or version differs")):
            with self.subTest(change=change):
                changed = copy.deepcopy(rows)
                row = changed["items"][0]
                payload = json.loads(base64.b64decode(row["payload"]))
                if change == "normalized":
                    row["normalized"] = base64.b64encode(b'{"OriginalStatus":"changed"}').decode()
                else:
                    if change == "native-value":
                        mapped = json.loads(base64.b64decode(row["normalized"]))
                        mapped["OriginalStatus"] = "changed"
                        payload["NormalizedBytes"] = row["normalized"] = base64.b64encode(
                            json.dumps(mapped, sort_keys=True).encode()).decode()
                    else:
                        payload["Links"] = [{"From": payload["Key"], "To": json.loads(changed["items"][1]["key"]),
                                              "Relation": "source-reference", "NativeEvidenceID": "guessed-local-id"}]
                    encoded = json.dumps(payload, separators=(",", ":")).encode()
                    row["payload"] = base64.b64encode(encoded).decode()
                    row["sha256"] = changed["manifest_item_digests"][0]["SHA256"] = hashlib.sha256(encoded).hexdigest()
                with self.assertRaisesRegex(ValueError, reason):
                    measure(lambda database, batch_id: copy.deepcopy(changed))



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

    def test_existing_collection_keeps_large_batch_metadata_bounded(self):
        self.receipt["items"] = 200
        for field in ("item_count", "actual_items", "manifest_items"):
            self.batch[field] = 200
        digests = [{"Key": {**json.loads(self.batch["source_keys"][0]), "Kind": "pipeline",
                            "NativeID": "record-" + str(index)}, "SHA256": "a" * 64} for index in range(200)]
        self.assertGreater(len(json.dumps({**self.batch, "manifest_item_digests": digests})), source.MAX_READBACK)
        with tempfile.TemporaryDirectory() as directory:
            ca = Path(directory) / "ca.pem"
            ca.write_text("fixture-only")
            self.config["database"].update(
                host="db.example.rds.amazonaws.com", database="devlake", resource_id="cluster-EXAMPLE",
                username="reader", writer_username="writer", ca_path=str(ca), region="us-east-1",
                account="123456789012", role="observer-role", worker_role="worker-role", label="selected-reader")

            def broker(label, *command):
                if command[:2] == ("aws", "sts"):
                    return json.dumps({"Account": "123456789012", "Arn":
                                       "arn:aws:sts::123456789012:assumed-role/observer-role/test-session"})
                return "synthetic-db-token"

            def execute(arguments, **options):
                batch = copy.deepcopy(self.batch)
                if b"'manifest_item_digests'" in options["input"]:
                    batch["manifest_item_digests"] = digests
                return subprocess.CompletedProcess(arguments, 0, json.dumps(batch).encode())

            measured = source.collect(self.config, self.revision, self.read,
                                      lambda database, batch_id: source.read_batch(database, batch_id, broker, execute))
            self.assertEqual(measured["observations"]["sealed_items"], 200)
            self.assertNotIn("'manifest_item_digests'", source.QUERY)


class NormalizedCampaignReceiptTests(unittest.TestCase):
    def setUp(self):
        self.closure = test_closure_campaign.ClosureReceiptTests()
        self.closure.setUp()
        self.addCleanup(self.closure.doCleanups)
        from provider_evidence import selection_digest

        selection, _ = test_s07.provider_fixture(self.closure.pins["source_revision"],
                                                 self.closure.pins["run_id"], self.closure.pins["run_attempt"])
        self.closure.manifest["provider_selection"] = selection
        self.digest = selection_digest(selection, self.closure.pins["source_revision"])
        self.criterion = "S14-AC-03"
        self.reference = self.closure.manifest["criteria"][self.criterion]["ref"]

    def receipt(self):
        measured = {"scope": "independent-normalized-collection-measurement",
                    "source_revision": self.closure.pins["source_revision"],
                    "observed_at": "2026-11-02T00:00:00+00:00",
                    "observations": {"source_count": 9, "sealed_items": 9, "normalized_rows": 9,
                                     "normalized_rows_by_provider": {tool: 1 for tool in source.EXPANDED_TOOLS},
                                     "broker_response_sha256": "a" * 64, "sealed_manifest_sha256": "b" * 64,
                                     "normalized_rows_sha256": "c" * 64, "sealed_generation": 2}}
        return source.provider_receipt(self.closure.manifest, self.closure.plan, {},
                                       lambda config, revision, provider_selection: measured)

    def install(self, receipt):
        raw = json.dumps(receipt, sort_keys=True).encode()
        self.closure.by_artifact[self.reference] = raw
        self.closure.manifest["criteria"][self.criterion]["sha256"] = hashlib.sha256(raw).hexdigest()
        self.closure.bindings[self.criterion] = {
            "workflow": ".github/workflows/devlake-poc-collection-source.yml", "job": "observe",
            "artifact": "devlake-collection-S14-AC-03-{run_id}-{run_attempt}", "dispatch_revision": "c" * 40}

    def request(self, path):
        prefix = "repos/aws-e/adp/actions/"
        if path == prefix + "artifacts/" + self.reference + "/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("observation.json", self.closure.by_artifact[self.reference])
            return archive.getvalue()
        if path == prefix + "artifacts/" + self.reference:
            response = {"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                        "name": "devlake-collection-" + self.criterion + "-903-1"}
        elif path == prefix + "runs/903":
            response = {"id": 903, "run_attempt": 1, "head_sha": "c" * 40,
                        "event": "workflow_dispatch", "conclusion": "success",
                        "path": ".github/workflows/devlake-poc-collection-source.yml"}
        elif path == prefix + "runs/903/attempts/1/jobs?per_page=100":
            response = {"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                      "run_id": 903, "runner_name": "controlled-runner"}]}
        else:
            return self.closure.github(path)
        return json.dumps(response).encode()

    def test_verified_provider_rows_reach_both_campaign_consumers(self):
        receipt = self.receipt()
        self.assertEqual(receipt["observations"]["provider_selection_digest"], self.digest)
        self.install(receipt)
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                summary = consumer(self.closure.manifest, self.closure.plan, reader)
                self.assertEqual(summary["criteria"][self.criterion]["outcome"], "pass")
                self.assertNotEqual(summary["status"], "pass")

    def test_github_only_rows_cannot_supply_provider_coverage(self):
        fixture = CollectionResultSourceTests()
        fixture.setUp()
        fixture.revision = fixture.config["source_revision"] = self.closure.pins["source_revision"]
        rows, native = fixture.normalized_fixture()
        self.closure.manifest["provider_selection"]["providers"] = {
            tool: {"tenant_id": "tenant", "project_id": "project", "connection_id": tool + "-connection",
                   "connection_revision": 1, "binding_id": tool, "binding_revision": 1,
                   "source_generation": 1, "record_id": "scope", "record_type": "pipeline",
                   "record_revision": "r1"} for tool in source.provider_evidence.PROVIDERS}

        def measure(config, revision, provider_selection):
            return source.collect_normalized(config, revision, fixture.read, fixture.sealed,
                                             lambda *args: copy.deepcopy(rows), native, provider_selection)

        receipt = source.provider_receipt(self.closure.manifest, self.closure.plan, fixture.config, measure)
        self.install(receipt)
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            bindings = {key: value for key, value in self.closure.bindings.items()
                        if phase == "closure" or not key.startswith("S08-")}
            reader = self.closure.reader_module.approved_reader(
                self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
            self.assertEqual(consumer(self.closure.manifest, self.closure.plan, reader)[
                "criteria"][self.criterion]["outcome"], "pass")

        fixture.setUp()
        fixture.revision = fixture.config["source_revision"] = self.closure.pins["source_revision"]
        rows, native = fixture.normalized_fixture(tools=["github"] * 9)
        self.assertEqual(fixture.run_source()["observations"]["source_count"], 9)
        self.assertEqual(len(rows["items"]), 9)
        with self.assertRaisesRegex(ValueError, "provider coverage"):
            source.provider_receipt(self.closure.manifest, self.closure.plan, fixture.config, measure)

        receipt["observations"]["normalized_collection"]["observations"]["normalized_rows_by_provider"] = {"github": 9}
        self.install(receipt)
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                with self.assertRaisesRegex(ValueError, "provider coverage"):
                    consumer(self.closure.manifest, self.closure.plan, reader)

    def test_replayed_collection_artifact_cannot_satisfy_another_scenario(self):
        self.install(self.receipt())
        replayed = "S03-AC-01"
        self.closure.manifest["criteria"][replayed] = copy.deepcopy(
            self.closure.manifest["criteria"][self.criterion])
        self.closure.bindings[replayed] = copy.deepcopy(self.closure.bindings[self.criterion])
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                with self.assertRaisesRegex(ValueError, "protected source workflow|ambiguous"):
                    consumer(self.closure.manifest, self.closure.plan, reader)
                with self.assertRaises(ValueError):
                    consumer(self.closure.manifest, self.closure.plan, self.closure.by_artifact.__getitem__)

    def test_foreign_provider_selection_cannot_satisfy_either_campaign(self):
        self.install(self.receipt())
        self.closure.manifest["provider_selection"]["providers"]["gitlab"]["connection_id"] = "foreign-connection"
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                with self.assertRaisesRegex(ValueError, "S14 normalized provider receipt"):
                    consumer(self.closure.manifest, self.closure.plan, reader)

    def test_missing_collection_artifact_cannot_satisfy_either_campaign(self):
        self.install(self.receipt())
        self.closure.by_artifact.pop(self.reference)
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                for read in (reader, self.closure.by_artifact.__getitem__):
                    with self.assertRaisesRegex(ValueError, "independent readback is missing"):
                        consumer(self.closure.manifest, self.closure.plan, read)

    def test_unreconciled_normalized_row_count_cannot_pass_either_campaign(self):
        receipt = self.receipt()
        self.install(receipt)
        from verify_campaign import pilot_document, closure_document
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            bindings = {key: value for key, value in self.closure.bindings.items()
                        if phase == "closure" or not key.startswith("S08-")}
            reader = self.closure.reader_module.approved_reader(
                self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
            with self.subTest(phase=phase):
                self.assertEqual(consumer(self.closure.manifest, self.closure.plan, reader)[
                    "criteria"][self.criterion]["outcome"], "pass")
        receipt["observations"]["normalized_collection"]["observations"]["normalized_rows"] += 1
        self.install(receipt)
        for phase, consumer in (("pilot", pilot_document), ("closure", closure_document)):
            with self.subTest(phase=phase):
                bindings = {key: value for key, value in self.closure.bindings.items()
                            if phase == "closure" or not key.startswith("S08-")}
                reader = self.closure.reader_module.approved_reader(
                    self.closure.manifest, self.closure.plan, bindings, self.request, phase=phase)
                with self.assertRaisesRegex(ValueError, "S14 normalized provider receipt lacks sealed native rows"):
                    consumer(self.closure.manifest, self.closure.plan, reader)

    def test_other_workflow_cannot_supply_provider_pass(self):
        self.install(self.receipt())
        self.closure.bindings[self.criterion]["workflow"] = ".github/workflows/devlake-poc-scenario-source.yml"
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = self.closure.reader_module.approved_reader(
            self.closure.manifest, self.closure.plan, bindings, self.request, phase="pilot")
        from verify_campaign import pilot_document
        with self.assertRaisesRegex(ValueError, "source job or artifact|protected source workflow"):
            pilot_document(self.closure.manifest, self.closure.plan, reader)

    def test_original_collection_measurements_remain_not_run_in_both_consumers(self):
        measured = copy.deepcopy(self.receipt()["observations"]["normalized_collection"])
        measured["observations"].update(source_count=2, sealed_items=2, normalized_rows=2)
        for story in ("S03", "S04"):
            for number in range(1, 4):
                criterion_id = f"{story}-AC-{number:02}"
                receipt = source.original_collection_receipt(
                    self.closure.manifest, self.closure.plan, {}, criterion_id,
                    lambda config, revision: copy.deepcopy(measured))
                self.assertEqual(receipt["outcome"], "not-run")
                reference = self.closure.manifest["criteria"][criterion_id]
                raw = json.dumps(receipt, sort_keys=True).encode()
                self.closure.by_artifact[reference["ref"]] = raw
                reference["sha256"] = hashlib.sha256(raw).hexdigest()
        from verify_campaign import pilot_document, closure_document
        for consumer in (pilot_document, closure_document):
            result = consumer(self.closure.manifest, self.closure.plan, self.closure.by_artifact.__getitem__)
            for story in ("S03", "S04"):
                for number in range(1, 4):
                    self.assertEqual(result["criteria"][f"{story}-AC-{number:02}"]["outcome"], "not-run")

    def test_original_measurement_requires_protected_reader_and_cannot_claim_pass(self):
        self.criterion = "S03-AC-01"
        self.reference = self.closure.manifest["criteria"][self.criterion]["ref"]
        measured = copy.deepcopy(self.receipt()["observations"]["normalized_collection"])
        measured["observations"].update(source_count=2, sealed_items=2, normalized_rows=2)
        receipt = source.original_collection_receipt(
            self.closure.manifest, self.closure.plan, {}, self.criterion,
            lambda config, revision: copy.deepcopy(measured))
        self.install(receipt)
        self.closure.bindings[self.criterion]["artifact"] = (
            "devlake-collection-S03-AC-01-{run_id}-{run_attempt}")
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = self.closure.reader_module.approved_reader(
            self.closure.manifest, self.closure.plan, bindings, self.request, phase="pilot")
        from verify_campaign import pilot_document
        self.assertEqual(pilot_document(self.closure.manifest, self.closure.plan, reader)[
            "criteria"][self.criterion]["outcome"], "not-run")
        receipt["outcome"] = "pass"
        self.install(receipt)
        self.closure.bindings[self.criterion]["artifact"] = (
            "devlake-collection-S03-AC-01-{run_id}-{run_attempt}")
        with self.assertRaisesRegex(ValueError, "S03/S04 collection receipt"):
            pilot_document(self.closure.manifest, self.closure.plan, reader)


if __name__ == "__main__":
    unittest.main()
