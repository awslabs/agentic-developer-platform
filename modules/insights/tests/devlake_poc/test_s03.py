import importlib.util
import json
import os
import re
import sys
import subprocess
import tempfile
import unittest
from pathlib import Path


ROOT = Path(__file__).resolve().parents[4]
BUILD = ROOT / "modules/connectors/devlake/scripts/build.py"
WORKER = ROOT / "modules/insights/poc/devlake/cmd/collector-worker"


def test_normalization():
    backend_path = os.environ.get("DEVLAKE_S03_BACKEND")
    go_binary = os.environ.get("DEVLAKE_S03_GO_BINARY")
    if not backend_path and not go_binary:
        raise unittest.SkipTest("local selector requires DEVLAKE_S03_BACKEND and DEVLAKE_S03_GO_BINARY")
    if not backend_path or not go_binary:
        raise AssertionError("both pinned backend and Go 1.26 binary are required")
    backend = Path(backend_path).resolve()
    go = Path(go_binary).resolve()
    lock = json.loads((BUILD.parent.parent / "source-lock.json").read_text())
    manifest = json.loads((backend / "adp/source-manifest.json").read_text())
    if manifest["upstream"] != lock["upstream"] or manifest["toolchain"] != lock["toolchain"]:
        raise AssertionError("backend does not match the pinned DevLake source lock")
    for name in ("domain_query.go", "domain_query_test.go", "scenario_normalization_test.go"):
        staged = backend / "cmd/adp-collector-worker/internal/collection" / name
        if staged.read_bytes() != (WORKER / "internal/collection" / name).read_bytes():
            raise AssertionError(f"pinned worker has stale {name}")
    version = subprocess.run([str(go), "version"], check=True, capture_output=True, text=True, timeout=15)
    if f"go{lock['toolchain'][2:]} " not in version.stdout:
        raise AssertionError("Go binary differs from the source lock")
    result = subprocess.run(
        [str(go), "test", "-mod=readonly", "./cmd/adp-collector-worker/internal/collection",
         "-json", "-run", "^TestSCN02Normalization$", "-count=1"],
        cwd=backend, env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True, text=True, timeout=120)
    if result.returncode != 0:
        raise AssertionError((result.stdout + result.stderr)[-2000:])
    try:
        events = [json.loads(line) for line in result.stdout.splitlines()]
    except ValueError as error:
        raise AssertionError("S03 normalization Go test did not run") from error
    if not any(event.get("Action") == "pass" and event.get("Test") == "TestSCN02Normalization"
               for event in events):
        raise AssertionError("S03 normalization Go test did not run")


SCENARIO_TESTS = {
    "backfill": ("TestCollectedDomainTwoToolFitAndNativeMetricOracle", "domain_query_test.go",
                 "test_seal_is_atomic_checkpointed_and_preserves_exact_bytes"),
    "incremental_replay": ("TestPersistedIncrementalPlansFromSealedHistoryWithoutAdvancingCursor",
                           "incremental_checkpoint_test.go",
                           "test_non_native_removal_empty_result_and_checkpoint_recovery"),
}


