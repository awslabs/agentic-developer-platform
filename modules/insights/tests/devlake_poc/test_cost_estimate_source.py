"""Accepted forecast readback through native acceptance, storage and operating batches."""

import base64
import copy
import hashlib
import io
import json
import subprocess
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc import test_evaluation_contract_source as evaluation_tests
from modules.insights.tests.devlake_poc import test_operating_batch_source as operating_tests
from modules.insights.tests.devlake_poc.test_workload_source import IntentStore

import cost_estimate_source as source
import operating_batch_source


class CostEstimateTests(unittest.TestCase):
    def setUp(self):
        self.native = evaluation_tests.EvaluationContractSourceTests("runTest")
        self.native.setUp()
        self.addCleanup(self.native.doCleanups)
        self.campaign_id = self.native.manifest["campaign_id"]
        self.revision = self.native.pins["source_revision"]
        self.limits = {"approved": True, "limits": {"total_incremental_budget_usd": 100}}
        self.launch = {"campaign_id": self.campaign_id, "revision": self.revision,
                       "planned_start_at": "2026-10-30T00:00:00+00:00", "expires_at": "2026-11-04T00:00:00+00:00",
                       "limits_sha256": source.measurement_plan.digest(self.limits)}
        self.document = {"schema_version": "campaign-cost-estimate/1", "campaign_id": self.campaign_id,
                         "source_revision": self.revision, "starts_at": self.launch["planned_start_at"],
                         "through_at": self.launch["expires_at"], "currency": "USD",
                         "items": {category: {"usd": "1.25", "basis": "private fixture forecast assumptions"}
                                   for category in source.CATEGORIES}, "total_usd": "6.25"}
        self.store = IntentStore()
        self.config = {"campaign_id": self.campaign_id, "source_revision": self.revision,
                       "windows": {f"window-{index:02}": {name: {"source_revision": self.revision}
                                                        for name in ("collection", "profile")} for index in range(12)}}
        self.accept()
        self.seal()

    def accept(self):
        record = self.native.records[source.FIELD]
        record.update(state="recorded", details={source.KEY: self.document})
        Path(self.native.config["readiness_records"][source.FIELD]).write_text(json.dumps(record))
        self.native.definition["readiness"][source.FIELD] = {
            "state": "recorded", "record_sha256": source.measurement_plan.digest(record)}
        digest = source.evaluation_contract.validate(self.native.definition)
        self.native.manifest["evaluation_contract"]["document_sha256"] = digest
        binding = self.native.plans[0]["plan_document"]["devlake_evaluation_contract"]
        binding.update(document_sha256=digest, campaign_id=self.campaign_id)
        directory = Path(self.native.directory.name)
        self.definition_path, self.native_path = directory / "definition.json", directory / "native.json"
        for path, document in ((self.definition_path, self.native.definition), (self.native_path, self.native.config)):
            path.write_text(json.dumps(document))
            path.chmod(0o600)
        self.config[source.KEY] = {"definition": str(self.definition_path), "config": str(self.native_path)}
        self.native.manifest["acceptance_mapping_sha256"] = hashlib.sha256(source.measurement_plan_source.MAPPING.read_bytes()).hexdigest()

    def seal(self):
        files = {name + ".json": base64.b64encode(json.dumps(document).encode()).decode() for name, document in (
            ("manifest", self.native.manifest), ("launch", self.launch), ("approved-limits", self.limits))}
        raw = json.dumps({"campaign_id": self.campaign_id, "revision": self.revision, "files": files}).encode()
        self.store.objects[(self.campaign_id, self.revision, "initial")] = raw
        self.store.parent = hashlib.sha256(raw).hexdigest()

    def observe(self, config=None, store=None, campaign_id=None, revision=None, *, clock=None):
        return source.observe(config or self.config, store or self.store, campaign_id or self.campaign_id,
                              revision or self.revision, read=self.native.native, request=self.native.provider,
                              clock=clock or (lambda: self.native.moment))

    def pin(self):
        return operating_batch_source.publish_inventory(self.config, self.store, self.campaign_id, self.revision,
                                                        estimate=self.observe, clock=lambda: self.native.moment)

    def test_native_accepted_forecast_is_not_the_budget_or_an_actual_bill(self):
        proof = self.observe()
        measured = source.validate(proof, self.store, self.campaign_id, self.revision)
        self.assertEqual(measured["estimate_usd"], 6.25)
        self.assertNotEqual(measured["estimate_usd"], self.limits["limits"]["total_incremental_budget_usd"])
        self.assertNotIn("billed", measured)
        self.assertEqual(measured["requirement_revision"], self.native.requirement)
        for secret in ("controlled-secret", "private fixture forecast assumptions", self.native.body):
            self.assertNotIn(secret, json.dumps(measured))

    def test_forecast_rejects_missing_categories_bad_arithmetic_and_unbounded_amounts(self):
        for field, value in (("currency", "EUR"), ("campaign_id", "foreign"), ("source_revision", "f" * 40),
                             ("total_usd", "100"), ("total_usd", "NaN"), ("total_usd", "-1"),
                             ("total_usd", 6.25), ("items", {}), ("through_at", self.document["starts_at"])):
            altered = {**self.document, field: value}
            with self.subTest(field=field, value=value), self.assertRaises(ValueError):
                source.validate_estimate(altered, self.native.manifest, self.launch, self.limits)
        for value in ("NaN", "-1", "1e3", None, True):
            altered = copy.deepcopy(self.document)
            altered["items"]["compute"]["usd"] = value
            with self.subTest(value=value), self.assertRaises(ValueError):
                source.validate_estimate(altered, self.native.manifest, self.launch, self.limits)
        altered = copy.deepcopy(self.document)
        altered["items"]["compute"]["basis"] = ""
        with self.assertRaisesRegex(ValueError, "explicit basis"):
            source.validate_estimate(altered, self.native.manifest, self.launch, self.limits)

    def test_even_an_accepted_forecast_cannot_exceed_the_launch_ceiling(self):
        self.document["items"]["compute"]["usd"] = "100"
        self.document["total_usd"] = "105"
        for ceiling in (100, 1000):
            self.limits["limits"]["total_incremental_budget_usd"] = ceiling
            self.launch["limits_sha256"] = source.measurement_plan.digest(self.limits)
            self.accept()
            self.seal()
            with self.subTest(ceiling=ceiling), self.assertRaisesRegex(ValueError, "exceeds the approved"):
                self.pin()
        self.assertNotIn((self.campaign_id, self.revision, "source-inventory"), self.store.objects)

    def test_forecast_must_be_accepted_before_its_period_and_pilot(self):
        self.native.plans[0]["created_at"] = "2026-10-30T00:00:01+00:00"
        with self.assertRaisesRegex(ValueError, "not accepted before"):
            self.observe()
        self.native.plans[0]["created_at"] = "2026-10-29T00:00:00+00:00"
        self.document["starts_at"] = "2026-10-28T00:00:00+00:00"
        self.accept()
        self.seal()
        with self.assertRaisesRegex(ValueError, "after its forecast period"):
            self.observe()

    def test_missing_superseded_and_changed_native_acceptance_refuse(self):
        original = copy.deepcopy(self.native.plans)
        for plans in ([], [{**original[0], "superseded_at": "2026-10-30T00:00:00Z"}],
                      [{**original[0], "plan_hash": "f" * 64}]):
            self.native.plans = plans
            with self.subTest(plans=bool(plans)), self.assertRaises(ValueError):
                self.observe()
        self.native.plans = original
        self.native.body += " changed"
        with self.assertRaisesRegex(ValueError, "requirement"):
            self.observe()

    def test_changed_record_or_receipt_pins_cannot_replace_accepted_amount(self):
        proof = self.observe()
        for field in ("run_id", "source_revision", "definition_revision", "criterion_id"):
            altered = copy.deepcopy(proof)
            altered["evaluation_receipt"][field] = "foreign"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "campaign pins"):
                source.validate(altered, self.store, self.campaign_id, self.revision)
        altered = copy.deepcopy(proof)
        altered["record"]["details"][source.KEY]["total_usd"] = "0"
        with self.assertRaisesRegex(ValueError, "not bound to native acceptance"):
            source.validate(altered, self.store, self.campaign_id, self.revision)

    def test_lost_ack_and_fresh_reader_reuse_the_same_private_proof(self):
        self.store.lost_ack = True
        digest = self.pin()
        previous_calls = list(self.native.calls)
        fresh = IntentStore()
        fresh.objects, fresh.parent = copy.deepcopy(self.store.objects), self.store.parent
        self.store = fresh
        self.native.plans = []
        self.assertEqual(self.pin(), digest)
        self.assertEqual(self.native.calls, previous_calls)
        stored = json.loads(self.store._read(self.campaign_id, self.revision, "source-inventory"))
        self.assertEqual(source.from_inventory(self.config, stored, self.store, self.campaign_id, self.revision)["estimate_usd"], 6.25)

    def test_omitted_foreign_or_corrupt_private_proof_refuses(self):
        self.pin()
        key = (self.campaign_id, self.revision, "source-inventory")
        original = self.store.objects[key]
        for change in (lambda value: value.pop(source.KEY),
                       lambda value: value[source.KEY].update(initial_sha256="f" * 64),
                       lambda value: value[source.KEY]["record"].update(state="unverified")):
            stored = json.loads(original)
            change(stored)
            self.store.objects[key] = json.dumps(stored, sort_keys=True, separators=(",", ":")).encode()
            with self.assertRaisesRegex(ValueError, "inventory differs"):
                operating_batch_source.verify_inventory(self.config, self.store, self.campaign_id, self.revision)
        self.store.objects[key] = original
        with self.assertRaisesRegex(ValueError, "inventory differs"):
            operating_batch_source.verify_inventory({key: value for key, value in self.config.items() if key != source.KEY},
                                                    self.store, self.campaign_id, self.revision)

    def test_pin_inventory_cli_uses_actual_native_acceptance_reader(self):
        path = Path(self.native.directory.name) / "sources.json"
        path.write_text(json.dumps(self.config))
        path.chmod(0o600)
        with mock.patch.object(operating_batch_source.checkpoint_store, "Store", return_value=self.store), \
                mock.patch.object(source.measurement_plan_source.native_source, "gateway_read", side_effect=self.native.native), \
                mock.patch.object(source.measurement_plan_source.source_reader, "_github", side_effect=self.native.provider), \
                redirect_stdout(io.StringIO()) as printed:
            status = operating_batch_source.main(["--pin-inventory", "--config", str(path), "--store-config", str(path),
                "--campaign-id", self.campaign_id, "--revision", self.revision], clock=lambda: self.native.moment)
        self.assertEqual(status, 0)
        self.assertEqual(json.loads(printed.getvalue())["scope"], "independent-source-inventory")
        self.assertTrue(self.native.calls)

    def test_oversized_inventory_is_refused_before_immutable_storage_write(self):
        with mock.patch.object(operating_batch_source.checkpoint_store, "MAX_SNAPSHOT", 1024):
            with self.assertRaisesRegex(ValueError, "private snapshot bound"):
                self.pin()
        self.assertNotIn((self.campaign_id, self.revision, "source-inventory"), self.store.objects)

    def test_estimate_does_not_bypass_startup_preflight_or_workflow_order(self):
        path = Path(self.native.directory.name) / "sources.json"
        path.write_text(json.dumps(self.config))
        path.chmod(0o600)
        with mock.patch.object(operating_batch_source.checkpoint_store, "Store", side_effect=AssertionError("storage contacted")), \
                redirect_stderr(io.StringIO()):
            self.assertEqual(operating_batch_source.main(["--preflight", "--config", str(path),
                "--campaign-id", self.campaign_id, "--revision", self.revision]), 1)
        workflow = (source.measurement_plan.ROOT / ".github/workflows/devlake-poc-qualify.yml").read_text()
        recovery = workflow.split("  fixture-recovery:\n", 1)[1].split("  window-00:\n", 1)[0]
        self.assertLess(recovery.index("--preflight --config"), recovery.index("checkpoint_store.py publish-initial"))
        self.assertLess(recovery.index("checkpoint_store.py publish-initial"), recovery.index("--pin-inventory --config"))
        self.assertLess(recovery.index("--pin-inventory --config"), recovery.index("fixture_recovery.py \\"))

    def test_unrecorded_forecast_is_not_an_accepted_estimate(self):
        record = self.native.records[source.FIELD]
        record["state"] = "unverified"
        Path(self.native.config["readiness_records"][source.FIELD]).write_text(json.dumps(record))
        self.native.definition["readiness"][source.FIELD] = {
            "state": "unverified", "record_sha256": source.measurement_plan.digest(record)}
        digest = source.evaluation_contract.validate(self.native.definition)
        self.native.manifest["evaluation_contract"]["document_sha256"] = digest
        self.native.plans[0]["plan_document"]["devlake_evaluation_contract"]["document_sha256"] = digest
        self.definition_path.write_text(json.dumps(self.native.definition))
        self.seal()
        with self.assertRaisesRegex(ValueError, "not bound to native acceptance"):
            self.pin()

    def test_delayed_billing_keeps_accepted_forecast_without_promoting_daily_charges(self):
        billing = operating_batch_source.billing_source
        self.config["billing"] = {"campaign_id": self.campaign_id, "source_revision": self.revision,
                                  "account": "000000000000", "role": "billing-reader",
                                  "label": "fixture-billing", "region": "us-east-1"}
        self.pin()
        selected = self.config["billing"]
        inventory = json.loads(self.store._read(self.campaign_id, self.revision, "source-inventory"))
        estimate = source.from_inventory(self.config, inventory, self.store, self.campaign_id, self.revision)
        self.store.objects[(self.campaign_id, self.revision, "window-10")] = b"fixture-predecessor"
        start = datetime.fromisoformat(self.launch["planned_start_at"])
        calls = []
        estimated_usd = [6.25]

        def native_billing(label, service, operation, *arguments):
            self.assertEqual(label, selected["label"])
            calls.append(operation)
            if service == "sts":
                return {"Account": selected["account"], "Arn":
                        "arn:aws:sts::000000000000:assumed-role/billing-reader/fixture"}
            if operation == "list-cost-allocation-tags":
                return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined",
                    "Status": "Active", "LastUpdatedDate": (start - timedelta(days=1)).isoformat()}]}
            self.assertEqual(operation, "get-cost-and-usage")
            return {"ResultsByTime": [{"TimePeriod": {
                "Start": (start + timedelta(days=index)).date().isoformat(),
                "End": (start + timedelta(days=index + 1)).date().isoformat()}, "Groups": [], "Estimated": False,
                "Total": {"UnblendedCost": {"Unit": "USD", "Amount": "1.25"}}} for index in range(2)]}

        def private_read(path, kind):
            if path.name == "checkpoint.json":
                return {"query_seconds": [], "jobs": [], "storage_gib_per_cell": []}
            index = int(path.stem.split("-")[-1])
            lower = start + timedelta(hours=4 * index)
            return {"batch_id": path.stem, "source_revision": self.revision, "missing": ["billed-cost"],
                    "source_observations": {source.KEY: estimate, "billing": billing.pending(
                        selected, self.campaign_id, self.revision, lower, lower + timedelta(hours=4))},
                    "measurements": {"cost_usd": {"estimate": estimated_usd[0], "billed": None}}}

        with mock.patch.object(self.store, "verify_final_chain", return_value="f" * 64, create=True), \
                mock.patch.object(self.store, "restore", return_value="f" * 64, create=True), \
                mock.patch.object(operating_batch_source.resume_campaign, "admitted", return_value=(
                    Path(self.native.directory.name), {}, self.limits, start)), \
                mock.patch.object(operating_batch_source.resume_campaign, "_read_private", side_effect=private_read), \
                mock.patch.object(source.verify_campaign, "operating_bounds", wraps=source.verify_campaign.operating_bounds) as bounds:
            def reconcile():
                return operating_batch_source.reconcile_billing(self.config, self.store, Path(self.native.directory.name),
                    self.campaign_id, self.revision, clock=lambda: self.native.moment,
                    billing=lambda *arguments: billing.observe(*arguments, read=native_billing))

            self.assertEqual(reconcile()["status"], "unavailable")
            cost = bounds.call_args.args[0]["cost_usd"]
            self.assertEqual((cost["estimate"], cost["billed"], cost["tagged_actual_usd"]), (6.25, None, "2.50"))
            self.assertEqual(calls, ["get-caller-identity", "list-cost-allocation-tags", "get-cost-and-usage"])
            self.assertTrue(reconcile()["replayed"])
            estimated_usd[0] = 0
            with self.assertRaisesRegex(ValueError, "pending selection"):
                reconcile()

    def test_operating_batch_and_fresh_process_keep_estimate_separate_from_billing(self):
        operating = operating_tests.OperatingBatchSourceTests("runTest")
        operating.setUp()
        self.addCleanup(operating.doCleanups)
        self.campaign_id = "pilot-fixture"
        self.native.manifest["campaign_id"] = self.campaign_id
        self.config = operating.config
        self.launch = operating.storage.launch
        self.limits = json.loads((operating.storage.pilot / "approved-limits.json").read_text())
        self.document.update(campaign_id=self.campaign_id, starts_at=self.launch["planned_start_at"], through_at=self.launch["expires_at"])
        self.native.workflow["created_at"] = self.launch["planned_start_at"]
        self.native.moment = operating.now
        self.accept()
        initial_path = next(operating.storage.store.rglob("initial.json"))
        initial = json.loads(initial_path.read_bytes())
        initial["files"]["manifest.json"] = base64.b64encode(json.dumps(self.native.manifest).encode()).decode()
        initial_path.write_bytes(json.dumps(initial, sort_keys=True, separators=(",", ":")).encode())
        self.store = operating.store
        self.pin()
        self.assertEqual(operating.publish()["status"], "incomplete")
        sealed = json.loads(self.store._read(self.campaign_id, self.revision, "batch-00"))
        batch = json.loads(base64.b64decode(sealed["files"]["window-00.json"]))
        self.assertEqual(batch["measurements"]["cost_usd"]["estimate"], 6.25)
        self.assertIsNone(batch["measurements"]["cost_usd"]["billed"])
        self.assertIn("billed-cost", batch["missing"])
        for value in ("private fixture forecast assumptions", "controlled-secret"):
            self.assertNotIn(value, json.dumps(batch))
        fresh_root = Path(tempfile.mkdtemp(dir=operating.storage.root))
        resumed = operating.storage.call("run-window", fresh_root, 0)
        self.assertEqual(resumed.returncode, 0, resumed.stderr)
        checkpoint = json.loads((fresh_root / self.campaign_id / "checkpoint.json").read_bytes())
        self.assertEqual(checkpoint["cost_usd"]["estimate"], 6.25)
        self.assertIsNone(checkpoint["cost_usd"]["billed"])
        path = Path(self.native.directory.name) / "sources.json"
        path.write_text(json.dumps(self.config))
        path.chmod(0o600)
        self.definition_path.unlink()
        self.native_path.unlink()
        child = subprocess.run([sys.executable, str(Path(operating_batch_source.__file__)), "--pin-inventory",
            "--config", str(path), "--store-config", str(operating.storage.config),
            "--campaign-id", self.campaign_id, "--revision", self.revision],
            env=operating.storage.environment, capture_output=True, text=True, timeout=30)
        self.assertEqual(child.returncode, 0, child.stderr)
        self.assertEqual(json.loads(child.stdout)["sha256"], hashlib.sha256(
            self.store._read(self.campaign_id, self.revision, "source-inventory")).hexdigest())
        batch_path = next(operating.storage.store.rglob("batch-00.json"))
        for change in (lambda value: value["measurements"]["cost_usd"].update(estimate=0),
                       lambda value: value["measurements"]["cost_usd"].update(billed=6.25),
                       lambda value: value["source_observations"][source.KEY].update(proof_sha256="f" * 64)):
            altered = copy.deepcopy(batch)
            change(altered)
            sealed["files"]["window-00.json"] = base64.b64encode(json.dumps(altered).encode()).decode()
            batch_path.write_text(json.dumps(sealed))
            with self.assertRaisesRegex(ValueError, "cost estimate differs"):
                operating.publish()


if __name__ == "__main__":
    unittest.main()
