"""Controlled source-page and durable-admission contract fixtures."""

import copy
import hashlib
import importlib.util
import json
import sqlite3
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock


ADAPTER_PATH = Path(__file__).resolve().parents[1] / "emitter/usage_adapter.py"
spec = importlib.util.spec_from_file_location("insights_usage_adapter", ADAPTER_PATH)
adapter = importlib.util.module_from_spec(spec)
spec.loader.exec_module(adapter)


class DiskSink:
    def __init__(self, path):
        self.path = path
        with sqlite3.connect(self.path) as connection:
            connection.execute("CREATE TABLE IF NOT EXISTS evidence (revision TEXT PRIMARY KEY, digest TEXT, payload TEXT)")

    def admit(self, revision, record):
        payload = json.dumps(record, sort_keys=True)
        digest = hashlib.sha256(payload.encode()).hexdigest()
        with sqlite3.connect(self.path) as connection:
            connection.execute("INSERT OR IGNORE INTO evidence VALUES (?, ?, ?)", (revision, digest, payload))
            original = connection.execute("SELECT digest FROM evidence WHERE revision = ?", (revision,)).fetchone()[0]
        if original != digest:
            raise adapter.UsageAdmissionError("conflicting original evidence")
        return original

    def readback(self, revision, receipt):
        with sqlite3.connect(self.path) as connection:
            stored = connection.execute("SELECT digest, payload FROM evidence WHERE revision = ?", (revision,)).fetchone()
        if stored is None or stored[0] != receipt:
            return None
        return json.loads(stored[1])


def line(line_id, sequence, basis, amount, *, state="known", adjustment_of=None, project="project-a"):
    return {
        "tenant_id": "tenant-a", "project_id": project, "source_event_id": line_id,
        "source_sequence": sequence, "line_id": line_id, "adjustment_of": adjustment_of,
        "request_id": "request-1", "run_id": "run-1", "attempt_id": "attempt-1",
        "basis": basis, "currency": "USD", "amount_state": state, "amount": amount,
    }


def page(items, *, complete=True, next_cursor=None, project="project-a", watermark=8):
    return {
        "schema_version": "usage-evidence-v1", "tenant_id": "tenant-a", "project_id": project,
        "source_stream": "project" if project else "tenant-reconciliation",
        "source_revision": "gateway-usage-v2", "policy_revision": "policy-1",
        "items": items, "next_cursor": next_cursor, "high_watermark": watermark, "complete": complete,
    }


