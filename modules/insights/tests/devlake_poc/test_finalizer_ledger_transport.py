"""Exercise protected ledger updates without passing record bytes through argv."""

import copy
import json
import stat
import subprocess
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


class FinalizerLedgerTransportTests(CleanupFixture):
    def setUp(self):
        super().setUp()
        self.payload_paths = []
        self.payload_sizes = []

    def transport(self, label, service, operation, *arguments):
        if (service, operation) == ("dynamodb", "update-item"):
            subprocess.run(["/usr/bin/true", *arguments], check=True, timeout=10)
            parameter = arguments[arguments.index("--expression-attribute-values") + 1]
            if not parameter.startswith("file://"):
                return self.aws(label, service, operation, *arguments)
            path = Path(parameter.removeprefix("file://"))
            self.assertTrue(path.is_absolute())
            self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
            self.payload_paths.append(path)
            self.payload_sizes.append(path.stat().st_size)
            self.assertLessEqual(path.stat().st_size, self.finalize.MAX_LEDGER_UPDATE_BYTES)
            self.assertLess(max(len(argument.encode()) for argument in arguments), 4096)
            self.assertEqual(label, "fixture")
            self.assertEqual(arguments[arguments.index("--table-name") + 1], "protected-ledger")
            self.assertEqual(json.loads(arguments[arguments.index("--key") + 1]), {"pilot_id": {"S": self.pilot}})
            self.assertEqual(arguments[arguments.index("--condition-expression") + 1], "#record = :previous")
            self.assertEqual(arguments[arguments.index("--update-expression") + 1], "SET #record = :next")
        return self.aws(label, service, operation, *arguments)

    def test_maximum_registry_baseline_survives_cleanup_interruption_and_retry(self):
        self.add_worker()
        for images in self.images.values():
            images.update({f"release-{index:03}-" + "x" * 288: "sha256:" + "d" * 64 for index in range(255)})
            images.pop("previous-good", None)
        self.interrupted = 1
        with mock.patch.object(self.finalize, "aws", self.transport):
            with self.assertRaisesRegex(ValueError, "response lost"):
                self.artifacts.run("manual", "failure")
            baseline = copy.deepcopy(self.record["foreign_registry_baseline"])
            self.assertEqual(baseline["status"], "observed")
            self.assertEqual({len(tags) for tags in baseline["repositories"].values()}, {255})
            self.artifacts.run("manual")
            self.artifacts.run("manual")
        self.assertEqual(self.record["foreign_registry_baseline"], baseline)
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.deletions, [(component, self.revision + "-" + component) for component in ("api", "worker")])
        self.assertGreater(max(self.payload_sizes), 128 * 1024)
        self.assertTrue(all(not path.exists() for path in self.payload_paths))

    def test_stale_update_is_rejected_and_private_file_is_removed(self):
        scope, previous, record = self.finalize.get_registered("finalizer")
        self.record["probes"]["concurrent"] = "preserved"
        with mock.patch.object(self.finalize, "aws", self.transport), self.assertRaisesRegex(ValueError, "concurrent ledger"):
            self.finalize.save(scope, previous, record)
        self.assertEqual(self.record["probes"], {"concurrent": "preserved"})
        self.assertEqual(len(self.payload_paths), 1)
        self.assertFalse(self.payload_paths[0].exists())

    def test_private_file_is_removed_after_transport_failure(self):
        scope, previous, record = self.finalize.get_registered("finalizer")

        def rejected(label, service, operation, *arguments):
            self.transport(label, service, operation, *arguments)
            raise OSError("lost update acknowledgement")

        with mock.patch.object(self.finalize, "aws", rejected), self.assertRaises(OSError):
            self.finalize.save(scope, previous, record)
        self.assertEqual(len(self.payload_paths), 1)
        self.assertFalse(self.payload_paths[0].exists())

    def test_oversized_record_refuses_before_transport(self):
        scope, previous, record = self.finalize.get_registered("finalizer")
        record["oversized"] = "x" * (400 * 1024)
        for old, updated in ((previous, record), (json.dumps(record), json.loads(previous))):
            with mock.patch.object(self.finalize, "aws") as transport, self.assertRaisesRegex(ValueError, "ledger item"):
                self.finalize.save(scope, old, updated)
            transport.assert_not_called()

    def test_previous_bytes_are_preserved_without_recanonicalizing_the_condition(self):
        scope, _, record = self.finalize.get_registered("finalizer")
        previous = json.dumps(record, indent=2)
        following = copy.deepcopy(record)
        following["probes"]["manual"] = {"status": "pending"}
        paths = []

        def read_payload(label, service, operation, *arguments):
            parameter = arguments[arguments.index("--expression-attribute-values") + 1]
            path = Path(parameter.removeprefix("file://"))
            paths.append(path)
            values = json.loads(path.read_bytes())
            self.assertEqual(values[":previous"]["S"], previous)
            self.assertEqual(values[":next"]["S"], json.dumps(following, sort_keys=True))

        with mock.patch.object(self.finalize, "aws", read_payload):
            self.finalize.save(scope, previous, following)
        self.assertEqual(len(paths), 1)
        self.assertFalse(paths[0].exists())

    def test_update_bound_refuses_before_creating_a_file_or_calling_transport(self):
        scope, previous, record = self.finalize.get_registered("finalizer")
        with mock.patch.object(self.finalize, "MAX_LEDGER_UPDATE_BYTES", 1), \
                mock.patch.object(self.finalize.tempfile, "NamedTemporaryFile") as temporary, \
                mock.patch.object(self.finalize, "aws") as transport, \
                self.assertRaisesRegex(ValueError, "transport bound"):
            self.finalize.save(scope, previous, record)
        temporary.assert_not_called()
        transport.assert_not_called()