def _local_scenario(name):
    keys = ("DEVLAKE_S03_BACKEND", "DEVLAKE_S03_GO_BINARY", "DEVLAKE_S03_POSTGRES_DSN",
            "DEVLAKE_S03_CUSTOMIZATION", "DEVLAKE_S03_DISPOSABLE_DB_ACK")
    configured = {key: os.environ.get(key) for key in keys}
    if not any(configured.values()):
        raise unittest.SkipTest("S03 local integration requires pinned Go and disposable PostgreSQL")
    if (not all(configured.values()) or configured["DEVLAKE_S03_DISPOSABLE_DB_ACK"] != "disposable-fixture" or
            not re.fullmatch(r"[0-9a-f]{40}", configured["DEVLAKE_S03_CUSTOMIZATION"])):
        raise AssertionError("S03 local integration needs complete pins and disposable database consent")
    backend = Path(configured["DEVLAKE_S03_BACKEND"]).resolve(strict=True)
    go_binary = Path(configured["DEVLAKE_S03_GO_BINARY"]).resolve(strict=True)
    lock = json.loads((BUILD.parent.parent / "source-lock.json").read_text())
    manifest = json.loads((backend / "adp/source-manifest.json").read_text())
    if (manifest.get("component") != "worker" or manifest.get("upstream") != lock["upstream"] or
            manifest.get("toolchain") != lock["toolchain"] or
            manifest.get("customization_commit") != configured["DEVLAKE_S03_CUSTOMIZATION"]):
        raise AssertionError("S03 backend differs from the pinned worker source")
    go_test, test_file, sql_test = SCENARIO_TESTS[name]
    staged = backend / "cmd/adp-collector-worker/internal/collection" / test_file
    if staged.read_bytes() != (WORKER / "internal/collection" / test_file).read_bytes():
        raise AssertionError("S03 backend has stale scenario code")
    if name == "incremental_replay":
        worker_test = backend / "cmd/adp-collector-worker/internal/worker/recovery_test.go"
        if worker_test.read_bytes() != (WORKER / "internal/worker/recovery_test.go").read_bytes():
            raise AssertionError("S03 backend has stale recovery scenario code")
    version = subprocess.run([str(go_binary), "version"], capture_output=True, text=True,
                             check=True, timeout=15)
    if f" {lock['toolchain']} " not in version.stdout:
        raise AssertionError("S03 Go binary differs from the source lock")
    go_result = subprocess.run(
        [str(go_binary), "test", "-mod=readonly", "./cmd/adp-collector-worker/internal/collection",
         "-json", "-run", "^" + go_test + "$", "-count=1"],
        cwd=backend, env={**os.environ, "GOTOOLCHAIN": "local"},
        capture_output=True, timeout=180)
    if go_result.returncode:
        raise AssertionError("packaged S03 source scenario failed")
    try:
        events = [json.loads(line) for line in go_result.stdout.splitlines()]
    except (UnicodeError, ValueError) as error:
        raise AssertionError("packaged S03 source scenario has no verified Go test") from error
    if not any(event.get("Action") == "pass" and event.get("Test") == go_test for event in events):
        raise AssertionError("packaged S03 source scenario has no verified Go test")
    sql_result = subprocess.run(
        [sys.executable, "-m", "unittest", "-q",
         "modules.insights.tests.devlake_poc.test_collection_schema_postgres.CollectionSchemaPostgresTest." + sql_test],
        cwd=ROOT, env={**os.environ, "DEVLAKE_POSTGRES_DSN": configured["DEVLAKE_S03_POSTGRES_DSN"]},
        capture_output=True, timeout=180)
    if sql_result.returncode or b"skipped=" in sql_result.stderr:
        raise AssertionError("S03 disposable SQL scenario failed or was skipped")
    if name == "incremental_replay":
        recovery_test = "TestCommittedReceiptAfterLostAcknowledgementDoesNotReopenCell"
        recovered = subprocess.run(
            [str(go_binary), "test", "-mod=readonly", "./cmd/adp-collector-worker/internal/worker",
             "-json", "-run", "^" + recovery_test + "$", "-count=1"],
            cwd=backend, env={**os.environ, "GOTOOLCHAIN": "local"}, capture_output=True, timeout=180)
        if recovered.returncode:
            raise AssertionError("packaged S03 acknowledgement recovery scenario failed")
        try:
            events = [json.loads(line) for line in recovered.stdout.splitlines()]
        except (UnicodeError, ValueError) as error:
            raise AssertionError("packaged S03 acknowledgement recovery has no verified Go test") from error
        if not any(event.get("Action") == "pass" and event.get("Test") == recovery_test for event in events):
            raise AssertionError("packaged S03 acknowledgement recovery has no verified Go test")


def test_backfill():
    _local_scenario("backfill")


def test_incremental_replay():
    _local_scenario("incremental_replay")


