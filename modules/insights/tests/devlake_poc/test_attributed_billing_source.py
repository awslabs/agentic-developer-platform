"""Native billing doubles exercise accepted attribution without cloud effects."""

import copy
import hashlib
import json
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

from modules.insights.tests.devlake_poc import test_cost_estimate_source

import attributed_billing_source as source
import billing_source
import cost_estimate_source
import operating_batch_source
import operating_criterion_source
import verify_campaign


class AttributedBillingTests(unittest.TestCase):
    def setUp(self):
        self.fixture = test_cost_estimate_source.CostEstimateTests("runTest")
        self.fixture.setUp()
        self.addCleanup(self.fixture.doCleanups)
        self.config = {"campaign_id": self.fixture.campaign_id, "source_revision": self.fixture.revision,
                       "account": "000000000000", "role": "billing-reader", "label": "private-billing", "region": "us-east-1"}
        self.lower = datetime.fromisoformat(self.fixture.launch["planned_start_at"])
        self.campaign_start = self.lower
        self.upper = self.lower + timedelta(hours=48)
        self.now = self.upper + timedelta(minutes=5)
        self.values = ["1.25", "0.75"]
        self.calls = []
        self.policy = {"scope": source.SCOPE, "campaign_id": self.fixture.campaign_id,
                       "source_revision": self.fixture.revision,
                       "selection_sha256": billing_source.selection(self.config, self.fixture.campaign_id, self.fixture.revision),
                       "starts_at": self.lower.isoformat(), "ends_at": self.upper.isoformat(), "estimate_usd": "6.25",
                       "categories": {category: "selected-aws-account-only" for category in cost_estimate_source.CATEGORIES}}
        self.fixture.config["billing"] = self.config
        self.accept()

    def accept(self):
        self.fixture.native.definition[source.KEY] = copy.deepcopy(self.policy)
        self.fixture.accept()
        self.fixture.seal()
        self.accepted = self.fixture.observe()
        self.manifest = self.fixture.native.manifest
        self.observation = billing_source.observe(self.config, self.fixture.campaign_id, self.fixture.revision,
                                                  self.lower, self.upper, lambda: self.now, read=self.read)
        self.calls.clear()

    def read(self, label, service, operation, *arguments):
        self.assertEqual(label, self.config["label"])
        self.calls.append((service, operation, arguments))
        if service == "sts":
            return {"Account": self.config["account"],
                    "Arn": "arn:aws:sts::000000000000:assumed-role/billing-reader/fixture"}
        if operation == "list-cost-allocation-tags":
            return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined", "Status": "Active",
                                            "LastUpdatedDate": (self.lower - timedelta(days=1)).isoformat()}]}
        self.assertEqual((service, operation), ("ce", "get-cost-and-usage"))
        account = "--group-by" in arguments
        selected = json.loads(arguments[arguments.index("--filter") + 1])
        dimensions = {"Dimensions": {"Key": "LINKED_ACCOUNT", "Values": [self.config["account"]]}}
        self.assertEqual(selected, dimensions if account else {"And": [dimensions,
            {"Tags": {"Key": "adp-campaign", "Values": [self.fixture.campaign_id], "MatchOptions": ["EQUALS"]}}]})
        rows = []
        for index, value in enumerate(self.values):
            metric = {"UnblendedCost": {"Unit": "USD", "Amount": value}}
            rows.append({"TimePeriod": {"Start": (self.lower + timedelta(days=index)).date().isoformat(),
                                        "End": (self.lower + timedelta(days=index + 1)).date().isoformat()},
                         "Estimated": False, "Total": {} if account else metric,
                         "Groups": [{"Keys": ["Usage"], "Metrics": metric}] if account else []})
        return {"ResultsByTime": rows, **({"GroupDefinitions": [{"Type": "DIMENSION", "Key": "RECORD_TYPE"}]} if account else {})}

    def observe(self, read=None):
        return source.observe(self.config, self.accepted, self.observation, self.manifest, self.fixture.limits,
                              clock=lambda: self.now, read=read or self.read)

    def select_forecast_period(self):
        self.lower = self.campaign_start - timedelta(days=1)
        self.upper = datetime.fromisoformat(self.fixture.launch["expires_at"])
        self.now = self.upper + timedelta(days=1)
        self.values = ["1.25"] * (self.upper - self.lower).days
        self.fixture.document["starts_at"] = self.lower.isoformat()
        self.policy.update(starts_at=self.lower.isoformat(), ends_at=self.upper.isoformat())
        self.accept()

    def test_preaccepted_setup_through_expiry_period_can_be_admitted(self):
        self.select_forecast_period()
        self.fixture.pin()
        proof = self.observe()
        cost = source.cost(self.observation, proof, self.manifest, self.fixture.limits)
        self.assertEqual(cost["attributed_period_usd"], "7.50")
        self.assertIsNone(cost["billed"])

    def test_forecast_period_reconciliation_and_readback(self):
        self.select_forecast_period()
        self.check_reconciliation_and_readback()

    def test_forecast_period_reaches_pinned_operating_consumer_without_earning_full_cost_pass(self):
        self.select_forecast_period()
        self.check_operating_consumer()

    def test_billing_period_cannot_omit_setup_or_expiry_days(self):
        self.select_forecast_period()
        for field, value in (("starts_at", self.campaign_start.isoformat()),
                             ("ends_at", (self.upper - timedelta(days=1)).isoformat()),
                             ("ends_at", (self.upper + timedelta(days=1)).isoformat())):
            original = self.policy[field]
            self.policy[field] = value
            self.accept()
            with self.subTest(field=field, value=value), self.assertRaisesRegex(ValueError, "complete accepted forecast"):
                self.fixture.pin()
            self.assertNotIn((self.fixture.campaign_id, self.fixture.revision, "source-inventory"), self.fixture.store.objects)
            self.assertEqual(self.calls, [])
            self.policy[field] = original

    def test_pending_or_unattributed_post_soak_charges_are_not_accepted(self):
        self.select_forecast_period()
        for pending in (True, False):
            def read(*arguments):
                response = self.read(*arguments)
                if "--group-by" in arguments:
                    row = response["ResultsByTime"][-1]
                    if pending:
                        row["Estimated"] = True
                    else:
                        row["Groups"][0]["Metrics"]["UnblendedCost"]["Amount"] = "2.25"
                return response
            with self.subTest(pending=pending), self.assertRaises(
                    billing_source.BillingPending if pending else ValueError):
                self.observe(read)

    def test_fourteen_day_expiry_and_setup_fit_the_bounded_native_read(self):
        self.fixture.launch["expires_at"] = (self.campaign_start + timedelta(days=14)).isoformat()
        self.fixture.document["through_at"] = self.fixture.launch["expires_at"]
        self.select_forecast_period()
        self.fixture.pin()
        cost = source.cost(self.observation, self.observe(), self.manifest, self.fixture.limits)
        self.assertEqual((len(self.observation["daily_actual_usd"]), cost["attributed_period_usd"]), (15, "18.75"))
        self.assertIsNone(cost["billed"])

    def test_native_account_readback_verifies_period_attribution_without_inventing_cleanup_cost(self):
        proof = self.observe()
        cost = source.cost(self.observation, proof, self.manifest, self.fixture.limits)
        self.assertEqual((cost["attributed_period_usd"], cost["estimate"], cost["billed_lower_bound_usd"]), ("2.00", 6.25, "2.00"))
        self.assertIsNone(cost["billed"])
        self.assertIsNone(billing_source.cost_measurement(self.observation, 6.25)["billed"])
        self.assertEqual(sum("--group-by" in call[2] for call in self.calls), 1)
        for private in ("private fixture forecast assumptions", "private-billing", "000000000000", "billing-reader", "Bearer"):
            self.assertNotIn(private, json.dumps(proof))

    def test_account_charges_outside_campaign_adjustments_and_incomplete_days_refuse(self):
        changes = (
            lambda value: value["ResultsByTime"][0]["Groups"][0]["Metrics"]["UnblendedCost"].update(Amount="2"),
            lambda value: value["ResultsByTime"][0]["Groups"][0].update(Keys=["Credit"]),
            lambda value: value["ResultsByTime"][0]["Groups"][0]["Metrics"]["UnblendedCost"].update(Amount="-1"),
            lambda value: value["ResultsByTime"][0].update(Estimated=True),
            lambda value: value["ResultsByTime"][0].update(Total={"UnblendedCost": {"Amount": "1", "Unit": "USD"}}),
            lambda value: value["ResultsByTime"].pop(),
            lambda value: value.update(NextPageToken="more"),
            lambda value: value.update(GroupDefinitions=[]),
        )
        for change in changes:
            def read(*arguments):
                result = self.read(*arguments)
                if "--group-by" in arguments:
                    change(result)
                return result
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.observe(read)

    def test_receipt_mutation_foreign_pins_and_missing_native_acceptance_refuse(self):
        proof = self.observe()
        for change in (
            lambda value: value["account_days"][0]["charges_usd"].update(Usage="0"),
            lambda value: value["account_days"].reverse(),
            lambda value: value["account_days"].pop(),
            lambda value: value["evaluation_receipt"].update(source_revision="f" * 40),
            lambda value: value["evaluation_receipt"]["observations"]["evaluation_contract"]["definition"].pop(source.KEY),
            lambda value: value.update(read_at=self.lower.isoformat()),
        ):
            altered = copy.deepcopy(proof)
            change(altered)
            with self.subTest(change=change), self.assertRaises(ValueError):
                source.cost(self.observation, altered, self.manifest, self.fixture.limits)

    def test_attribution_policy_refuses_before_inventory_publication_when_selection_differs(self):
        self.policy["selection_sha256"] = "f" * 64
        self.accept()
        with self.assertRaisesRegex(ValueError, "preaccepted complete account perimeter"):
            self.fixture.pin()
        self.assertNotIn((self.fixture.campaign_id, self.fixture.revision, "source-inventory"), self.fixture.store.objects)

    def test_absent_categories_and_partial_utc_days_cannot_be_accepted(self):
        for field, value in (("categories", {}), ("starts_at", (self.lower + timedelta(hours=1)).isoformat()),
                             ("estimate_usd", "NaN"), ("source_revision", "foreign")):
            with self.subTest(field=field), self.assertRaises(ValueError):
                source.validate_policy({**self.policy, field: value})

    def test_forecast_mismatch_refuses_before_inventory_publication(self):
        self.policy["estimate_usd"] = "7.25"
        self.accept()
        with self.assertRaisesRegex(ValueError, "forecast differs from accepted estimate"):
            self.fixture.pin()
        self.assertNotIn((self.fixture.campaign_id, self.fixture.revision, "source-inventory"), self.fixture.store.objects)

    def test_missing_acceptance_refuses_before_native_account_reads(self):
        self.accepted = None
        with self.assertRaises(ValueError):
            self.observe()
        self.assertEqual(self.calls, [])

    def test_wrong_or_revoked_role_and_changed_billing_refuse(self):
        for failure in ("initial-role", "revoked-role", "changed-before", "changed-after", "denied-account"):
            self.calls.clear()

            def read(*arguments):
                if "--group-by" in arguments and failure == "denied-account":
                    raise OSError("private provider transport detail")
                result = self.read(*arguments)
                account_read = any("--group-by" in call[2] for call in self.calls)
                if arguments[1] == "sts" and (failure == "initial-role" or failure == "revoked-role" and account_read):
                    result["Arn"] = result["Arn"].replace("billing-reader", "foreign-role")
                if arguments[2] == "get-cost-and-usage" and "--group-by" not in arguments and (
                        failure == "changed-before" or failure == "changed-after" and account_read):
                    result["ResultsByTime"][0]["Total"]["UnblendedCost"]["Amount"] = "2"
                return result

            with self.subTest(failure=failure), self.assertRaises(ValueError) as raised:
                self.observe(read)
            self.assertNotIn("private provider transport detail", str(raised.exception))
            if failure in ("initial-role", "changed-before"):
                self.assertFalse(any("--group-by" in call[2] for call in self.calls))

    def test_bill_precision_preserves_budget_failure_instead_of_rounding_to_a_pass(self):
        self.values = ["100", "0.00000000000000000000000000001"]
        self.accept()
        cost = source.cost(self.observation, self.observe(), self.manifest, self.fixture.limits)
        self.assertEqual(cost["attributed_period_usd"], "100.00000000000000000000000000001")
        self.assertIsNone(cost["billed"])
        result = verify_campaign.operating_bounds({"cost_usd": cost}, self.fixture.limits)
        self.assertEqual(result["status"], "fail")

    def test_reconciliation_seals_attribution_and_replays_without_native_calls(self):
        self.check_reconciliation_and_readback()

    def check_reconciliation_and_readback(self):
        self.fixture.pin()
        store = self.fixture.store
        campaign_id, revision = self.fixture.campaign_id, self.fixture.revision
        parent = "f" * 64
        store.objects[(campaign_id, revision, "window-10")] = b"controlled predecessor"
        inventory = json.loads(store._read(campaign_id, revision, "source-inventory"))
        estimate = cost_estimate_source.from_inventory(self.fixture.config, inventory, store, campaign_id, revision)

        def private_read(path, kind):
            if path.name == "checkpoint.json":
                return {"query_seconds": [], "jobs": [], "storage_gib_per_cell": []}
            index = int(path.stem.split("-")[-1])
            lower = self.campaign_start + timedelta(hours=4 * index)
            return {"batch_id": path.stem, "source_revision": revision, "missing": ["billed-cost"],
                    "source_observations": {cost_estimate_source.KEY: estimate, "billing": billing_source.pending(
                        self.config, campaign_id, revision, lower, lower + timedelta(hours=4))},
                    "measurements": {"cost_usd": {"estimate": 6.25, "billed": None}}}

        with mock.patch.object(store, "verify_final_chain", return_value=parent, create=True), \
                mock.patch.object(store, "restore", return_value=parent, create=True), \
                mock.patch.object(operating_batch_source.resume_campaign, "admitted", return_value=(
                    Path(self.fixture.native.directory.name), {}, self.fixture.limits, self.campaign_start)), \
                mock.patch.object(operating_batch_source.resume_campaign, "_read_private", side_effect=private_read):
            def reconcile():
                return operating_batch_source.reconcile_billing(
                    self.fixture.config, store, Path(self.fixture.native.directory.name), campaign_id, revision,
                    clock=lambda: self.now,
                    billing=lambda *args: billing_source.observe(*args, read=self.read),
                    attribution=lambda *args, **kwargs: source.observe(*args, **kwargs, read=self.read))

            native_read = self.read

            def pending_read(*arguments):
                result = native_read(*arguments)
                if "--group-by" in arguments:
                    result["ResultsByTime"][0]["Estimated"] = True
                return result

            with mock.patch.object(self, "read", side_effect=pending_read):
                self.assertEqual(reconcile()["status"], "pending")
            self.assertNotIn((campaign_id, revision, "billing-reconciliation"), store.objects)
            store.lost_ack = True
            first = reconcile()
            store.lost_ack = False
            self.assertFalse(first["replayed"])
            self.calls.clear()
            second = reconcile()
            self.assertTrue(second["replayed"])
            self.assertEqual(first["receipt_sha256"], second["receipt_sha256"])
            self.assertEqual(self.calls, [])
            readback = operating_batch_source.read_billing(
                self.fixture.config, store, campaign_id, revision, parent, self.campaign_start,
                self.campaign_start + timedelta(hours=48), lambda: self.now)
            self.assertEqual(readback["receipt_sha256"], first["receipt_sha256"])
            cost = source.cost(readback["receipt"]["observation"], readback["receipt"]["attribution"], self.manifest, self.fixture.limits)
            self.assertEqual(cost["attributed_period_usd"], self.observation["tagged_actual_usd"])
            self.assertIsNone(cost["billed"])
            for change in (
                lambda value: value.pop("attribution"),
                lambda value: value["attribution"]["evaluation_receipt"].update(evidence_ref="foreign-acceptance"),
            ):
                altered = copy.deepcopy(readback["receipt"])
                change(altered)
                store.objects[(campaign_id, revision, "billing-reconciliation")] = json.dumps(
                    altered, sort_keys=True, separators=(",", ":")).encode()
                with self.subTest(change=change), self.assertRaises(ValueError):
                    reconcile()
                with self.subTest(change=change), self.assertRaises(ValueError):
                    operating_batch_source.read_billing(
                        self.fixture.config, store, campaign_id, revision, parent, self.campaign_start,
                        self.campaign_start + timedelta(hours=48), lambda: self.now)
            altered = copy.deepcopy(readback["receipt"])
            altered["attribution"]["account_days"][0]["charges_usd"]["Usage"] = "0"
            store.objects[(campaign_id, revision, "billing-reconciliation")] = json.dumps(
                altered, sort_keys=True, separators=(",", ":")).encode()
            with self.assertRaisesRegex(ValueError, "completely attributable"):
                reconcile()

    def operating_receipt(self):
        from modules.insights.tests.devlake_poc import test_s07, test_worker_cpu_source
        cpu = test_worker_cpu_source.WorkerCpuCapacityTests("runTest")
        cpu.setUp()
        self.addCleanup(cpu.doCleanups)
        jobs = operating_criterion_source.worker_resource_source.job_measurements(cpu.fixture.persist())
        windows = [{"batch_id": f"window-{index:02}", "batch_sha256": hashlib.sha256(str(index).encode()).hexdigest(),
                    "reads": [], "measurements": {"jobs": copy.deepcopy(jobs), "storage_gib_per_cell": [1],
                    "query_seconds": [0.2, 0.3], "cost_usd": {"estimate": 6.25, "billed": None, "basis": "accepted forecast"}}}
                   for index in range(12)]
        updates = []
        for index in range(20):
            moment = self.campaign_start + timedelta(hours=48 * index / 19)
            update = {"update_id": f"update-{index}", "revision": f"revision-{index}",
                      "source_at": moment.isoformat(), "provider": "github" if index % 2 else "jira"}
            updates.append(update)
            windows[min(11, int((moment - self.campaign_start).total_seconds() // 14400))]["reads"].append({
                "update_id": update["update_id"], "revision": update["revision"], "authorized": True,
                "read_at": (moment + timedelta(minutes=1)).isoformat(), "observer": "controlled-served-read",
                "evidence_ref": "sha256:" + "e" * 64})
        billed = {"campaign_id": self.fixture.campaign_id, "source_revision": self.fixture.revision,
                  "parent_sha256": "f" * 64, "observation": self.observation, "attribution": self.observe()}
        proof = {"campaign_id": self.fixture.campaign_id, "checkpoint_sha256": "f" * 64,
                 "inventory_sha256": "b" * 64, "frozen_sha256": "c" * 64, "limits_sha256": "d" * 64,
                 "frozen": {"sample_revision": "controlled-frozen-sample", "updates": updates},
                 "limits": {"approved": True, "limits": test_s07.LIMITS}, "windows": windows,
                 "billing": {"receipt": billed, "receipt_sha256": source.measurement_plan.digest(billed)}}
        proof["checks"], outcome = operating_criterion_source.evaluate(proof, self.manifest)
        return {**verify_campaign._pilot_pins(self.manifest), "criterion_id": operating_criterion_source.CRITERION,
                "scenario_id": "SCN-01", "observer": operating_criterion_source.OBSERVER,
                "evidence_ref": operating_criterion_source.SCENARIO, "outcome": outcome, "observations": proof}

    def test_period_attribution_reaches_operating_consumer_without_accepting_unverified_cleanup_costs(self):
        self.check_operating_consumer()

    def check_operating_consumer(self):
        receipt = self.operating_receipt()
        self.assertEqual(receipt["outcome"], "not-run")
        self.assertEqual(receipt["observations"]["checks"]["bounds"]["cost_usd"]["attributed_period_usd"],
                         self.observation["tagged_actual_usd"])
        mapping = json.loads(cost_estimate_source.measurement_plan_source.MAPPING.read_bytes())
        rows = verify_campaign.required_pilot_criteria(mapping)
        raw = {}
        manifest = copy.deepcopy(self.manifest)
        manifest["criteria"] = {}
        for criterion, row in rows.items():
            entry = receipt if criterion == operating_criterion_source.CRITERION else {
                **verify_campaign._pilot_pins(manifest), "criterion_id": criterion, "scenario_id": row["scenario_id"],
                "observer": "controlled-scenario-runner", "evidence_ref": row["scenario_reference"], "outcome": "not-run",
                "observations": {"scenario_execution": {"scope": "offline-contract", "selector": row["scenario_reference"],
                                                        "status": "not-run"}}}
            raw[criterion] = json.dumps(entry, sort_keys=True).encode()
            manifest["criteria"][criterion] = {"ref": criterion, "sha256": hashlib.sha256(raw[criterion]).hexdigest()}
        result = verify_campaign.pilot_document(manifest, mapping, raw.__getitem__)
        self.assertEqual(result["criteria"][operating_criterion_source.CRITERION]["outcome"], "not-run")
        self.assertEqual((result["required_passed"], result["required_not_run"], result["status"]), (0, len(rows), "fail"))
        row = rows[operating_criterion_source.CRITERION]
        for field in ("query_seconds", "jobs", "storage_gib_per_cell"):
            changed = copy.deepcopy(receipt)
            del changed["observations"]["windows"][0]["measurements"][field]
            changed["observations"]["checks"], outcome = operating_criterion_source.evaluate(changed["observations"], self.manifest)
            self.assertEqual(outcome, "not-run")
            changed["outcome"] = "pass"
            with self.subTest(field=field), self.assertRaisesRegex(ValueError, "independently evaluated"):
                operating_criterion_source.validate_receipt(changed, row, self.manifest)


if __name__ == "__main__":
    unittest.main()
