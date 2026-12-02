"""Exercise accepted estimate calculations without treating forecasts as bills."""

import copy
import hashlib
import json
import os
import subprocess
import sys
import textwrap
import unittest
from datetime import datetime, timedelta
from unittest.mock import patch

from modules.insights.tests.devlake_poc import test_attributed_billing_source, test_s07

import cost_calculation
import cost_estimate_source
import operating_criterion_source
import verify_campaign


def calculation(forecast):
    document = {field: forecast[field] for field in (
        "campaign_id", "source_revision", "starts_at", "through_at", "currency", "total_usd")}
    units = {"compute": "instance-hour", "storage": "gib-month", "transfer": "gib",
             "provider": "request", "retained": "gib-month"}
    document.update(scope=cost_calculation.SCOPE, items={category: [{
        "unit": units[category], "quantity": "1", "unit_rate_usd": item["usd"],
        "basis_sha256": hashlib.sha256(item["basis"].encode()).hexdigest()}]
        for category, item in forecast["items"].items()})
    return document


class CostCalculationTests(unittest.TestCase):
    def setUp(self):
        self.billing = test_attributed_billing_source.AttributedBillingTests("runTest")
        self.billing.setUp()
        self.addCleanup(self.billing.doCleanups)
        self.fixture = self.billing.fixture
        self.limits = {"approved": True, "limits": test_s07.LIMITS}
        self.document = calculation(self.fixture.document)
        self.fixture.native.definition[cost_calculation.KEY] = self.document
        self.billing.accept()
        self.proof = cost_estimate_source.calculation_proof(
            self.billing.accepted, self.fixture.store, self.fixture.campaign_id, self.fixture.revision)

    def operating(self):
        receipt = self.billing.operating_receipt()
        receipt["observations"][cost_calculation.KEY] = copy.deepcopy(self.proof)
        receipt["observations"]["checks"], receipt["outcome"] = operating_criterion_source.evaluate(
            receipt["observations"], self.billing.manifest)
        return receipt

    def test_native_accepted_calculation_can_qualify_operating_estimate_without_inventing_billed_cost(self):
        receipt = self.operating()
        self.assertEqual(receipt["outcome"], "pass")
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["cost_usd"]["estimate"], 6.25)
        self.assertIsNone(receipt["observations"]["checks"]["bounds"]["cost_usd"]["billed"])
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["cost_usd"]["qualification_basis"],
                         "accepted-calculated-estimate")
        mapping = json.loads(cost_estimate_source.measurement_plan_source.MAPPING.read_bytes())
        row = verify_campaign.required_pilot_criteria(mapping)[operating_criterion_source.CRITERION]
        operating_criterion_source.validate_receipt(receipt, row, self.billing.manifest)

    def test_private_assumptions_are_not_published_in_calculation_proof(self):
        serialized = json.dumps(self.proof)
        self.assertNotIn("private fixture forecast assumptions", serialized)
        self.assertNotIn("controlled-secret", serialized)
        self.assertEqual(cost_calculation.verify(self.proof, self.billing.manifest, self.limits, []), 6.25)

    def test_calculation_requires_complete_rates_units_and_correct_arithmetic(self):
        for change in (
            lambda document: document["items"].pop("retained"),
            lambda document: document["items"].update(provider=[]),
            lambda document: document["items"]["compute"][0].update(quantity=True),
            lambda document: document["items"]["compute"][0].update(unit_rate_usd="NaN"),
            lambda document: document["items"]["compute"][0].update(unit="gib-month"),
            lambda document: document["items"]["compute"][0].pop("basis_sha256"),
            lambda document: document.update(total_usd="6.24"),
            lambda document: document.update(through_at=document["starts_at"]),
        ):
            altered = copy.deepcopy(self.document)
            change(altered)
            with self.subTest(change=change), self.assertRaises(ValueError):
                cost_calculation.validate(altered)

    def test_decimal_calculation_rounds_up_instead_of_hiding_fractional_cost(self):
        document = copy.deepcopy(self.document)
        for rows in document["items"].values():
            rows[0].update(quantity="0.000001", unit_rate_usd="0.000001")
        document["total_usd"] = "0.000005"
        self.assertEqual(str(sum(cost_calculation.validate(document).values())), "0.000005")
        document["total_usd"] = "0"
        with self.assertRaises(ValueError):
            cost_calculation.validate(document)

    def test_calculation_cannot_replace_accepted_forecast_or_pricing_basis(self):
        for change in (
            lambda document: document.update(source_revision="f" * 40),
            lambda document: document["items"]["compute"][0].update(basis_sha256="f" * 64),
        ):
            altered = copy.deepcopy(self.document)
            change(altered)
            with self.subTest(change=change), self.assertRaises(ValueError):
                cost_calculation.validate_forecast(altered, self.fixture.document)

    def test_missing_foreign_or_altered_native_acceptance_refuses(self):
        for change in (
            lambda proof: proof.pop("evaluation_receipt"),
            lambda proof: proof["evaluation_receipt"].update(source_revision="f" * 40),
            lambda proof: proof["evaluation_receipt"]["observations"]["evaluation_contract"]["definition"].pop(cost_calculation.KEY),
            lambda proof: proof.update(campaign_expires_at="2026-11-20T00:00:00+00:00"),
            lambda proof: proof["evaluation_receipt"]["observations"]["evaluation_contract"]["definition"][cost_calculation.KEY].update(total_usd="1.25"),
        ):
            altered = copy.deepcopy(self.proof)
            change(altered)
            with self.subTest(change=change), self.assertRaises(ValueError):
                cost_calculation.verify(altered, self.billing.manifest, self.limits, [])

    def test_legacy_estimate_stays_unqualified(self):
        del self.fixture.native.definition[cost_calculation.KEY]
        self.billing.accept()
        self.assertIsNone(cost_estimate_source.calculation_proof(
            self.billing.accepted, self.fixture.store, self.fixture.campaign_id, self.fixture.revision))
        self.assertEqual(self.billing.operating_receipt()["outcome"], "not-run")

    def test_every_window_requires_independent_measurements(self):
        original = self.operating()["observations"]
        for field in operating_criterion_source.MEASUREMENTS:
            for window in (0, 5, 11):
                proof = copy.deepcopy(original)
                del proof["windows"][window]["measurements"][field]
                if field == "cost_usd":
                    proof.pop("billing")
                with self.subTest(field=field, window=window):
                    self.assertEqual(operating_criterion_source.evaluate(proof, self.billing.manifest)[1], "not-run")

    def test_changed_window_estimate_or_calculation_refuses(self):
        original = self.operating()["observations"]
        for change in (
                lambda proof: proof["windows"][0]["measurements"]["cost_usd"].update(estimate=0),
                lambda proof: proof[cost_calculation.KEY]["evaluation_receipt"].update(source_revision="f" * 40),
                lambda proof: proof[cost_calculation.KEY].update(campaign_started_at="2026-10-01T00:00:00+00:00")):
            proof = copy.deepcopy(original)
            change(proof)
            with self.subTest(change=change), self.assertRaises(ValueError):
                operating_criterion_source.evaluate(proof, self.billing.manifest)

    def test_measured_charges_invalidate_an_obsolete_estimate_without_hiding_budget_failure(self):
        for actual, outcome in (("7", "not-run"), ("101", "fail")):
            self.billing.values = [actual, "0"]
            self.billing.accept()
            receipt = self.operating()
            with self.subTest(actual=actual):
                self.assertEqual(receipt["outcome"], outcome)
                self.assertIsNone(receipt["observations"]["checks"]["bounds"]["cost_usd"]["billed"])

    def test_known_resource_failures_survive_missing_other_measurements(self):
        proof = self.operating()["observations"]
        proof["windows"][0]["measurements"]["jobs"][0]["memory_mib"] = 4097
        del proof["windows"][1]["measurements"]["query_seconds"]
        self.assertEqual(operating_criterion_source.evaluate(proof, self.billing.manifest)[1], "fail")

    def test_calculated_estimate_cannot_widen_frozen_operating_ceilings(self):
        original = self.operating()["observations"]
        for field in ("worker_vcpu_per_job", "worker_memory_mib_per_job", "incremental_storage_gib_per_cell",
                      "total_incremental_budget_usd"):
            proof = copy.deepcopy(original)
            proof["limits"]["limits"][field] *= 10
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "frozen operating ceilings"):
                operating_criterion_source.evaluate(proof, self.billing.manifest)