class WorkerPackagingTest(unittest.TestCase):
    def test_normalization(self):
        test_normalization()

    def test_worker_build_stages_admission_helper(self):
        spec = importlib.util.spec_from_file_location("devlake_build", BUILD)
        builder = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(builder)
        with tempfile.TemporaryDirectory() as temporary:
            destination = Path(temporary)
            (destination / "backend").mkdir()
            for name in ("LICENSE", "NOTICE"):
                (destination / name).write_text("test-only\n")
            builder.stage(json.loads((BUILD.parent.parent / "source-lock.json").read_text()),
                          destination, "a" * 40, "worker")
            package = destination / "backend/cmd/adp-collector-worker"
            self.assertEqual((package / "internal/worker/runtime.go").read_bytes(),
                             (WORKER / "internal/worker/runtime.go").read_bytes())
            self.assertEqual((package / "internal/worker/gateway.go").read_bytes(),
                             (WORKER / "internal/worker/gateway.go").read_bytes())
            self.assertEqual((package / "internal/worker/recovery_test.go").read_bytes(),
                             (WORKER / "internal/worker/recovery_test.go").read_bytes())
            self.assertEqual((package / "internal/sourceapi/records.go").read_bytes(),
                             (BUILD.parent.parent / "sourceapi/records.go").read_bytes())
            self.assertEqual((package / "internal/collection/admission.go").read_bytes(),
                             (WORKER / "internal/collection/admission.go").read_bytes())
            self.assertEqual((package / "internal/collection/generation.go").read_bytes(),
                             (WORKER / "internal/collection/generation.go").read_bytes())
            self.assertEqual((package / "internal/collection/batch.go").read_bytes(),
                             (WORKER / "internal/collection/batch.go").read_bytes())
            self.assertEqual((package / "internal/collection/incremental.go").read_bytes(),
                             (WORKER / "internal/collection/incremental.go").read_bytes())
            self.assertEqual((package / "internal/collection/sealed_readback.go").read_bytes(),
                             (WORKER / "internal/collection/sealed_readback.go").read_bytes())
            self.assertEqual((package / "internal/collection/domain_query.go").read_bytes(),
                             (WORKER / "internal/collection/domain_query.go").read_bytes())
            self.assertEqual((package / "internal/collection/incremental_checkpoint.go").read_bytes(),
                             (WORKER / "internal/collection/incremental_checkpoint.go").read_bytes())
            self.assertEqual((package / "internal/collection/scenario_normalization_test.go").read_bytes(),
                             (WORKER / "internal/collection/scenario_normalization_test.go").read_bytes())
            self.assertIn('"github.com/apache/devlake/cmd/adp-collector-worker/internal/collection"',
                          (package / "main.go").read_text())


