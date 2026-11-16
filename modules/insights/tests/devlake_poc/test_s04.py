"""Pinned local S04 contracts; deployed admission still requires separate live proof."""

import json
import os
import re
import subprocess
import sys
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
WORKER = ROOT / "modules/insights/poc/devlake/cmd/collector-worker/internal/collection"
LOCK = ROOT / "modules/connectors/devlake/source-lock.json"
SQL_TEST = "modules.insights.tests.devlake_poc.test_collection_schema_postgres.CollectionSchemaPostgresTest"
GO_TESTS = {
    "admission": ("TestMapPreparedObservationsPinsNativeBytesAndVersions",
                  "TestSealPreparedBatchUsesExactBytesAndTwoSourceAuthority"),
    "scope_and_gaps": ("TestMapPreparedObservationsRejectsWrongSourceAndModifiedBatch",
                       "TestTwoSourcePagesAndSealRejectCollisionsAndStaleWork"),
    "durable_replay": ("TestSealReadbackReplayAndEdits",
                       "TestPersistedIncrementalPlansFromSealedHistoryWithoutAdvancingCursor"),
}
SQL_TESTS = {
    "admission": "test_seal_is_atomic_checkpointed_and_preserves_exact_bytes",
    "scope_and_gaps": "test_bad_digest_duplicate_or_foreign_identity_never_seals",
    "durable_replay": "test_non_native_removal_empty_result_and_checkpoint_recovery",
}
TEST_FILES = {
    "TestMapPreparedObservationsPinsNativeBytesAndVersions": "observation_test.go",
    "TestSealPreparedBatchUsesExactBytesAndTwoSourceAuthority": "seal_test.go",
    "TestMapPreparedObservationsRejectsWrongSourceAndModifiedBatch": "observation_test.go",
    "TestTwoSourcePagesAndSealRejectCollisionsAndStaleWork": "negative_path_test.go",
    "TestSealReadbackReplayAndEdits": "seal_test.go",
    "TestPersistedIncrementalPlansFromSealedHistoryWithoutAdvancingCursor": "incremental_checkpoint_test.go",
}


def _scenario(name):
    keys = ("DEVLAKE_S04_BACKEND", "DEVLAKE_S04_GO_BINARY", "DEVLAKE_S04_POSTGRES_DSN",
            "DEVLAKE_S04_CUSTOMIZATION", "DEVLAKE_S04_DISPOSABLE_DB_ACK")
    configured = {key: os.environ.get(key) for key in keys}
    if not any(configured.values()):
        raise unittest.SkipTest("S04 local integration requires a pinned backend, Go and disposable PostgreSQL")
    if (not all(configured.values()) or configured["DEVLAKE_S04_DISPOSABLE_DB_ACK"] != "disposable-fixture" or
            not re.fullmatch(r"[0-9a-f]{40}", configured["DEVLAKE_S04_CUSTOMIZATION"])):
        raise AssertionError("S04 local integration needs complete pins and disposable database consent")
    backend = Path(configured["DEVLAKE_S04_BACKEND"]).resolve(strict=True)
    go_binary = Path(configured["DEVLAKE_S04_GO_BINARY"]).resolve(strict=True)
    lock = json.loads(LOCK.read_text())
    manifest = json.loads((backend / "adp/source-manifest.json").read_text())
    if (manifest.get("component") != "worker" or manifest.get("upstream") != lock["upstream"] or
            manifest.get("toolchain") != lock["toolchain"] or
            manifest.get("customization_commit") != configured["DEVLAKE_S04_CUSTOMIZATION"]):
        raise AssertionError("S04 backend differs from the pinned worker source")
    for filename in {TEST_FILES[test] for test in GO_TESTS[name]}:
        staged = backend / "cmd/adp-collector-worker/internal/collection" / filename
        if staged.read_bytes() != (WORKER / filename).read_bytes():
            raise AssertionError("S04 backend has stale scenario code")
    version = subprocess.run([str(go_binary), "version"], capture_output=True, text=True,
                             check=True, timeout=15)
    if f" {lock['toolchain']} " not in version.stdout:
        raise AssertionError("S04 Go binary differs from the source lock")
    go_result = subprocess.run(
        [str(go_binary), "test", "-mod=readonly", "./cmd/adp-collector-worker/internal/collection",
         "-json", "-run", "^(" + "|".join(GO_TESTS[name]) + ")$", "-count=1"],
        cwd=backend, env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True, timeout=180)
    if go_result.returncode:
        raise AssertionError("packaged S04 source scenario failed")
    try:
        events = [json.loads(line) for line in go_result.stdout.splitlines()]
    except (UnicodeError, ValueError) as error:
        raise AssertionError("packaged S04 source scenario has no verified Go tests") from error
    passed = {event.get("Test") for event in events if event.get("Action") == "pass"}
    if not set(GO_TESTS[name]) <= passed:
        raise AssertionError("packaged S04 source scenario has no verified Go tests")
    sql_result = subprocess.run(
        [sys.executable, "-m", "unittest", "-q", f"{SQL_TEST}.{SQL_TESTS[name]}"],
        cwd=ROOT, env={**os.environ, "DEVLAKE_POSTGRES_DSN": configured["DEVLAKE_S04_POSTGRES_DSN"]},
        capture_output=True, timeout=180)
    if sql_result.returncode or b"skipped=" in sql_result.stderr:
        raise AssertionError("S04 disposable SQL scenario failed or was skipped")


