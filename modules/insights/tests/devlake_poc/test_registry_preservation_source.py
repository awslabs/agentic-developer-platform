"""Preserve independently observed unrelated registry tags through cleanup."""

import copy
import datetime
import hashlib
import importlib
import json
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc.test_s09_cleanup import CleanupFixture


class RegistryPreservationTests(CleanupFixture):
    def setUp(self):
        super().setUp()
        self.registry = importlib.import_module("registry_preservation_source")
        self.infrastructure = importlib.import_module("infrastructure_source")
        self.shared = importlib.import_module("shared_state_source")
        blocked = mock.patch.object(importlib.import_module("publish"), "broker",
                                    side_effect=AssertionError("unexpected live credential transport"))
        blocked.start()
        self.addCleanup(blocked.stop)

    def observed(self):
        return self.infrastructure.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                                     inspect=self.artifacts.inspect_image)

    def test_cleanup_records_foreign_tags_before_deletion(self):
        original = self.artifacts.registry_inventory
        with mock.patch.object(self.artifacts, "registry_inventory", wraps=original) as read:
            self.artifacts.run("manual", "failure")
        self.assertEqual(read.call_count, 2)
        baseline = self.record.get("foreign_registry_baseline")
        self.assertIsNotNone(baseline, "cleanup discarded unrelated registry state")
        self.assertEqual(baseline["repositories"]["api"], {"previous-good": "sha256:" + "d" * 64})
        self.assertNotIn(self.revision + "-api", baseline["repositories"]["api"])
        observed = self.observed()
        self.assertEqual(observed["foreign_registry_tags"]["repositories"]["api"]["status"], "unchanged")
        self.assertEqual(self.shared.cleanup_outcome(observed), "not-run")
        self.assertNotIn("previous-good", json.dumps(observed))

    def test_independent_readback_detects_removed_or_retargeted_unrelated_tags(self):
        self.artifacts.run("manual", "failure")
        infrastructure = importlib.import_module("infrastructure_source")
        shared = importlib.import_module("shared_state_source")
        baseline = copy.deepcopy(self.images)
        for changed in ({}, {"previous-good": "sha256:" + "e" * 64}):
            self.images["api"] = changed
            observed = infrastructure.finalized_cleanup(self.revision, read=self.finalize.get_registered,
                                                        inspect=self.artifacts.inspect_image)
            self.assertEqual(shared.cleanup_outcome(observed), "fail",
                             "unrelated registry destruction was not reported as a cleanup failure")
        self.images = baseline

    def test_new_unrelated_tags_and_held_owned_tag_do_not_invent_a_failure_or_full_pass(self):
        self.add_worker()
        self.artifacts.run("manual", "hold", "worker")
        self.artifacts.run("manual", "failure")
        self.images["api"]["another-release"] = "sha256:" + "f" * 64
        observed = self.observed()
        self.assertEqual(observed["states"], {"api": "absent", "worker": "held"})
        self.assertEqual({value["status"] for value in observed["foreign_registry_tags"]["repositories"].values()},
                         {"unchanged"})
        self.assertEqual(self.shared.cleanup_outcome(observed), "not-run")

    def test_remaining_or_replaced_owned_artifact_cannot_supply_finalized_evidence(self):
        self.artifacts.run("manual", "failure")
        owned_tag = self.revision + "-api"
        foreign = {"another-release": "sha256:" + "f" * 64}
        for observed_digest in (self.digest, "sha256:" + "e" * 64):
            self.images["api"].update({**foreign, owned_tag: observed_digest})
            with self.subTest(observed_digest=observed_digest), self.assertRaisesRegex(
                    ValueError, "readback|artifact|image"):
                self.observed()
            self.images["api"].pop(owned_tag)
        self.assertEqual(self.observed()["states"], {"api": "absent"})
        self.assertEqual(self.images["api"]["another-release"], foreign["another-release"])

    def test_lost_baseline_acknowledgement_cannot_recapture_changed_history(self):
        original = self.finalize.save

        def lost_ack(scope, previous, record):
            original(scope, previous, record)
            if "foreign_registry_baseline" in record:
                raise OSError("lost protected baseline acknowledgement")

        with mock.patch.object(self.finalize, "save", side_effect=lost_ack), self.assertRaises(OSError):
            self.artifacts.run("manual", "failure")
        self.assertEqual(self.deletions, [])
        baseline = copy.deepcopy(self.record["foreign_registry_baseline"])
        del self.images["api"]["previous-good"]
        with mock.patch.object(self.artifacts, "registry_inventory", side_effect=AssertionError("baseline recaptured")):
            self.artifacts.run("manual")
        self.assertEqual(self.record["foreign_registry_baseline"], baseline)
        self.assertEqual(self.shared.cleanup_outcome(self.observed()), "fail")

    def test_unavailable_baseline_does_not_block_cleanup_or_become_invented_preservation(self):
        with mock.patch.object(self.artifacts, "registry_inventory", side_effect=ValueError("read unavailable")):
            self.artifacts.run("manual", "failure")
        self.assertIn("finalization_complete", self.record)
        self.assertEqual(self.record["foreign_registry_baseline"]["status"], "unavailable")
        with mock.patch.object(self.artifacts, "registry_inventory", side_effect=AssertionError("history recreated")):
            self.artifacts.run("manual")
            measured = self.observed()
        self.assertEqual(measured["foreign_registry_tags"]["repositories"]["api"]["status"], "unavailable")
        self.assertEqual(self.shared.cleanup_outcome(measured), "not-run")

    def test_legacy_partial_cleanup_never_backfills_a_baseline_after_effects(self):
        self.denied = 1
        with self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        self.record.pop("foreign_registry_baseline")
        with mock.patch.object(self.artifacts, "registry_inventory", side_effect=AssertionError("late baseline")):
            self.artifacts.run("manual")
        self.assertNotIn("foreign_registry_baseline", self.record)
        self.assertNotIn("foreign_registry_tags", self.observed())

    def test_foreign_corrupt_and_late_baselines_refuse_before_more_effects(self):
        from modules.insights.tests.devlake_poc.test_finalizer_execution_source import FinalizerExecutionTests

        self.denied = 1
        with FinalizerExecutionTests.context(self, "101"), self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        original = copy.deepcopy(self.record)
        for mutate in (
            lambda baseline: baseline["identity"].update(pilot_id="foreign"),
            lambda baseline: baseline["identity"].update(request_sha256="a" * 64),
            lambda baseline: baseline["repositories"].update(worker={}),
            lambda baseline: baseline["repositories"]["api"].update({self.revision + "-api": self.digest}),
            lambda baseline: baseline["repositories"]["api"].update({"previous-good": "invalid"}),
            lambda baseline: baseline.update(observed_at=datetime.datetime.now(datetime.timezone.utc).isoformat()),
        ):
            self.record = copy.deepcopy(original)
            mutate(self.record["foreign_registry_baseline"])
            before = len(self.deletions)
            with self.assertRaisesRegex(ValueError, "registry"):
                self.artifacts.run("manual")
            self.assertEqual(len(self.deletions), before)

    def test_truncated_duplicate_and_unstable_native_readbacks_stay_unavailable(self):
        self.artifacts.run("manual", "failure")
        valid = {"imageIds": [{"imageTag": "previous-good", "imageDigest": "sha256:" + "d" * 64}]}
        for invalid in ({**valid, "nextToken": "more"}, {"imageIds": valid["imageIds"] * 2},
                        {"imageIds": None}, {"imageIds": [{"imageTag": "foreign", "imageDigest": "bad"}]},
                        {"imageIds": [{"imageTag": f"tag-{index}", "imageDigest": self.digest} for index in range(257)]}):
            with mock.patch.object(self.artifacts, "registry_inventory", return_value=invalid):
                observed = self.observed()
            self.assertEqual(observed["foreign_registry_tags"]["repositories"]["api"]["status"], "unavailable")
        with mock.patch.object(self.artifacts, "registry_inventory", side_effect=[valid, {"imageIds": []}]):
            self.assertEqual(self.observed()["foreign_registry_tags"]["repositories"]["api"]["status"], "unavailable")

    def test_new_interpreter_resumes_same_baseline_after_lost_deletion_acknowledgement(self):
        self.interrupted = 1
        with self.assertRaises(ValueError):
            self.artifacts.run("manual", "failure")
        baseline = copy.deepcopy(self.record["foreign_registry_baseline"])
        self.images["api"].pop("previous-good")
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "private-state.json"
            path.write_text(json.dumps({"record": self.record, "images": self.images}))
            result = subprocess.run([sys.executable, "-c", textwrap.dedent('''
                import json
                import sys
                from pathlib import Path
                from modules.insights.tests.devlake_poc.test_registry_preservation_source import RegistryPreservationTests
                fixture = RegistryPreservationTests()
                fixture.setUp()
                try:
                    saved = json.loads(Path(sys.argv[1]).read_text())
                    fixture.record, fixture.images = saved["record"], saved["images"]
                    fixture.artifacts.run("manual")
                    print(json.dumps({"baseline": fixture.record["foreign_registry_baseline"],
                                      "measured": fixture.observed(), "deletions": fixture.deletions}))
                finally:
                    fixture.doCleanups()
            '''), str(path)], capture_output=True, text=True, timeout=30, cwd=Path(__file__).resolve().parents[4])
        self.assertEqual(result.returncode, 0, result.stderr)
        restored = json.loads(result.stdout)
        self.assertEqual(restored["baseline"], baseline)
        self.assertEqual(restored["deletions"], [])
        self.assertEqual(self.shared.cleanup_outcome(restored["measured"]), "fail")

    def test_registry_failure_reaches_pinned_closure_and_rejects_altered_outcomes(self):
        self.artifacts.run("manual", "failure")
        self.images["api"].pop("previous-good")
        self.assert_registry_failure_reaches_closure()

    def test_copied_owned_digest_reaches_pinned_closure_as_failure(self):
        self.artifacts.run("manual", "failure")
        self.images["api"]["unaccounted-copy"] = self.digest
        self.assertEqual(self.observed()["foreign_registry_tags"]["repositories"]["api"]["status"], "changed")
        self.assert_registry_failure_reaches_closure()

    def test_untagged_owned_digest_reaches_pinned_closure_as_failure(self):
        self.artifacts.run("manual", "failure")
        self.untagged["api"] = [self.digest]
        observed = self.observed()
        self.assertEqual(observed["untagged_digests"]["repositories"]["api"]["status"], "present")
        self.assertEqual(self.shared.cleanup_outcome(observed), "fail")
        self.assert_registry_failure_reaches_closure()

    def assert_registry_failure_reaches_closure(self):
        from modules.insights.tests.devlake_poc.test_closure_campaign import (
            SOURCE,
            VERIFY,
            ClosureReceiptTests,
        )

        closure = ClosureReceiptTests()
        closure.setUp()
        self.addCleanup(closure.doCleanups)
        cleanup = json.loads(closure.by_artifact["4999"])
        cleanup["observations"]["cleanup"] = self.observed()
        raw = json.dumps(cleanup, sort_keys=True).encode()
        closure.by_artifact["4999"] = raw
        closure.manifest["delivery_cleanup_receipt"]["sha256"] = hashlib.sha256(raw).hexdigest()
        closure.manifest["acceptance_mapping_sha256"] = hashlib.sha256(
            (SOURCE.parents[4] / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json").read_bytes()).hexdigest()
        criterion = self.infrastructure.cleanup_criterion(closure.manifest, cleanup)
        self.assertEqual(criterion["outcome"], "fail")
        closure.manifest["criteria"]["S08-AC-03"]["ref"] = "4998"
        closure.bindings["S08-AC-03"] = closure.binding("devlake-infrastructure-S08-AC-03-{run_id}-{run_attempt}")
        for outcome in ("fail", "not-run", "pass"):
            raw = json.dumps({**criterion, "outcome": outcome}, sort_keys=True).encode()
            closure.by_artifact["4998"] = raw
            closure.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
            if outcome != "fail":
                with self.assertRaisesRegex(ValueError, "cleanup criterion"):
                    VERIFY.closure_document(closure.manifest, closure.plan, closure.reader())
            else:
                result = VERIFY.closure_document(closure.manifest, closure.plan, closure.reader())
                self.assertEqual(result["criteria"]["S08-AC-03"]["outcome"], "fail")
                self.assertEqual(result["status"], "fail")
                closure.assert_failed_closure_cli_and_private_readback("S08-AC-03")
        altered = copy.deepcopy(criterion)
        del altered["observations"]["cleanup_measurement"]["observations"]["cleanup"]["foreign_registry_tags"]
        raw = json.dumps(altered, sort_keys=True).encode()
        closure.by_artifact["4998"] = raw
        closure.manifest["criteria"]["S08-AC-03"]["sha256"] = hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(ValueError, "cleanup criterion"):
            VERIFY.closure_document(closure.manifest, closure.plan, closure.reader())

    def test_consumer_rejects_foreign_or_inconsistent_registry_measurements(self):
        self.artifacts.run("manual", "failure")
        original = self.observed()
        for mutate in (
            lambda measured: measured.update(pilot_id="foreign"),
            lambda measured: measured.update(account_id=None),
            lambda measured: measured.update(baseline_sha256="invalid"),
            lambda measured: measured.update(repositories={}),
            lambda measured: measured["repositories"]["api"].update(status="pass"),
            lambda measured: measured["repositories"]["api"].update(baseline_count=-1),
            lambda measured: measured["repositories"]["api"].update(readback_sha256=None),
        ):
            changed = copy.deepcopy(original)
            mutate(changed["foreign_registry_tags"])
            with self.assertRaisesRegex(ValueError, "registry preservation"):
                self.shared.cleanup_outcome(changed)