class S03SelectorContractTests(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory()
        self.addCleanup(self.temporary.cleanup)
        self.backend = Path(self.temporary.name) / "backend"
        self.backend.mkdir()
        self.go_binary = Path(self.temporary.name) / "go"
        self.go_binary.write_text("test-only\n")
        self.revision = "a" * 40
        lock = json.loads((BUILD.parent.parent / "source-lock.json").read_text())
        assets = self.backend / "adp"
        assets.mkdir()
        (assets / "source-manifest.json").write_text(json.dumps({
            "component": "worker", "upstream": lock["upstream"],
            "toolchain": lock["toolchain"], "customization_commit": self.revision}))
        staged = self.backend / "cmd/adp-collector-worker/internal/collection"
        staged.mkdir(parents=True)
        files = {"domain_query.go", "scenario_normalization_test.go"} | {
            item[1] for item in SCENARIO_TESTS.values()}
        for test_file in files:
            (staged / test_file).write_bytes((WORKER / "internal/collection" / test_file).read_bytes())
        worker_tests = self.backend / "cmd/adp-collector-worker/internal/worker"
        worker_tests.mkdir(parents=True)
        (worker_tests / "recovery_test.go").write_bytes((WORKER / "internal/worker/recovery_test.go").read_bytes())
        self.config = {"DEVLAKE_S03_BACKEND": str(self.backend),
                       "DEVLAKE_S03_GO_BINARY": str(self.go_binary),
                       "DEVLAKE_S03_POSTGRES_DSN": "disposable-fixture-dsn",
                       "DEVLAKE_S03_CUSTOMIZATION": self.revision,
                       "DEVLAKE_S03_DISPOSABLE_DB_ACK": "disposable-fixture"}
        self.calls = []

    def run_process(self, arguments, **options):
        from types import SimpleNamespace

        self.calls.append((arguments, options))
        output = ("go version go1.26.0 linux/amd64" if arguments[1] == "version" else
                  json.dumps({"Action": "pass", "Test": arguments[-2].strip("^$")}).encode())
        return SimpleNamespace(returncode=0, stdout=output, stderr=b"")

    def test_each_selector_runs_pinned_go_and_disposable_sql_checks(self):
        from unittest.mock import patch

        for name, (go_test, _, sql_test) in SCENARIO_TESTS.items():
            self.calls.clear()
            with self.subTest(name=name), patch.dict(os.environ, self.config), patch.object(
                    subprocess, "run", side_effect=self.run_process):
                _local_scenario(name)
            self.assertEqual(len(self.calls), 4 if name == "incremental_replay" else 3)
            self.assertEqual(self.calls[1][0][-3:], ["-run", "^" + go_test + "$", "-count=1"])
            self.assertIn(sql_test, self.calls[2][0][-1])
            self.assertEqual(self.calls[2][1]["env"]["DEVLAKE_POSTGRES_DSN"], "disposable-fixture-dsn")
            if name == "incremental_replay":
                self.assertEqual(self.calls[3][0][-3:], ["-run",
                    "^TestCommittedReceiptAfterLostAcknowledgementDoesNotReopenCell$", "-count=1"])

    def test_normalization_requires_a_matching_go_test_result(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        config = {key: self.config[key] for key in ("DEVLAKE_S03_BACKEND", "DEVLAKE_S03_GO_BINARY")}

        def run(arguments, **options):
            result = self.run_process(arguments, **options)
            if len(self.calls) == 2 and not emit_result:
                return SimpleNamespace(returncode=0, stdout=b'{"Action":"pass"}', stderr=b"")
            if len(self.calls) == 2:
                return SimpleNamespace(returncode=0, stdout=b'{"Action":"pass","Test":"TestSCN02Normalization"}', stderr=b"")
            return result

        for emit_result in (True, False):
            self.calls.clear()
            with self.subTest(emit_result=emit_result), patch.dict(os.environ, config, clear=True), \
                    patch.object(subprocess, "run", side_effect=run):
                if emit_result:
                    test_normalization()
                else:
                    with self.assertRaisesRegex(AssertionError, "did not run"):
                        test_normalization()
            self.assertEqual(len(self.calls), 2)

    def test_absent_or_incomplete_private_configuration_never_executes(self):
        from unittest.mock import patch

        with patch.dict(os.environ, {}, clear=True), patch.object(subprocess, "run") as runner:
            with self.assertRaises(unittest.SkipTest):
                test_backfill()
            runner.assert_not_called()
        for missing in ("DEVLAKE_S03_POSTGRES_DSN", "DEVLAKE_S03_CUSTOMIZATION",
                        "DEVLAKE_S03_DISPOSABLE_DB_ACK"):
            with self.subTest(missing=missing), patch.dict(os.environ, {**self.config, missing: ""}, clear=True), \
                    patch.object(subprocess, "run") as runner:
                with self.assertRaisesRegex(AssertionError, "complete pins"):
                    test_incremental_replay()
                runner.assert_not_called()

    def test_changed_backend_or_scenario_refuses_before_execution(self):
        from unittest.mock import patch

        paths = (self.backend / "adp/source-manifest.json",
                 self.backend / "cmd/adp-collector-worker/internal/collection/domain_query_test.go")
        for path in paths:
            previous = path.read_bytes()
            path.write_bytes(b"changed")
            with self.subTest(path=path), patch.dict(os.environ, self.config), \
                    patch.object(subprocess, "run") as runner:
                with self.assertRaises((ValueError, AssertionError)):
                    test_backfill()
                runner.assert_not_called()
            path.write_bytes(previous)

    def test_zero_exit_without_matching_go_test_cannot_pass(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        def missing(arguments, **options):
            result = self.run_process(arguments, **options)
            return SimpleNamespace(returncode=0, stderr=b"", stdout=b'{"Action":"pass"}') if \
                len(self.calls) == 2 else result

        with patch.dict(os.environ, self.config), patch.object(subprocess, "run", side_effect=missing):
            with self.assertRaisesRegex(AssertionError, "no verified Go test"):
                test_backfill()
        self.assertEqual(len(self.calls), 2)

    def test_failed_go_or_skipped_sql_cannot_pass(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        for failing_call, response in ((2, SimpleNamespace(returncode=1, stderr=b"", stdout=b"")),
                                       (3, SimpleNamespace(returncode=0, stderr=b"OK (skipped=1)", stdout=b""))):
            self.calls.clear()

            def run(arguments, **options):
                result = self.run_process(arguments, **options)
                return response if len(self.calls) == failing_call else result

            with self.subTest(call=failing_call), patch.dict(os.environ, self.config), \
                    patch.object(subprocess, "run", side_effect=run):
                with self.assertRaisesRegex(AssertionError, "scenario failed|failed or was skipped"):
                    test_incremental_replay()