def test_admission():
    _scenario("admission")


def test_scope_and_gaps():
    _scenario("scope_and_gaps")


def test_durable_replay():
    _scenario("durable_replay")


class S04SelectorContractTests(unittest.TestCase):
    def setUp(self):
        from tempfile import TemporaryDirectory

        self.temporary = TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.backend = Path(self.temporary.name) / "backend"
        self.backend.mkdir()
        self.go_binary = Path(self.temporary.name) / "go"
        self.go_binary.write_text("test-only\n")
        lock = json.loads(LOCK.read_text())
        self.revision = "a" * 40
        assets = self.backend / "adp"
        assets.mkdir()
        (assets / "source-manifest.json").write_text(json.dumps({
            "component": "worker", "upstream": lock["upstream"],
            "toolchain": lock["toolchain"], "customization_commit": self.revision}))
        collection = self.backend / "cmd/adp-collector-worker/internal/collection"
        collection.mkdir(parents=True)
        for filename in set(TEST_FILES.values()):
            (collection / filename).write_bytes((WORKER / filename).read_bytes())
        self.env = {"DEVLAKE_S04_BACKEND": str(self.backend),
                    "DEVLAKE_S04_GO_BINARY": str(self.go_binary),
                    "DEVLAKE_S04_POSTGRES_DSN": "fixture-only-dsn",
                    "DEVLAKE_S04_CUSTOMIZATION": self.revision,
                    "DEVLAKE_S04_DISPOSABLE_DB_ACK": "disposable-fixture"}
        self.calls = []

    def process(self, arguments, **options):
        from types import SimpleNamespace

        self.calls.append((arguments, options))
        output = ("go version go1.26.0 linux/amd64" if arguments[1] == "version" else
                  b"\n".join(json.dumps({"Action": "pass", "Test": name}).encode() for name in
                             arguments[-2].strip("^()$").split("|")))
        return SimpleNamespace(returncode=0, stdout=output, stderr=b"")

    def test_each_selector_runs_pinned_go_and_disposable_sql_oracles(self):
        from unittest.mock import patch

        for name in GO_TESTS:
            self.calls.clear()
            with self.subTest(name=name), patch.dict(os.environ, self.env), patch.object(
                    subprocess, "run", side_effect=self.process):
                _scenario(name)
            self.assertEqual(len(self.calls), 3)
            self.assertEqual(self.calls[1][0][-3:],
                             ["-run", "^(" + "|".join(GO_TESTS[name]) + ")$", "-count=1"])
            self.assertIn(f"{SQL_TEST}.{SQL_TESTS[name]}", self.calls[2][0])
            self.assertEqual(self.calls[2][1]["env"]["DEVLAKE_POSTGRES_DSN"], "fixture-only-dsn")

    def test_absent_or_partial_private_configuration_cannot_run(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run") as runner:
            with self.assertRaises(unittest.SkipTest):
                test_admission()
            runner.assert_not_called()
        for missing in ("DEVLAKE_S04_POSTGRES_DSN", "DEVLAKE_S04_DISPOSABLE_DB_ACK"):
            with self.subTest(missing=missing), patch.dict(os.environ, {**self.env, missing: ""}, clear=True), \
                    patch.object(subprocess, "run") as runner:
                with self.assertRaisesRegex(AssertionError, "complete pins"):
                    test_admission()
                runner.assert_not_called()

    def test_changed_scenario_or_source_manifest_refuses_before_execution(self):
        from unittest.mock import patch

        staged = self.backend / "cmd/adp-collector-worker/internal/collection/observation_test.go"
        manifest = self.backend / "adp/source-manifest.json"
        for path, contents in ((staged, b"changed"), (manifest, b"{}")):
            before = path.read_bytes()
            path.write_bytes(contents)
            with self.subTest(path=path), patch.dict(os.environ, self.env), \
                    patch.object(subprocess, "run") as runner:
                with self.assertRaisesRegex(AssertionError, "stale scenario|differs from the pinned"):
                    test_admission()
                runner.assert_not_called()
            path.write_bytes(before)

    def test_zero_exit_without_every_named_go_test_never_succeeds(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        def missing(arguments, **options):
            result = self.process(arguments, **options)
            return SimpleNamespace(returncode=0, stderr=b"", stdout=b'{"Action":"pass"}') if \
                len(self.calls) == 2 else result

        with patch.dict(os.environ, self.env), patch.object(subprocess, "run", side_effect=missing):
            with self.assertRaisesRegex(AssertionError, "no verified Go tests"):
                test_admission()
        self.assertEqual(len(self.calls), 2)

    def test_failed_go_or_skipped_sql_never_succeeds(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        for failed_call, response in ((2, SimpleNamespace(returncode=1, stderr=b"", stdout=b"")),
                                      (3, SimpleNamespace(returncode=0, stderr=b"OK (skipped=1)", stdout=b""))):
            calls = 0

            def fail(arguments, **options):
                nonlocal calls
                calls += 1
                return response if calls == failed_call else self.process(arguments, **options)

            with self.subTest(call=failed_call), patch.dict(os.environ, self.env), \
                    patch.object(subprocess, "run", side_effect=fail):
                with self.assertRaisesRegex(AssertionError, "failed or was skipped|scenario failed"):
                    test_admission()