class CalculatedOperatingPipelineTests(unittest.TestCase):
    def setUp(self):
        from modules.insights.tests.devlake_poc import test_operating_criterion_source, test_worker_cpu_source
        self.pipeline = test_operating_criterion_source.OperatingCriterionSourceTests("runTest")
        self.pipeline.setUp()
        self.addCleanup(self.pipeline.doCleanups)
        self.capacity = test_worker_cpu_source.WorkerCpuCapacityTests("runTest")
        self.capacity.setUp()
        self.addCleanup(self.capacity.doCleanups)
        pipeline, history = self.pipeline, self.capacity.fixture
        acceptance = history.acceptance
        acceptance.campaign_id = history.campaign_id = "pilot-fixture"
        acceptance.native.manifest["campaign_id"] = acceptance.campaign_id
        acceptance.config = history.config = pipeline.config
        acceptance.launch = pipeline.storage.launch
        acceptance.limits = json.loads((pipeline.storage.pilot / "approved-limits.json").read_text())
        acceptance.document.update(campaign_id=acceptance.campaign_id,
                                   starts_at=acceptance.launch["planned_start_at"],
                                   through_at=acceptance.launch["expires_at"])
        acceptance.native.definition[cost_calculation.KEY] = calculation(acceptance.document)
        acceptance.native.workflow["created_at"] = acceptance.launch["planned_start_at"]
        acceptance.native.moment = pipeline.now
        acceptance.accept()
        history.accept_policy()
        acceptance.store = history.store = pipeline.store
        pipeline.manifest["evaluation_contract"] = copy.deepcopy(acceptance.native.manifest["evaluation_contract"])
        pipeline.manifest["requirements"] = copy.deepcopy(acceptance.native.manifest["requirements"])
        acceptance.native.workflow["head_sha"] = pipeline.manifest["pilot"]["dispatch_revision"]
        pipeline.storage.write_private(pipeline.storage.pilot / "manifest.json", pipeline.manifest)
        for index, update in enumerate(pipeline.storage.frozen["updates"]):
            hours = 0 if index == 0 else 4 * (1 + (index - 1) * 12 // 19)
            moment = pipeline.storage.start + timedelta(hours=hours)
            if index not in (0, 19):
                moment -= timedelta(minutes=1)
            if index == 19:
                moment = pipeline.storage.start + timedelta(hours=48)
            update["source_at"] = moment.isoformat()
        pipeline.select_served()
        for selected in pipeline.config["windows"].values():
            selected["workload"] = history.workload
        history.workload["job"] = pipeline.config["windows"]["window-00"]["collection"]["job"]

    def seal(self):
        import checkpoint_store
        import collection_result_source
        import operating_batch_source
        pipeline, history = self.pipeline, self.capacity.fixture
        operating_batch_source.publish_inventory(
            pipeline.config, pipeline.store, "pilot-fixture", pipeline.storage.revision,
            storage=pipeline.storage_observation, estimate=history.acceptance.observe, clock=lambda: pipeline.now)
        for window in range(12):
            beginning = pipeline.storage.start + timedelta(hours=4 * window)
            history.start = (beginning + timedelta(hours=2)).replace(microsecond=0)
            pipeline.now = history.now = beginning + timedelta(hours=4, minutes=1)
            history.runtime_id = hashlib.sha256(f"container-{window}".encode()).hexdigest()
            history.termination.update(
                job_uid=f"00000000-0000-4000-8000-{window + 1:012}",
                pod_uid=f"00000000-0000-4000-8001-{window + 1:012}",
                container_id_sha256=hashlib.sha256(("containerd://" + history.runtime_id).encode()).hexdigest(),
                attempt_id_sha256=hashlib.sha256(f"attempt-{window}".encode()).hexdigest(),
                container_started_at=history.start.isoformat(),
                attempt_started_at=(history.start + timedelta(seconds=1)).isoformat(),
                attempt_completed_at=(history.start + timedelta(seconds=4)).isoformat(),
                terminated_at=(history.start + timedelta(seconds=4)).isoformat(),
                terminated_before=(history.start + timedelta(seconds=5)).isoformat())
            self.capacity.documents = self.capacity.native_documents()
            pipeline.fixture.collection.observed.update(
                attempt_id=f"attempt-{window}",
                created_at=(beginning + timedelta(minutes=30)).isoformat(),
                attempt_started_at=history.termination["attempt_started_at"],
                completed_at=history.termination["attempt_completed_at"])
            collection = pipeline.fixture.collection
            batch_id = collection.identity(collection.job_id, collection.observed["attempt_id"])
            collection.receipt["batch_id"] = batch_id
            collection.batch.update(batch_id=batch_id, manifest_batch_id=batch_id)
            history.documents = history.metrics()
            sample = {field: history.termination[field] for field in (
                "source_revision", "job_uid", "image", "attempt_id_sha256", "pod_uid", "container_id_sha256", "resource_limits")}
            sample.update(scope="independent-kubernetes-pod-metrics-sample",
                          sampled_at=(history.start + timedelta(seconds=2)).isoformat(), vcpu=0.1, memory_mib=10)
            assignment = {field: history.termination[field] for field in ("job_uid", "image")}
            with patch.object(collection_result_source, "datetime", wraps=datetime) as native_clock:
                native_clock.now.return_value = pipeline.now
                operating_batch_source.publish(
                    pipeline.config, pipeline.store, pipeline.root(), "pilot-fixture", pipeline.storage.revision, window,
                    collection=pipeline.fixture.collect, profile=pipeline.fixture.profile,
                    storage=pipeline.storage_observation, served=pipeline.served, clock=lambda: pipeline.now,
                    sleeper=lambda _: self.fail("unexpected wait"), workload_admit=lambda *args, **kwargs: assignment,
                    workload_sample=lambda *args, **kwargs: sample, workload_termination=lambda *args: history.termination)
            checkpoint_store.run_window(pipeline.store, pipeline.root(), "pilot-fixture", pipeline.storage.revision,
                                        window, clock=lambda: pipeline.now, sleeper=lambda _: self.fail("unexpected wait"))

    def test_production_sources_restore_and_qualify_only_s07_through_protected_consumers(self):
        import source_reader
        self.seal()
        pipeline = self.pipeline
        receipt = pipeline.observe()
        self.assertEqual(receipt["outcome"], "pass")
        self.assertIsNone(receipt["observations"]["checks"]["bounds"]["cost_usd"]["billed"])
        self.assertEqual(receipt["observations"]["checks"]["freshness"]["matched"], 20)
        config_path = pipeline.storage.root / "operating-config.json"
        pipeline.storage.write_private(config_path, pipeline.config)
        self.capacity.fixture.acceptance.definition_path.unlink()
        self.capacity.fixture.acceptance.native_path.unlink()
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
        environment = {**os.environ, "TEST_S3_ROOT": str(pipeline.storage.store), "GITHUB_ACTIONS": "true",
                       "GITHUB_REPOSITORY": "aws-e/adp", "SOURCE_REVISION": pipeline.storage.revision,
                       "PYTHONPATH": os.pathsep.join((str(pipeline.storage.stub), str(operating_criterion_source.ROOT / "modules/insights/poc/devlake")))}
        before = {path: path.read_bytes() for path in pipeline.storage.store.rglob("*.json")}
        output = pipeline.storage.root / "calculated-observation.json"
        result = subprocess.run([sys.executable, "-c", runner, pipeline.now.isoformat(), pipeline.storage.revision,
                                 "--config", str(config_path), "--store-config", str(pipeline.storage.config),
                                 "--root", str(pipeline.root()), "--campaign-id", "pilot-fixture",
                                 "--revision", pipeline.storage.revision, "--output", str(output)],
                                env=environment, text=True, capture_output=True, timeout=60)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(json.loads(output.read_bytes()), receipt)
        self.assertEqual(before, {path: path.read_bytes() for path in pipeline.storage.store.rglob("*.json")})
        pipeline.install(receipt)
        closure = pipeline.consume()
        self.assertEqual(closure["criteria"][operating_criterion_source.CRITERION]["outcome"], "pass")
        self.assertNotEqual(closure["status"], "pass")
        bindings = {key: value for key, value in pipeline.closure.bindings.items() if not key.startswith("S08-")}
        reader = source_reader.approved_reader(pipeline.manifest, pipeline.closure.plan, bindings, pipeline.request)
        pilot = verify_campaign.pilot_document(pipeline.manifest, pipeline.closure.plan, reader)
        self.assertEqual(pilot["criteria"][operating_criterion_source.CRITERION]["outcome"], "pass")
        self.assertNotEqual(pilot["status"], "pass")
        for change in (lambda value: value.update(observer="controlled-scenario-runner"),
                       lambda value: value["observations"].pop(cost_calculation.KEY),
                       lambda value: value["observations"]["windows"][0]["measurements"].pop("jobs"),
                       lambda value: value.update(source_revision="f" * 40)):
            altered = copy.deepcopy(receipt)
            change(altered)
            pipeline.install(altered)
            with self.subTest(change=change), self.assertRaises(ValueError):
                pipeline.consume()


if __name__ == "__main__":
    unittest.main()
