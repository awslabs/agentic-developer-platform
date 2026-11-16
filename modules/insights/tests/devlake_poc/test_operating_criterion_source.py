"""Exercise operating evidence from native transport doubles to pinned consumers."""

import copy
import hashlib
import io
import json
import os
import subprocess
import sys
import tempfile
import textwrap
import unittest
import zipfile
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

from modules.insights.tests.devlake_poc import test_closure_campaign, test_operating_batch_source

import checkpoint_store
import billing_source
import collection_result_source
import operating_batch_source
import operating_criterion_source as source
import served_result_source
import source_reader
import verify_campaign


class OperatingCriterionSourceTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_operating_batch_source.OperatingBatchSourceTests()
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.storage, self.store = self.fixture.storage, self.fixture.store
        self.config = self.fixture.config
        self.closure = test_closure_campaign.ClosureReceiptTests()
        self.closure.setUp()
        self.addCleanup(self.closure.doCleanups)
        self.manifest = self.closure.manifest
        self.manifest["campaign_id"] = "pilot-fixture"
        self.manifest["acceptance_mapping_sha256"] = hashlib.sha256(source.MAPPING.read_bytes()).hexdigest()
        self.storage.write_private(self.storage.pilot / "manifest.json", self.manifest)
        next(self.storage.store.rglob("initial.json")).unlink()
        result = self.storage.call("publish-initial", self.storage.root)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.fixture.configure_storage()
        self.now = self.storage.start + timedelta(minutes=1)
        self.physical_bytes = 1073741824
        self.row = verify_campaign.required_pilot_criteria(self.closure.plan)[source.CRITERION]

    def storage_observation(self, config, revision):
        return collection_result_source.observe_storage(
            config, revision, read=lambda _: self.physical_bytes, clock=lambda: self.now)

    def root(self):
        return Path(tempfile.mkdtemp(dir=self.storage.root))

    def seal(self, storage_gib=1):
        self.fixture.pin_inventory(self.storage_observation)
        for window in range(12):
            start = self.storage.start + timedelta(hours=4 * window)
            self.now = start + timedelta(hours=4, minutes=1)
            self.physical_bytes = (1 + storage_gib) * 1073741824
            self.fixture.collection.observed.update(
                created_at=(start + timedelta(minutes=30)).isoformat(),
                attempt_started_at=(start + timedelta(minutes=45)).isoformat(),
                completed_at=(start + timedelta(hours=2)).isoformat())
            with patch.object(collection_result_source, "datetime", wraps=datetime) as native_clock:
                native_clock.now.return_value = self.now
                operating_batch_source.publish(
                    self.config, self.store, self.root(), "pilot-fixture", self.storage.revision, window,
                    collection=self.fixture.collect, profile=self.fixture.profile, storage=self.storage_observation,
                    served=self.served,
                    clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected source wait"))
            checkpoint_store.run_window(self.store, self.root(), "pilot-fixture", self.storage.revision,
                                        window, clock=lambda: self.now, sleeper=lambda _: self.fail("unexpected window wait"))

    def served(self, config, frozen, revision):
        gateway = config["gateway"]
        response = {"schema_version": "results/1.0", "view": "business_context", "coverage": "complete",
                    "project_id": "q", "product_id": "p", "dataset_version": gateway["dataset_version"],
                    "as_of": gateway["as_of"], "next_cursor": None,
                    "contexts": [{"subject_ref": reference, "product_refs": [
                        {"tenant_id": "t", "project_id": "q", "record_type": "product", "record_id": "p"}]}
                                 for reference in config["bindings"].values()]}
        elapsed = iter((10.0, 10.2, 11.0, 11.3))
        return served_result_source.collect(config, frozen, revision, read=lambda *_: (response, "f" * 64),
                                             clock=lambda: self.now, timer=lambda: next(elapsed))

    def select_served(self):
        template, _ = self.fixture.served_config()
        for window in self.config["windows"].values():
            window["served"] = {**copy.deepcopy(template), "bindings": {}}
        for index, update in enumerate(self.storage.frozen["updates"]):
            reference = {**next(iter(template["bindings"].values())), "record_id": f"issue-{index}",
                         "record_revision": update["revision"]}
            update["result_ref"] = reference.copy()
            elapsed = (datetime.fromisoformat(update["source_at"]) - self.storage.start).total_seconds()
            window = min(11, int(elapsed // (4 * 3600)))
            self.config["windows"][f"window-{window:02}"]["served"]["bindings"][update["update_id"]] = reference
        self.fixture.repin_initial()

    def observe(self):
        with patch.object(self.store.client, "put_object", side_effect=AssertionError("observer wrote a checkpoint")):
            return source.observe(self.config, self.store, self.root(), "pilot-fixture", self.storage.revision,
                                  clock=lambda: self.now)

    def select_billing(self):
        self.config["billing"] = {"campaign_id": "pilot-fixture", "source_revision": self.storage.revision,
                                  "account": "000000000000", "role": "billing-reader",
                                  "label": "private-billing", "region": "us-east-1"}
        for name in ("engine_until", "workflow_until", "authority_until", "expires_at"):
            self.storage.launch[name] = (self.storage.start + timedelta(hours=96)).isoformat()
        self.fixture.repin_initial()

    def reconcile_billing(self, internal_usd="101", edge_usd="500"):
        lower, upper = self.storage.start, self.storage.start + timedelta(hours=48)
        period = billing_source.billing_period(lower, upper)
        self.now = datetime.fromisoformat(period["End"]).replace(tzinfo=lower.tzinfo) + timedelta(minutes=1)

        def read(label, service, operation, *arguments):
            self.assertEqual(label, "private-billing")
            if service == "sts":
                return {"Account": "000000000000",
                        "Arn": "arn:aws:sts::000000000000:assumed-role/billing-reader/selected"}
            if operation == "list-cost-allocation-tags":
                return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined", "Status": "Active",
                                                 "LastUpdatedDate": (lower - timedelta(days=1)).isoformat()}]}
            self.assertEqual((service, operation), ("ce", "get-cost-and-usage"))
            self.assertEqual(json.loads(arguments[arguments.index("--time-period") + 1]), period)
            filters = json.loads(arguments[arguments.index("--filter") + 1])["And"]
            self.assertEqual(filters[1]["Tags"]["Values"], ["pilot-fixture"])
            rows = []
            start = datetime.fromisoformat(period["Start"]).replace(tzinfo=lower.tzinfo)
            end = datetime.fromisoformat(period["End"]).replace(tzinfo=lower.tzinfo)
            while start < end:
                following = start + timedelta(days=1)
                value = internal_usd if lower <= start and following <= upper else edge_usd
                rows.append({"TimePeriod": {"Start": start.date().isoformat(), "End": following.date().isoformat()},
                             "Estimated": False, "Groups": [],
                             "Total": {"UnblendedCost": {"Amount": value, "Unit": "USD"}}})
                start = following
            return {"ResultsByTime": rows}

        return operating_batch_source.reconcile_billing(
            self.config, self.store, self.root(), "pilot-fixture", self.storage.revision, clock=lambda: self.now,
            billing=lambda *arguments: billing_source.observe(*arguments, read=read))

    def install(self, receipt):
        reference = self.manifest["criteria"][source.CRITERION]
        raw = json.dumps(receipt, sort_keys=True).encode()
        reference["sha256"] = hashlib.sha256(raw).hexdigest()
        self.closure.by_artifact[reference["ref"]] = raw
        self.closure.bindings[source.CRITERION] = {
            "workflow": ".github/workflows/devlake-poc-operating-source.yml", "job": "observe",
            "artifact": "devlake-s07-ac01-{run_id}-{run_attempt}", "dispatch_revision": "c" * 40}

    def request(self, path):
        reference = self.manifest["criteria"][source.CRITERION]["ref"]
        prefix = "repos/aws-e/adp/actions/"
        if path == prefix + "artifacts/" + reference + "/zip":
            archive = io.BytesIO()
            with zipfile.ZipFile(archive, "w") as bundle:
                bundle.writestr("observation.json", self.closure.by_artifact[reference])
            return archive.getvalue()
        if path == prefix + "artifacts/" + reference:
            document = {"workflow_run": {"id": 903, "head_sha": "c" * 40}, "expired": False,
                        "name": "devlake-s07-ac01-903-1"}
        elif path == prefix + "runs/903":
            document = {"id": 903, "run_attempt": 1, "head_sha": "c" * 40, "event": "workflow_dispatch",
                        "conclusion": "success", "path": ".github/workflows/devlake-poc-operating-source.yml"}
        elif path == prefix + "runs/903/attempts/1/jobs?per_page=100":
            document = {"total_count": 1, "jobs": [{"name": "observe", "conclusion": "success",
                                                    "run_id": 903, "runner_name": "controlled-runner"}]}
        else:
            return self.closure.github(path)
        return json.dumps(document).encode()

    def consume(self):
        reader = source_reader.approved_reader(self.manifest, self.closure.plan, self.closure.bindings,
                                                self.request, phase="closure")
        return verify_campaign.closure_document(self.manifest, self.closure.plan, reader)

    def test_real_sources_survive_restore_and_pinned_pilot_and_closure_consumption(self):
        self.seal(storage_gib=100)
        receipt = self.observe()
        self.assertEqual(receipt["outcome"], "fail")
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["status"], "fail")
        self.assertEqual(receipt["observations"]["checks"]["freshness"]["status"], "incomplete")
        self.assertEqual(self.observe(), receipt)
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "fail")
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = source_reader.approved_reader(self.manifest, self.closure.plan, bindings, self.request)
        self.assertEqual(verify_campaign.pilot_document(self.manifest, self.closure.plan, reader)[
            "criteria"][source.CRITERION]["outcome"], "fail")
        for private in ("Bearer", "authorization", "gateway.example.test", "db.example.rds.amazonaws.com"):
            self.assertNotIn(private, json.dumps(receipt))

    def test_incomplete_measurements_never_become_a_pass_or_a_fabricated_cost(self):
        self.seal()
        receipt = self.observe()
        self.assertEqual(receipt["outcome"], "not-run")
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "not-run")
        for mutate in (
            lambda changed: changed.update(outcome="pass"),
            lambda changed: changed["observations"]["checks"]["bounds"].update(status="pass"),
            lambda changed: changed["observations"]["windows"][0]["measurements"].update(
                jobs=[{"vcpu": 1, "memory_mib": 100}]),
            lambda changed: changed["observations"]["windows"][0]["measurements"].update(
                cost_usd={"estimate": 1, "billed": 1, "basis": "invented"}),
        ):
            changed = copy.deepcopy(receipt)
            mutate(changed)
            self.install(changed)
            with self.assertRaises(ValueError):
                self.consume()

    def test_served_query_distribution_survives_missing_billing_and_pinned_readback(self):
        self.select_served()
        self.seal()
        receipt = self.observe()
        bounds = receipt["observations"]["checks"]["bounds"]
        self.assertEqual(bounds["status"], "unavailable")
        self.assertIsNone(bounds["cost_usd"])
        self.assertEqual(bounds["query_seconds"]["count"], 24)
        self.assertAlmostEqual(bounds["query_seconds"]["p95"], 0.3)
        self.assertAlmostEqual(bounds["query_seconds"]["max"], 0.3)
        self.assertNotEqual(receipt["outcome"], "pass")
        self.assertEqual(self.observe(), receipt)
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], receipt["outcome"])
        for field in ("count", "p95", "max"):
            changed = copy.deepcopy(receipt)
            changed["observations"]["checks"]["bounds"]["query_seconds"][field] = 0
            self.install(changed)
            with self.subTest(field=field), self.assertRaises(ValueError):
                self.consume()

    def test_cumulative_native_billing_reaches_pinned_consumers_without_double_counting(self):
        self.select_billing()
        self.seal()
        self.assertNotIn("billing", self.observe()["observations"])
        with patch.dict(os.environ, {"TEST_LOST_ACK": "1"}):
            reconciled = self.reconcile_billing(internal_usd="100.000000000000001")
        self.assertEqual(reconciled["status"], "fail")
        receipt = self.observe()
        proof = receipt["observations"]
        cost = proof["checks"]["bounds"]["cost_usd"]
        self.assertEqual(receipt["outcome"], "fail")
        self.assertEqual(cost["billed_lower_bound_usd"], "100.000000000000001")
        self.assertIsNone(cost["billed"])
        self.assertEqual(proof["billing"]["receipt_sha256"], reconciled["receipt_sha256"])
        self.assertTrue(all("billed_lower_bound_usd" not in window["measurements"]["cost_usd"]
                            for window in proof["windows"]))
        self.now = self.storage.start + timedelta(days=30)
        self.assertEqual(self.observe(), receipt)
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "fail")
        bindings = {key: value for key, value in self.closure.bindings.items() if not key.startswith("S08-")}
        reader = source_reader.approved_reader(self.manifest, self.closure.plan, bindings, self.request)
        self.assertEqual(verify_campaign.pilot_document(self.manifest, self.closure.plan, reader)[
            "criteria"][source.CRITERION]["outcome"], "fail")
        for private in ("000000000000", "private-billing", "billing-reader"):
            self.assertNotIn(json.dumps(private), json.dumps(receipt))

    def test_partial_edge_days_and_legacy_receipts_never_invent_campaign_cost(self):
        self.select_billing()
        self.seal()
        self.assertEqual(self.reconcile_billing(internal_usd="1")["status"], "unavailable")
        receipt = self.observe()
        self.assertEqual(receipt["outcome"], "not-run")
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["cost_usd"]["billed_lower_bound_usd"], "1")
        path = next(self.storage.store.rglob("billing-reconciliation.json"))
        legacy = json.loads(path.read_bytes())
        del legacy["observation"]["daily_actual_usd"]
        path.write_bytes(json.dumps(legacy, sort_keys=True, separators=(",", ":")).encode())
        receipt = self.observe()
        self.assertEqual(receipt["outcome"], "not-run")
        self.assertNotIn("billed_lower_bound_usd", receipt["observations"]["checks"]["bounds"]["cost_usd"])

    def test_changed_cumulative_billing_refuses_readback_and_criterion_consumption(self):
        self.select_billing()
        self.seal()
        self.reconcile_billing()
        receipt = self.observe()
        path = next(self.storage.store.rglob("billing-reconciliation.json"))
        original = path.read_bytes()
        for mutate in (
            lambda value: value.update(campaign_id="foreign"),
            lambda value: value.update(source_revision="f" * 40),
            lambda value: value.update(parent_sha256="f" * 64),
            lambda value: value["observation"].update(selection_sha256="f" * 64),
            lambda value: value["observation"].update(tagged_actual_usd="0"),
            lambda value: value["observation"]["daily_actual_usd"].pop(),
            lambda value: value["observation"].update(campaign_billed_usd="1"),
        ):
            changed = json.loads(original)
            mutate(changed)
            path.write_bytes(json.dumps(changed, sort_keys=True, separators=(",", ":")).encode())
            with self.assertRaises(ValueError):
                self.observe()
        path.write_bytes(original)
        for mutate in (
            lambda value: value.update(outcome="pass"),
            lambda value: value["observations"]["billing"].update(receipt_sha256="f" * 64),
            lambda value: value["observations"]["billing"]["receipt"].update(parent_sha256="f" * 64),
            lambda value: value["observations"]["billing"]["receipt"]["observation"].update(tagged_actual_usd="0"),
            lambda value: value["observations"]["checks"]["bounds"]["cost_usd"].update(billed_lower_bound_usd="0"),
            lambda value: value["observations"]["windows"][0]["measurements"]["cost_usd"].update(
                billed_lower_bound_usd="1"),
        ):
            changed = copy.deepcopy(receipt)
            mutate(changed)
            self.install(changed)
            with self.assertRaises(ValueError):
                self.consume()

    def test_cumulative_billing_change_during_independent_readback_refuses(self):
        self.select_billing()
        self.seal()
        self.reconcile_billing()
        original_read = self.store._read
        count = 0

        def read(campaign_id, revision, stage):
            nonlocal count
            raw = original_read(campaign_id, revision, stage)
            if stage == "billing-reconciliation":
                count += 1
                if count > 1:
                    return b"{}"
            return raw

        with patch.object(self.store, "_read", side_effect=read), self.assertRaisesRegex(ValueError, "changed during"):
            self.observe()

    def test_changed_pins_windows_and_checks_are_rejected_by_consumer(self):
        self.seal(storage_gib=100)
        receipt = self.observe()
        for mutate in (
            lambda changed: changed.update(source_revision="f" * 40),
            lambda changed: changed.update(definition_revision="f" * 40),
            lambda changed: changed.update(run_id="999"),
            lambda changed: changed.update(outcome="not-run"),
            lambda changed: changed["observations"].update(campaign_id="foreign"),
            lambda changed: changed["observations"]["windows"].pop(),
            lambda changed: changed["observations"]["windows"][0].update(batch_id="window-11"),
            lambda changed: changed["observations"]["checks"]["bounds"].update(status="unavailable"),
        ):
            changed = copy.deepcopy(receipt)
            mutate(changed)
            self.install(changed)
            with self.assertRaises(ValueError):
                self.consume()
        self.install(receipt)
        self.closure.bindings[source.CRITERION]["workflow"] = ".github/workflows/devlake-poc-infrastructure-source.yml"
        with self.assertRaises(ValueError):
            self.consume()

    def test_missing_batches_never_trigger_source_effects(self):
        self.fixture.pin_inventory(self.storage_observation)
        with patch.object(self.store, "restore", side_effect=AssertionError("observer restored missing input")), \
                patch.object(self.store.client, "put_object", side_effect=AssertionError("observer wrote input")):
            with self.assertRaisesRegex(ValueError, "sealed operating source batch is missing"):
                operating_batch_source.publish(self.config, self.store, self.root(), "pilot-fixture",
                                               self.storage.revision, 0, read_only=True)
        with self.assertRaises(ValueError):
            self.observe()

    def test_independently_timed_served_reads_preserve_freshness_failure_and_receipt_integrity(self):
        self.select_served()
        self.seal()
        receipt = self.observe()
        freshness = receipt["observations"]["checks"]["freshness"]
        self.assertEqual((freshness["matched"], freshness["span_hours"], freshness["status"]), (20, 48, "fail"))
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["status"], "unavailable")
        self.assertEqual(receipt["outcome"], "fail")
        for private in ("source-github", "issue-", "result_ref"):
            self.assertNotIn(private, json.dumps(receipt))
        self.assertEqual([update["update_id"] for update in receipt["observations"]["frozen"]["updates"]],
                         [source.opaque(update["update_id"]) for update in self.storage.frozen["updates"]])
        self.assertEqual(sum(len(window["measurements"]["query_seconds"]) for window in
                             receipt["observations"]["windows"]), 24)
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "fail")
        durable = next(self.storage.store.rglob("served-00-*.json"))
        saved = durable.read_bytes()
        try:
            altered = json.loads(saved)
            altered["query_seconds"] = [99, 99]
            durable.write_text(json.dumps(altered, sort_keys=True, separators=(",", ":")))
            with self.assertRaisesRegex(ValueError, "served"):
                self.observe()
            durable.unlink()
            with self.assertRaisesRegex(ValueError, "served"):
                self.observe()
        finally:
            durable.write_bytes(saved)

    def test_observer_rejects_altered_derived_measurements_and_unselected_job_peaks(self):
        self.seal()
        root = self.root()
        source.observe(self.config, self.store, root, "pilot-fixture", self.storage.revision, clock=lambda: self.now)
        batch = json.loads((root / "pilot-fixture" / "window-00.json").read_text())
        inventory = json.loads(self.store._read("pilot-fixture", self.storage.revision, "source-inventory"))
        for altered in ({"storage_gib_per_cell": [0]}, {"storage_gib_per_cell": [1], "query_seconds": [0]},
                        {"storage_gib_per_cell": [1], "jobs": [{"vcpu": 1, "memory_mib": 10}]}):
            changed = {**batch, "measurements": altered}
            with self.assertRaisesRegex(ValueError, "measurements differ"):
                source.measurements(self.config, self.store, "pilot-fixture", self.storage.revision, 0, changed,
                                    self.storage.frozen, inventory, lambda: self.now)

    def test_consumer_preserves_known_memory_cpu_lower_bound_and_estimate_failures(self):
        self.seal()
        receipt = self.observe()
        limits = receipt["observations"]["limits"]["limits"]
        for measured in (
            {"jobs": [{"vcpu": None, "memory_mib": limits["worker_memory_mib_per_job"] + 1}]},
            {"jobs": [{"vcpu": None, "memory_mib": 1, "vcpu_lower_bound": limits["worker_vcpu_per_job"] + 1}]},
            {"cost_usd": {"estimate": limits["total_incremental_budget_usd"] + 1,
                          "billed": None, "basis": "controlled accepted forecast"}},
        ):
            changed = copy.deepcopy(receipt)
            changed["observations"]["windows"][-1]["measurements"].update(measured)
            changed["observations"]["checks"], changed["outcome"] = source.evaluate(changed["observations"])
            self.assertEqual(changed["outcome"], "fail")
            self.install(changed)
            self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "fail")
            changed["outcome"] = "not-run"
            self.install(changed)
            with self.assertRaisesRegex(ValueError, "independently evaluated"):
                self.consume()

    def test_cpu_capacity_receipt_retains_missing_billing_and_checks_revision(self):
        from modules.insights.tests.devlake_poc import test_worker_cpu_source
        capacity = test_worker_cpu_source.WorkerCpuCapacityTests("runTest")
        capacity.setUp()
        self.addCleanup(capacity.doCleanups)
        jobs = source.worker_resource_source.job_measurements(capacity.fixture.persist())
        self.seal()
        receipt = self.observe()
        receipt["observations"]["windows"][0]["measurements"]["jobs"] = jobs
        receipt["observations"]["checks"], receipt["outcome"] = source.evaluate(receipt["observations"])
        self.assertEqual(receipt["outcome"], "not-run")
        self.install(receipt)
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "not-run")
        for mutation in ("outcome", "revision", "invented_peak", "billing"):
            changed = copy.deepcopy(receipt)
            job = changed["observations"]["windows"][0]["measurements"]["jobs"][0]
            if mutation == "outcome":
                changed["outcome"] = "pass"
            elif mutation == "revision":
                job["cpu_capacity"]["source_revision"] = "f" * 40
            elif mutation == "invented_peak":
                job["vcpu"] = job["cpu_capacity"]["maximum_vcpu"]
            else:
                changed["observations"]["windows"][0]["measurements"]["cost_usd"] = {
                    "estimate": 1, "billed": 1, "basis": "invented complete bill"}
            self.install(changed)
            with self.subTest(mutation=mutation), self.assertRaises(ValueError):
                self.consume()

    def test_entrypoint_refuses_wrong_context_revision_and_mapping_before_reading_state(self):
        arguments = ["--config", str(self.storage.root / "missing-config"), "--store-config", str(self.storage.config),
                     "--root", str(self.root()), "--campaign-id", "pilot-fixture", "--revision", self.storage.revision,
                     "--output", str(self.storage.root / "observation.json")]
        base = {"GITHUB_ACTIONS": "true", "GITHUB_REPOSITORY": "aws-e/adp", "SOURCE_REVISION": self.storage.revision}
        for environment, revision, mapping in (
            ({**base, "GITHUB_ACTIONS": "false"}, self.storage.revision, source.MAPPING.read_bytes()),
            ({**base, "GITHUB_REPOSITORY": "foreign/repository"}, self.storage.revision, source.MAPPING.read_bytes()),
            ({**base, "SOURCE_REVISION": "f" * 40}, self.storage.revision, source.MAPPING.read_bytes()),
            (base, "f" * 40, source.MAPPING.read_bytes()),
            (base, self.storage.revision, b"changed mapping"),
        ):
            with patch.dict(os.environ, environment), \
                    patch.object(source.subprocess, "check_output", side_effect=[revision, mapping]), \
                    patch.object(source.checkpoint_store, "Store", side_effect=AssertionError("read unapproved state")):
                with self.assertRaisesRegex(ValueError, "protected|accepted checkout"):
                    source.main(arguments)
        self.assertFalse((self.storage.root / "observation.json").exists())

    def test_protected_workflow_uses_fresh_private_restore_and_separate_source_pin(self):
        workflow = (source.ROOT / ".github/workflows/devlake-poc-operating-source.yml").read_text()
        for required in ("ref: ${{ inputs.source_revision }}", "persist-credentials: false",
                         "git merge-base --is-ancestor", "environment: adp-devlake-campaign",
                         "allowed-account-ids: ${{ vars.ADP_DEVLAKE_ACCOUNT }}", "umask 077",
                         "operating_criterion_source.py", "devlake-s07-ac01-${{ github.run_id }}-${{ github.run_attempt }}",
                         'mkdir -m 700 "$RUNNER_TEMP/operating-observer"', "if: always()"):
            self.assertIn(required, workflow)
        self.assertNotIn("checkpoint_store.py run-window", workflow)
        self.assertNotIn("operating_batch_source.py", workflow)

    def test_corrupt_missing_or_foreign_sealed_sources_are_refused(self):
        self.seal()
        for stage in ("source-inventory", "batch-05", "window-06"):
            path = self.store.client.path(self.store._key("pilot-fixture", self.storage.revision, stage))
            original = path.read_bytes()
            try:
                path.write_bytes(original.replace(b'"campaign_id":"pilot-fixture"', b'"campaign_id":"foreign"'))
                with self.assertRaises(ValueError):
                    self.observe()
                path.unlink()
                with self.assertRaises(ValueError):
                    self.observe()
            finally:
                path.write_bytes(original)

    def test_protected_cli_fresh_interpreter_restores_same_receipt_without_writes(self):
        self.select_served()
        self.select_billing()
        self.seal(storage_gib=100)
        self.reconcile_billing()
        expected = self.observe()
        self.assertEqual(expected["observations"]["checks"]["bounds"]["query_seconds"]["count"], 24)
        config_path = self.storage.root / "operating-config.json"
        self.storage.write_private(config_path, self.config)
        runner = textwrap.dedent('''
            import functools
            import sys
            from datetime import datetime
            from unittest.mock import patch
            import operating_criterion_source as source
            now, revision = sys.argv[1:3]
            source.observe = functools.partial(source.observe, clock=lambda: datetime.fromisoformat(now))
            def git(arguments, **options):
                return revision if arguments[1] == "rev-parse" else source.MAPPING.read_bytes()
            with patch.object(source.subprocess, "check_output", side_effect=git):
                source.main(sys.argv[3:])
        ''')
        before = {path.relative_to(self.storage.store): path.read_bytes() for path in self.storage.store.rglob("*.json")}
        environment = {**os.environ, "TEST_S3_ROOT": str(self.storage.store), "GITHUB_ACTIONS": "true",
                       "GITHUB_REPOSITORY": "aws-e/adp", "SOURCE_REVISION": self.storage.revision,
                       "PYTHONPATH": os.pathsep.join((str(self.storage.stub), str(source.ROOT / "modules/insights/poc/devlake")))}
        for attempt in range(2):
            output = self.storage.root / f"observation-{attempt}.json"
            result = subprocess.run(
                [sys.executable, "-c", runner, self.now.isoformat(), self.storage.revision,
                 "--config", str(config_path), "--store-config", str(self.storage.config),
                 "--root", str(self.root()), "--campaign-id", "pilot-fixture", "--revision", self.storage.revision,
                 "--output", str(output)], env=environment, text=True, capture_output=True, check=False)
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertEqual(json.loads(output.read_text()), expected)
            self.assertEqual(output.stat().st_mode & 0o777, 0o600)
        self.assertEqual(before, {path.relative_to(self.storage.store): path.read_bytes()
                                  for path in self.storage.store.rglob("*.json")})
        self.install(json.loads(output.read_text()))
        self.assertEqual(self.consume()["criteria"][source.CRITERION]["outcome"], "fail")


if __name__ == "__main__":
    unittest.main()