class UsageContractTests(unittest.TestCase):
    def setUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.addCleanup(self.directory.cleanup)
        self.path = Path(self.directory.name) / "evidence.sqlite"
        self.sink = DiskSink(self.path)
        self.source = Mock()
        self.authorize = Mock(return_value=True)
        self.consumer = adapter.UsageAdapter(self.source, self.authorize, self.sink)

    def test_case_01(self):
        records = [
            line("e1", 1, "estimated", "3.00"),
            line("m1", 2, "metered", "2.50"),
            line("s1", 3, "settled", "2.00"),
            line("s2", 4, "settled", "-0.25", adjustment_of="s1"),
            line("z1", 5, "metered", "0"),
            line("u1", 6, "metered", None, state="unknown"),
        ]
        self.source.page.side_effect = [page(records[0:2], complete=False, next_cursor="cursor-1"),
                                        page(records[2:4], complete=False, next_cursor="cursor-2"),
                                        page(records[4:6])]
        results = [self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a", project_id="project-a",
                                              publisher_id="publisher-a", limit=2, cursor=cursor) for cursor in (None, "cursor-1", "cursor-2")]
        admitted = [item for result in results for item in result["items"]]
        self.assertEqual([item["source_event_id"] for item in admitted], [item["source_event_id"] for item in records])
        self.assertEqual(adapter.basis_totals(admitted, complete=True), {
            "estimated": {"USD": {"known_subtotal": "3.00", "complete": True}},
            "metered": {"USD": {"known_subtotal": "2.50", "complete": False}},
            "settled": {"USD": {"known_subtotal": "1.75", "complete": True}},
        })
        self.assertTrue(results[-1]["complete"])
        self.assertEqual([result["next_cursor"] for result in results], ["cursor-1", "cursor-2", None])

    def test_admission_requires_verified_durable_readback(self):
        self.source.page.return_value = page([line("e1", 1, "estimated", "3.00")])
        for sink in (None, Mock(admit=Mock(return_value="receipt"), readback=Mock(return_value=None)),
                     Mock(admit=Mock(return_value="receipt"), readback=Mock(return_value={"line": "changed"}))):
            with self.subTest(sink=sink), self.assertRaises(adapter.UsageAdmissionError):
                adapter.UsageAdapter(self.source, self.authorize, sink).ingest_page(
                    tenant_id="tenant-a", product_id="product-a", project_id="project-a", publisher_id="publisher-a")
        self.assertEqual(self.authorize.call_count, 4)
        self.assertEqual(self.source.page.call_count, 2)

    def test_cross_project_line_refused_before_admission(self):
        foreign = page([line("e1", 1, "estimated", "3.00", project="project-b")])
        self.source.page.return_value = foreign
        with self.assertRaises(adapter.UsageAdmissionError):
            self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a",
                                      project_id="project-a", publisher_id="publisher-a")
        self.source.page.return_value = copy.deepcopy(foreign)
        self.source.page.return_value["items"][0]["project_id"] = "project-a"
        self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a",
                                  project_id="project-a", publisher_id="publisher-a")

    def test_case_02(self):
        project_page = page([line("a1", 1, "estimated", "3.00")])
        tenant_page = page([line("x1", 2, "metered", "1.25", project=None)], project=None)
        foreign_page = page([line("b1", 3, "metered", "9.00", project="project-b")])
        self.source.page.side_effect = [project_page, tenant_page, foreign_page, project_page]
        project = self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a", project_id="project-a", publisher_id="publisher-a")
        tenant = self.consumer.ingest_page(
            tenant_id="tenant-a", product_id=None, project_id=None, publisher_id="publisher-a", source_stream="tenant-reconciliation"
        )
        self.assertEqual([item["line_id"] for item in project["items"]], ["a1"])
        self.assertEqual([item["line_id"] for item in tenant["items"]], ["x1"])
        with self.assertRaises(adapter.UsageAdmissionError):
            self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a", project_id="project-a", publisher_id="publisher-a")
        self.authorize.side_effect = [True, False]
        with self.assertRaises(adapter.UsageAdmissionError):
            self.consumer.ingest_page(tenant_id="tenant-a", product_id="product-a", project_id="project-a", publisher_id="publisher-a")
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence").fetchone()[0], 2)

    def test_case_03(self):
        old_first = page([line("e1", 1, "estimated", "3.00"), line("m1", 2, "metered", "2.50")],
                         complete=False, next_cursor="old-1")
        old_last = page([line("s1", 3, "settled", "2.00"), line("s2", 4, "settled", "-0.25", adjustment_of="s1")])
        empty = page([], complete=False, next_cursor="new-1", watermark=12)
        correction = page([line("s3", 9, "settled", "0.50", adjustment_of="s1")], watermark=12)
        self.source.page.side_effect = [old_first, old_first, old_last, empty, correction]

        def ingest(consumer, cursor=None):
            return consumer.ingest_page(
                tenant_id="tenant-a", product_id="product-a", project_id="project-a",
                publisher_id="publisher-a", limit=2, cursor=cursor,
            )

        first = ingest(self.consumer)
        restarted = adapter.UsageAdapter(self.source, self.authorize, DiskSink(self.path))
        replay = ingest(restarted)
        self.assertEqual(first, replay)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence").fetchone()[0], 2)
        last = ingest(restarted, "old-1")
        old_lines = first["items"] + last["items"]
        self.assertEqual(adapter.basis_totals(old_lines, complete=True)["settled"]["USD"]["known_subtotal"], "1.75")
        no_items = ingest(restarted)
        self.assertFalse(no_items["complete"])
        self.assertEqual((no_items["items"], no_items["next_cursor"]), ([], "new-1"))
        newer = ingest(restarted, "new-1")
        self.assertEqual(adapter.basis_totals(old_lines + newer["items"], complete=True)["settled"]["USD"]["known_subtotal"], "2.25")
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence").fetchone()[0], 5)

    def test_lost_acknowledgement_conflict_and_cross_basis_adjustment_fail(self):
        original = page([line("s1", 3, "settled", "2.00"), line("s2", 4, "settled", "-0.25", adjustment_of="s1")])
        self.source.page.return_value = original
        args = dict(tenant_id="tenant-a", product_id="product-a", project_id="project-a", publisher_id="publisher-a")
        self.consumer.ingest_page(**args)
        self.source.page.return_value = copy.deepcopy(original)
        self.source.page.return_value["items"][1]["amount"] = "0.50"
        with self.assertRaises(adapter.UsageAdmissionError):
            adapter.UsageAdapter(self.source, self.authorize, DiskSink(self.path)).ingest_page(**args)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence").fetchone()[0], 2)
        invalid = page([line("m1", 1, "metered", "1.00"), line("s3", 2, "settled", "0.50", adjustment_of="m1")])
        self.source.page.return_value = invalid
        with self.assertRaises(adapter.UsageAdmissionError):
            self.consumer.ingest_page(**args)
        with sqlite3.connect(self.path) as connection:
            self.assertEqual(connection.execute("SELECT count(*) FROM evidence").fetchone()[0], 2)


if __name__ == "__main__":
    unittest.main()
