"""Exercise immutable S3 checkpoint transport through real campaign CLI processes."""

import hashlib
import json
import os
import stat
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path


SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake" / "checkpoint_store.py"
FAKE_BOTO3 = '''import io
import os
from pathlib import Path

class MissingKey(Exception):
    response = {"Error": {"Code": "NoSuchKey"}}

class Client:
    def path(self, key):
        return Path(os.environ["TEST_S3_ROOT"]) / key

    def put_object(self, *, Key, Body, IfNoneMatch, ServerSideEncryption, SSEKMSKeyId, **kwargs):
        path = self.path(Key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if path.exists():
            raise ValueError("immutable object already exists")
        path.write_bytes(Body)
        if os.environ.get("TEST_LOST_ACK") == "1":
            raise OSError("write acknowledged by storage only")

    def get_object(self, *, Key, **kwargs):
        if not self.path(Key).exists():
            raise MissingKey()
        return {"Body": io.BytesIO(self.path(Key).read_bytes()),
                "ServerSideEncryption": "aws:kms",
                "SSEKMSKeyId": "arn:aws:kms:us-east-1:000000000001:key/test-key"}

def client(service):
    assert service == "s3"
    return Client()
'''


class CheckpointStoreProcessTests(unittest.TestCase):
    def setUp(self):
        from modules.insights.tests.devlake_poc.test_s07 import FreshnessWindowTests

        self.write_private = FreshnessWindowTests.write_private.__get__(self)
        FreshnessWindowTests.setUp(self)
        from campaign import _digest

        self.revision = "a" * 40
        now = datetime.now(timezone.utc)
        self.start = now - timedelta(hours=4, minutes=1)
        for index, update in enumerate(self.updates):
            source_time = self.start + timedelta(hours=48 * index / 19)
            update["source_at"] = source_time.isoformat()
            self.reads[index]["read_at"] = (source_time + timedelta(minutes=14)).isoformat()
        self.write_private(self.pilot / "frozen.json", self.frozen)
        self.batches[0]["reads"] = self.reads[:2]
        self.write_private(self.pilot / "window-00.json", self.batches[0])
        self.launch["revision"] = self.revision
        self.launch["planned_start_at"] = self.start.isoformat()
        self.launch["frozen_sha256"] = _digest(self.frozen)
        for name in ("engine_until", "workflow_until", "authority_until", "expires_at"):
            self.launch[name] = (self.start + timedelta(hours=60)).isoformat()
        self.write_private(self.pilot / "launch.json", self.launch)
        self.write_private(self.pilot / "manifest.json", {
            "campaign_id": "pilot-fixture", "source_revision": self.revision})
        self.store = Path(tempfile.mkdtemp(dir=self.root))
        self.stub = Path(tempfile.mkdtemp(dir=self.root))
        (self.stub / "boto3.py").write_text(FAKE_BOTO3)
        self.config = self.root / "store.json"
        self.write_private(self.config, {
            "bucket": "test-private", "prefix": "checkpoint-test",
            "bucket_owner": "000000000001",
            "kms_key_id": "arn:aws:kms:us-east-1:000000000001:key/test-key"})
        self.environment = {**os.environ, "TEST_S3_ROOT": str(self.store),
                            "PYTHONPATH": str(self.stub)}

    def call(self, action, root, window=None):
        command = [sys.executable, str(SOURCE), action, "--config", str(self.config),
                   "--root", str(root), "--campaign-id", "pilot-fixture", "--revision", self.revision]
        if window is not None:
            command.extend(("--window", str(window)))
        return subprocess.run(command, capture_output=True, text=True, env=self.environment, check=False)

    def test_separate_process_restore_and_exact_retry(self):
        for action in ("publish-initial", "publish-batch"):
            completed = self.call(action, self.root, 0 if action == "publish-batch" else None)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        for action in ("publish-initial", "publish-batch"):
            completed = self.call(action, self.root, 0 if action == "publish-batch" else None)
            self.assertEqual(completed.returncode, 0, completed.stderr)
        next_root = Path(tempfile.mkdtemp(dir=self.root))
        next_root.chmod(0o700)
        completed = self.call("run-window", next_root, 0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads((next_root / "pilot-fixture" / "report.json").read_text())["batch_count"], 1)
        retry_root = Path(tempfile.mkdtemp(dir=self.root))
        retry_root.chmod(0o700)
        completed = self.call("run-window", retry_root, 0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual((next_root / "pilot-fixture" / "checkpoint.json").read_bytes(),
                         (retry_root / "pilot-fixture" / "checkpoint.json").read_bytes())

    def test_initial_private_input_restores_on_fresh_runner_before_source_effects(self):
        fresh = Path(tempfile.mkdtemp(dir=self.root))
        fresh.chmod(0o700)
        missing = self.call("restore-initial", fresh)
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse((fresh / "pilot-fixture" / "manifest.json").exists())

        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        wrong_revision = subprocess.run(
            [sys.executable, str(SOURCE), "restore-initial", "--config", str(self.config),
             "--root", str(fresh), "--campaign-id", "pilot-fixture", "--revision", "b" * 40],
            capture_output=True, text=True, env=self.environment, check=False)
        self.assertNotEqual(wrong_revision.returncode, 0)
        self.assertFalse((fresh / "pilot-fixture" / "manifest.json").exists())
        restored = self.call("restore-initial", fresh)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual((fresh / "pilot-fixture" / "manifest.json").read_bytes(),
                         (self.pilot / "manifest.json").read_bytes())
        self.assertEqual((fresh / "pilot-fixture" / "launch.json").read_bytes(),
                         (self.pilot / "launch.json").read_bytes())
        self.assertNotEqual(self.call("restore-initial", fresh).returncode, 0)

    def test_fixture_journal_survives_runner_loss_without_restarting_attempt(self):
        import importlib.util
        from modules.insights.tests.devlake_poc.test_s07 import FixtureInterruptionTests

        fixture = FixtureInterruptionTests("runTest")
        fixture.setUp()
        try:
            manifest = {"campaign_id": "pilot-fixture", "run_id": "123",
                        "source_revision": self.revision, "definition_revision": "b" * 40}
            self.write_private(self.pilot / "manifest.json", manifest)
            self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
            spec = importlib.util.spec_from_file_location("private_fixture_store", self.stub / "boto3.py")
            fake = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(fake)
            from modules.insights.poc.devlake import checkpoint_store

            first = Path(tempfile.mkdtemp(dir=self.root))
            second = Path(tempfile.mkdtemp(dir=self.root))
            for root in (first, second):
                root.chmod(0o700)
                self.assertEqual(self.call("restore-initial", root).returncode, 0)
            os.environ["TEST_S3_ROOT"] = str(self.store)
            self.addCleanup(os.environ.pop, "TEST_S3_ROOT", None)
            store = checkpoint_store.Store(self.config, client=fake.Client())
            lost = [False]

            def provider(method, path):
                result = fixture.api(method, path)
                if method == "POST" and path.endswith("/cancel") and not lost[0]:
                    lost[0] = True
                    raise RuntimeError("lost runner acknowledgement")
                return result

            with self.assertRaisesRegex(RuntimeError, "lost runner acknowledgement"):
                fixture.fixture.exercise(fixture.config, manifest, provider, lambda _: None,
                                         journal_path=first / "pilot-fixture" / "fixture-recovery-journal.json",
                                         journal_store=(store, "pilot-fixture", self.revision))
            before = [path for method, path in fixture.calls if method == "POST"]
            self.assertEqual(before, ["repos/aws-e/adp/actions/runs/201/cancel"])
            receipt = fixture.fixture.exercise(
                fixture.config, json.loads((second / "pilot-fixture" / "manifest.json").read_text()),
                fixture.api, lambda _: None,
                journal_path=second / "pilot-fixture" / "fixture-recovery-journal.json",
                journal_store=(checkpoint_store.Store(self.config, client=fake.Client()),
                               "pilot-fixture", self.revision))
            self.assertEqual({name: item["run_attempt"] for name, item in receipt["runs"].items()},
                             {"worker": 2, "workflow": 2})
            self.assertEqual([path for method, path in fixture.calls if method == "POST"].count(before[0]), 1)
            with self.assertRaisesRegex(ValueError, "journal|pinned"):
                store.fixture_journal("pilot-fixture", self.revision, "f" * 64)
        finally:
            fixture.doCleanups()

    def test_protected_sources_restore_private_inputs_before_observations(self):
        workflows = Path(__file__).resolve().parents[4] / ".github" / "workflows"
        for name, entrypoint in (
            ("devlake-poc-qualify.yml", "fixture_recovery.py"),
            ("devlake-poc-provider-fixture-source.yml", "provider_fixture_source.py"),
            ("devlake-poc-s09-build-source.yml", "s09_build_source.py"),
            ("devlake-poc-native-source.yml", "native_source.py"),
        ):
            text = (workflows / name).read_text()
            if name == "devlake-poc-qualify.yml":
                text = text.split("  fixture-recovery:", 1)[1].split("  window-00:", 1)[0]
            with self.subTest(workflow=name):
                restore = "checkpoint_store.py restore-" + ("final" if entrypoint == "native_source.py" else "initial")
                self.assertLess(text.index(restore), text.index(entrypoint))
                self.assertIn('$RUNNER_TEMP/campaign/$CAMPAIGN_ID/manifest.json', text)
                self.assertIn('"$INPUT_LAUNCH_MANIFEST" == */"$CAMPAIGN_ID"/manifest.json', text)
                self.assertIn('"$RUNNER_TEMP/store.json"', text)

    def test_sealed_late_retry_restores_without_reexecuting_or_rewriting(self):
        import base64
        import io
        from unittest.mock import patch
        import checkpoint_store

        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        self.assertEqual(self.call("publish-batch", self.root, 0).returncode, 0)
        first_root = Path(tempfile.mkdtemp(dir=self.root))
        self.assertEqual(self.call("run-window", first_root, 0).returncode, 0)
        sealed = next(self.store.rglob("window-00.json"))
        original = sealed.read_bytes()

        class Reader:
            class MissingKey(Exception):
                response = {"Error": {"Code": "NoSuchKey"}}

            def get_object(reader, *, Key, **kwargs):
                if not (self.store / Key).exists():
                    raise reader.MissingKey()
                return {"Body": io.BytesIO((self.store / Key).read_bytes()),
                        "ServerSideEncryption": "aws:kms",
                        "SSEKMSKeyId": "arn:aws:kms:us-east-1:000000000001:key/test-key"}

        store = checkpoint_store.Store(self.config, client=Reader())
        def late():
            return self.start + timedelta(hours=4, minutes=30)
        retry_root = Path(tempfile.mkdtemp(dir=self.root))
        with patch.object(checkpoint_store.resume_campaign, "run_window", side_effect=AssertionError("replayed")):
            result = checkpoint_store.run_window(store, retry_root, "pilot-fixture", self.revision, 0,
                                                 clock=late, sleeper=lambda _: self.fail("waited"))
        self.assertEqual(result, json.loads((first_root / "pilot-fixture" / "report.json").read_text()))
        self.assertEqual(sealed.read_bytes(), original)
        self.assertEqual((retry_root / "pilot-fixture" / "checkpoint.json").read_bytes(),
                         (first_root / "pilot-fixture" / "checkpoint.json").read_bytes())

        process_root = Path(tempfile.mkdtemp(dir=self.root))
        code = ("import json,sys; from datetime import datetime; "
                "from checkpoint_store import Store,run_window; "
                "print(json.dumps(run_window(Store(sys.argv[1]),sys.argv[2],sys.argv[3],sys.argv[4],0,"
                "clock=lambda: datetime.fromisoformat(sys.argv[5]))))")
        environment = {**self.environment,
                       "PYTHONPATH": os.pathsep.join((str(SOURCE.parent), str(self.stub)))}
        completed = subprocess.run([sys.executable, "-c", code, str(self.config), str(process_root),
                                    "pilot-fixture", self.revision, late().isoformat()],
                                   capture_output=True, text=True, env=environment, check=False)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.assertEqual(json.loads(completed.stdout), result)
        self.assertEqual(sealed.read_bytes(), original)

        batch = next(self.store.rglob("batch-00.json"))
        changed = json.loads(batch.read_bytes())
        changed["files"]["window-00.json"] = base64.b64encode(b"{}").decode()
        batch.write_bytes(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
        with self.assertRaisesRegex(ValueError, "sealed batch or checkpoint differs"):
            checkpoint_store.run_window(store, Path(tempfile.mkdtemp(dir=self.root)),
                                        "pilot-fixture", self.revision, 0, clock=late)
        sealed.unlink()
        with self.assertRaisesRegex(ValueError, "observation source missed"):
            checkpoint_store.run_window(store, Path(tempfile.mkdtemp(dir=self.root)),
                                        "pilot-fixture", self.revision, 0, clock=late)

    def test_twelve_ordered_snapshots_restore_on_fresh_runners(self):
        import checkpoint_store

        pilot_pins = {"source_revision": self.revision, "definition_revision": "b" * 40,
                      "run_id": "200", "run_attempt": "1",
                      "component_digests": {name: "c" * 64 for name in (
                          "gateway", "connector", "collector", "schema", "mapper", "configuration")}}
        self.write_private(self.pilot / "manifest.json", {"campaign_id": "pilot-fixture", **pilot_pins})
        for window in range(12):
            lower = self.start + timedelta(hours=window * 4)
            upper = lower + timedelta(hours=4)
            reads = [read for update, read in zip(self.updates, self.reads)
                     if lower <= datetime.fromisoformat(update["source_at"]) < upper or
                     (window == 11 and datetime.fromisoformat(update["source_at"]) == upper)]
            self.batches[window]["reads"] = reads
            self.write_private(self.pilot / f"window-{window:02}.json", self.batches[window])
        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        prior_root = None
        for window in range(12):
            batch = self.call("publish-batch", self.root, window)
            self.assertEqual(batch.returncode, 0, batch.stderr)
            fresh_root = Path(tempfile.mkdtemp(dir=self.root))
            at = (self.start + timedelta(hours=(window + 1) * 4, minutes=15)).isoformat()
            code = ("import json,sys; from datetime import datetime; "
                    "from checkpoint_store import Store,run_window; "
                    "print(json.dumps(run_window(Store(sys.argv[1]),sys.argv[2],sys.argv[3],sys.argv[4],"
                    "int(sys.argv[5]),clock=lambda: datetime.fromisoformat(sys.argv[6]))))")
            environment = {**self.environment,
                           "PYTHONPATH": os.pathsep.join((str(SOURCE.parent), str(self.stub)))}
            if window == 3:
                environment["TEST_LOST_ACK"] = "1"
            if window == 5:
                early = next(self.store.rglob("batch-00.json"))
                original = early.read_bytes()
                early.unlink()
                first_root = Path(tempfile.mkdtemp(dir=self.root))
                first = subprocess.run([sys.executable, "-c", code, str(self.config), str(first_root),
                                        "pilot-fixture", self.revision, str(window), at],
                                       capture_output=True, text=True, env=environment, check=False)
                self.assertNotEqual(first.returncode, 0)
                self.assertFalse((first_root / "pilot-fixture" / "checkpoint.json").exists())
                early.write_bytes(original)
            completed = subprocess.run([sys.executable, "-c", code, str(self.config), str(fresh_root),
                                        "pilot-fixture", self.revision, str(window), at],
                                       capture_output=True, text=True, env=environment, check=False)
            self.assertEqual(completed.returncode, 0, completed.stderr)
            self.assertEqual(json.loads(completed.stdout)["batch_count"], window + 1)
            if window == 5:
                early = next(self.store.rglob("batch-00.json"))
                original = early.read_bytes()
                early.unlink()
                retry_root = Path(tempfile.mkdtemp(dir=self.root))
                retry = subprocess.run([sys.executable, "-c", code, str(self.config), str(retry_root),
                                        "pilot-fixture", self.revision, str(window), at],
                                       capture_output=True, text=True, env=environment, check=False)
                self.assertNotEqual(retry.returncode, 0)
                self.assertFalse((retry_root / "pilot-fixture" / "checkpoint.json").exists())
                early.write_bytes(original)
            if prior_root is not None:
                self.assertEqual((fresh_root / "pilot-fixture" / "launch.json").read_bytes(),
                                 (prior_root / "pilot-fixture" / "launch.json").read_bytes())
            prior_root = fresh_root
        final_root = Path(tempfile.mkdtemp(dir=self.root))
        restored = self.call("restore-final", final_root)
        self.assertEqual(restored.returncode, 0, restored.stderr)
        self.assertEqual((prior_root / "pilot-fixture" / "checkpoint.json").read_bytes(),
                         (final_root / "pilot-fixture" / "checkpoint.json").read_bytes())
        result = checkpoint_store.resume_campaign.qualify(
            final_root, "pilot-fixture", self.revision,
            clock=lambda: self.start + timedelta(hours=49))
        self.assertEqual(result["windows"], 12)
        indexed = subprocess.run(
            [sys.executable, str(SOURCE.with_name("operating_report.py")),
             "--root", str(final_root), "--campaign-id", "pilot-fixture", "--revision", self.revision],
            capture_output=True, text=True, env=self.environment, check=False)
        self.assertEqual(indexed.returncode, 0, indexed.stderr)
        public_result = json.loads(indexed.stdout)
        self.assertEqual(public_result["verdict"], "incomplete")
        private_path = final_root / "pilot-fixture" / "operating-report.json"
        self.assertEqual(stat.S_IMODE(private_path.stat().st_mode), 0o600)
        private_result = json.loads(private_path.read_text())
        self.assertNotIn(private_result["acceptance"]["AC-01"]["private_evidence_refs"][0], indexed.stdout)
        self.assertEqual(private_result["sample_sha256"], self.launch["frozen_sha256"])
        self.assertEqual(private_result["measurements"]["freshness"]["status"], "pass")
        self.assertEqual(private_result["verdict"], "incomplete")
        self.environment["TEST_LOST_ACK"] = "1"
        published = self.call("publish-final-index", final_root)
        del self.environment["TEST_LOST_ACK"]
        self.assertEqual(published.returncode, 0, published.stderr)
        sealed_index = next(self.store.rglob("final-index.json"))
        original_index = sealed_index.read_bytes()
        self.assertEqual(json.loads(original_index)["stage"], "final-index")
        self.assertEqual(self.call("publish-final-index", final_root).returncode, 0)
        reader_root = Path(tempfile.mkdtemp(dir=self.root))
        self.assertEqual(self.call("restore-final", reader_root).returncode, 0)
        verified = self.call("verify-final-index", reader_root)
        self.assertEqual(verified.returncode, 0, verified.stderr)
        self.assertEqual(json.loads((reader_root / "pilot-fixture" / "operating-report.json").read_text()),
                         private_result)
        closure_revision = "e" * 40
        s08_pins = {**pilot_pins, "source_revision": closure_revision, "run_id": "202",
                    "dispatch_revision": "e" * 40}
        receipt_path = reader_root / "closure-receipt.json"
        self.write_private(receipt_path, {
            "scope": "offline-evidence-evaluation", "phase": "closure", "status": "incomplete",
            "independent_verification": "offline-only",
            "criteria": {f"controlled-{index}": {"outcome": "not-run"} for index in range(49)},
            "required_passed": 0, "required_failed": 0, "required_skipped": 0,
            "required_not_run": 49, "source_revision": closure_revision,
            "definition_revision": pilot_pins["definition_revision"], "run_id": "201", "run_attempt": "1",
            "component_digests": pilot_pins["component_digests"],
            "pilot": pilot_pins, "s08": s08_pins,
            "cleanup_scope": "registered-artifacts-only",
            "missing_live_proof": ["pilot", "s08", "protected-final-verdict"]})

        def closure_call(action, root, *, lost_ack=False, selected_revision=closure_revision):
            environment = {**self.environment}
            if lost_ack:
                environment["TEST_LOST_ACK"] = "1"
            arguments = [sys.executable, str(SOURCE.with_name("closure_receipt.py")), action,
                         "--config", str(self.config), "--root", str(root),
                         "--campaign-id", "pilot-fixture", "--revision", self.revision,
                         "--closure-revision", selected_revision]
            if action == "publish":
                arguments.extend(("--receipt", str(receipt_path)))
            return subprocess.run(arguments, capture_output=True, text=True,
                                  env=environment, check=False)

        closure_manifest = reader_root / "closure-manifest.json"
        self.write_private(closure_manifest, {"campaign_id": "pilot-fixture", **pilot_pins,
                                              "source_revision": closure_revision,
                                              "run_id": "201", "pilot": pilot_pins, "s08": s08_pins})
        native_environment = {**self.environment, "GITHUB_ACTIONS": "true", "GITHUB_SHA": "f" * 40,
                              "ADP_DEVLAKE_WORKFLOW_SHA": "f" * 40,
                              "adp_source_revision": closure_revision,
                              "adp_definition_revision": pilot_pins["definition_revision"],
                              "adp_correlation": "controlled-closure",
                              "adp_contract_digest": "d" * 64,
                              "GITHUB_RUN_ID": "201", "GITHUB_RUN_ATTEMPT": "1"}

        def native_admit(environment=native_environment):
            return subprocess.run(
                [sys.executable, str(SOURCE.with_name("closure_receipt.py")), "admit",
                 "--config", str(self.config), "--root", str(reader_root),
                 "--campaign-id", "pilot-fixture", "--revision", self.revision,
                 "--launch-manifest", str(reader_root / "pilot-fixture" / "manifest.json"),
                 "--closure-manifest", str(closure_manifest)],
                capture_output=True, text=True, env=environment, check=False)

        admitted = native_admit()
        self.assertEqual(admitted.returncode, 0, admitted.stderr)
        self.assertEqual(json.loads(admitted.stdout)["scope"], "closure-dispatch-admitted")
        self.assertNotEqual(native_admit({**native_environment, "GITHUB_RUN_ATTEMPT": "2"}).returncode, 0)
        original_manifest = closure_manifest.read_bytes()
        self.write_private(closure_manifest, {"campaign_id": "pilot-fixture", **pilot_pins,
                                              "source_revision": closure_revision,
                                              "run_id": "201", "pilot": {**pilot_pins, "run_id": "202"},
                                              "s08": s08_pins})
        self.assertNotEqual(native_admit().returncode, 0)
        closure_manifest.write_bytes(original_manifest)
        self.write_private(closure_manifest, {"campaign_id": "pilot-fixture", **pilot_pins,
                                              "source_revision": closure_revision,
                                              "run_id": "201", "pilot": {**pilot_pins, "source_revision": "d" * 40},
                                              "s08": s08_pins})
        self.assertNotEqual(native_admit().returncode, 0)
        closure_manifest.write_bytes(original_manifest)
        self.write_private(closure_manifest, {"campaign_id": "pilot-fixture", **pilot_pins,
                                              "source_revision": closure_revision,
                                              "run_id": "201", "pilot": pilot_pins,
                                              "s08": {**s08_pins, "source_revision": self.revision}})
        self.assertNotEqual(native_admit().returncode, 0)
        closure_manifest.write_bytes(original_manifest)
        restored_manifest = reader_root / "pilot-fixture" / "manifest.json"
        restored_bytes = restored_manifest.read_bytes()
        restored_manifest.write_text(json.dumps({"campaign_id": "pilot-fixture", **pilot_pins,
                                                  "run_id": "202"}))
        self.assertNotEqual(native_admit().returncode, 0)
        restored_manifest.write_bytes(restored_bytes)
        sealed_index.write_bytes(original_index + b" ")
        self.assertNotEqual(native_admit().returncode, 0)
        sealed_index.write_bytes(original_index)
        self.assertEqual(native_admit().returncode, 0)

        publisher = closure_call("publish", reader_root, lost_ack=True)
        self.assertEqual(publisher.returncode, 0, publisher.stderr)
        published = json.loads(publisher.stdout)
        self.assertEqual(published["scope"], "incomplete-closure-readback")
        self.assertNotIn("controlled-", publisher.stdout)
        self.assertEqual(closure_call("publish", reader_root).returncode, 0)
        separate_root = Path(tempfile.mkdtemp(dir=self.root))
        self.assertEqual(self.call("restore-final", separate_root).returncode, 0)
        verified_receipt = closure_call("verify", separate_root)
        self.assertEqual(verified_receipt.returncode, 0, verified_receipt.stderr)
        self.assertEqual(json.loads(verified_receipt.stdout), published)
        self.assertNotEqual(closure_call("verify", separate_root, selected_revision=self.revision).returncode, 0)
        stored_receipt = next(self.store.rglob("closure-incomplete.json"))
        original_receipt = stored_receipt.read_bytes()
        stored_receipt.write_bytes(original_receipt + b" ")
        self.assertNotEqual(closure_call("verify", separate_root).returncode, 0)
        stored_receipt.write_bytes(original_receipt)
        sealed_index.write_bytes(original_index + b" ")
        self.assertNotEqual(closure_call("verify", separate_root).returncode, 0)
        sealed_index.write_bytes(original_index)
        self.assertEqual(closure_call("verify", separate_root).returncode, 0)
        early_batch = next(self.store.rglob("batch-00.json"))
        original_batch = early_batch.read_bytes()
        early_batch.unlink()
        self.assertNotEqual(closure_call("verify", separate_root).returncode, 0)
        early_batch.write_bytes(original_batch)
        for change in (lambda row: row.update(parent_sha256="0" * 64),
                       lambda row: row["files"].update({"operating-report.json": "e30="})):
            altered = json.loads(original_index)
            change(altered)
            sealed_index.write_bytes(json.dumps(altered, sort_keys=True, separators=(",", ":")).encode())
            self.assertNotEqual(self.call("verify-final-index", reader_root).returncode, 0)
        sealed_index.write_bytes(original_index)
        self.assertEqual(self.call("verify-final-index", reader_root).returncode, 0)
        prior_digest = hashlib.sha256(next(self.store.rglob("window-10.json")).read_bytes()).hexdigest()
        expired_at = (self.start + timedelta(hours=70)).isoformat()
        code = ("import sys; from datetime import datetime; from checkpoint_store import Store; "
                "Store(sys.argv[1]).restore(sys.argv[2],sys.argv[3],sys.argv[4],"
                "'window',11,sys.argv[5],allow_expired=sys.argv[7]=='true',"
                "clock=lambda:datetime.fromisoformat(sys.argv[6]))")
        environment = {**self.environment,
                       "PYTHONPATH": os.pathsep.join((str(SOURCE.parent), str(self.stub)))}
        for allow_expired in ("false", "true"):
            with self.subTest(allow_expired=allow_expired):
                expired_root = Path(tempfile.mkdtemp(dir=self.root))
                restored = subprocess.run(
                    [sys.executable, "-c", code, str(self.config), str(expired_root), "pilot-fixture",
                     self.revision, prior_digest, expired_at, allow_expired], capture_output=True,
                    text=True, env=environment, check=False)
                if allow_expired == "false":
                    self.assertNotEqual(restored.returncode, 0)
                    self.assertFalse((expired_root / "pilot-fixture" / "checkpoint.json").exists())
                else:
                    self.assertEqual(restored.returncode, 0, restored.stderr)
                    self.assertEqual(self.call("verify-final-index", expired_root).returncode, 0)


        for stage in ("initial.json", "batch-04.json", "window-07.json"):
            sealed = next(self.store.rglob(stage))
            original = sealed.read_bytes()
            sealed.write_bytes(original + b" ")
            rejected_root = Path(tempfile.mkdtemp(dir=self.root))
            rejected = self.call("restore-final", rejected_root)
            self.assertNotEqual(rejected.returncode, 0, stage)
            self.assertFalse((rejected_root / "pilot-fixture" / "checkpoint.json").exists())
            self.assertFalse((rejected_root / "pilot-fixture" / "operating-report.json").exists())
            self.assertNotEqual(self.call("verify-final-index", reader_root).returncode, 0)
            self.assertNotEqual(self.call("publish-final-index", final_root).returncode, 0)
            sealed.write_bytes(original)

    def test_lost_acknowledgement_and_missing_predecessor_refuse_or_reconcile(self):
        self.environment["TEST_LOST_ACK"] = "1"
        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        del self.environment["TEST_LOST_ACK"]
        self.assertEqual(self.call("publish-batch", self.root, 0).returncode, 0)
        next_root = Path(tempfile.mkdtemp(dir=self.root))
        next_root.chmod(0o700)
        next(self.store.rglob("initial.json")).unlink()
        completed = self.call("run-window", next_root, 0)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse((next_root / "pilot-fixture" / "checkpoint.json").exists())

    def test_foreign_or_changed_predecessor_refuses_before_recording(self):
        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        self.assertEqual(self.call("publish-batch", self.root, 0).returncode, 0)
        initial = next(self.store.rglob("initial.json"))
        original = initial.read_bytes()
        initial.write_bytes(original + b" ")
        next_root = Path(tempfile.mkdtemp(dir=self.root))
        next_root.chmod(0o700)
        completed = self.call("run-window", next_root, 0)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse((next_root / "pilot-fixture" / "checkpoint.json").exists())
        initial.write_bytes(original)
        batch = next(self.store.rglob("batch-00.json"))
        receipt = json.loads(batch.read_text())
        receipt["parent_sha256"] = hashlib.sha256(b"foreign").hexdigest()
        batch.write_text(json.dumps(receipt))
        next_root = Path(tempfile.mkdtemp(dir=self.root))
        next_root.chmod(0o700)
        completed = self.call("run-window", next_root, 0)
        self.assertNotEqual(completed.returncode, 0)
        self.assertFalse((next_root / "pilot-fixture" / "checkpoint.json").exists())

    def test_batch_publication_requires_complete_sealed_ancestor_chain(self):
        self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
        self.assertEqual(self.call("publish-batch", self.root, 0).returncode, 0)
        fresh_root = Path(tempfile.mkdtemp(dir=self.root))
        fresh_root.chmod(0o700)
        completed = self.call("run-window", fresh_root, 0)
        self.assertEqual(completed.returncode, 0, completed.stderr)
        self.write_private(self.pilot / "window-01.json", self.batches[1])
        early_batch = next(self.store.rglob("batch-00.json"))
        original_batch = early_batch.read_bytes()
        early_batch.unlink()
        missing = self.call("publish-batch", self.root, 1)
        self.assertNotEqual(missing.returncode, 0)
        self.assertFalse(any(self.store.rglob("batch-01.json")))
        early_batch.write_bytes(original_batch)
        initial = next(self.store.rglob("initial.json"))
        original_initial = initial.read_bytes()
        initial.write_bytes(original_initial + b" ")
        changed = self.call("publish-batch", self.root, 1)
        self.assertNotEqual(changed.returncode, 0)
        self.assertFalse(any(self.store.rglob("batch-01.json")))
        initial.write_bytes(original_initial)
        valid = self.call("publish-batch", self.root, 1)
        self.assertEqual(valid.returncode, 0, valid.stderr)


    def test_batch_publication_refuses_wrong_window_shape_and_predecessor(self):
        import importlib.util
        from unittest.mock import patch
        import checkpoint_store

        spec = importlib.util.spec_from_file_location("fake_checkpoint_store", self.stub / "boto3.py")
        fake = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(fake)
        original = self.batches[0]
        path = self.pilot / "window-00.json"
        with patch.dict(os.environ, {"TEST_S3_ROOT": str(self.store)}):
            store = checkpoint_store.Store(self.config, client=fake.Client())
            with self.assertRaises(checkpoint_store.MissingSnapshot):
                store.publish(self.root, "pilot-fixture", self.revision, "batch", 0,
                              parent_digest="0" * 64)
            self.assertEqual(self.call("publish-initial", self.root).returncode, 0)
            predecessor = hashlib.sha256(next(self.store.rglob("initial.json")).read_bytes()).hexdigest()
            with self.assertRaisesRegex(ValueError, "predecessor changed"):
                store.publish(self.root, "pilot-fixture", self.revision, "batch", 0,
                              parent_digest="0" * 64)
            for invalid in ({}, {"batch_id": "window-01", "reads": []},
                            {"batch_id": "window-00", "reads": [{"update_id": "unverified"}]}):
                self.write_private(path, invalid)
                with self.assertRaisesRegex(ValueError, "batch is invalid|scheduled window"):
                    store.publish(self.root, "pilot-fixture", self.revision, "batch", 0,
                                  parent_digest=predecessor)
                self.assertFalse(any(self.store.rglob("batch-00.json")))
            self.write_private(path, original)
            self.assertEqual(store.publish(self.root, "pilot-fixture", self.revision, "batch", 0,
                                           parent_digest=predecessor),
                             hashlib.sha256(next(self.store.rglob("batch-00.json")).read_bytes()).hexdigest())

if __name__ == "__main__":
    unittest.main()
