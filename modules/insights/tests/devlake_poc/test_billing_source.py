"""Controlled Cost Explorer transport contracts for tagged, incomplete billing."""

import copy
import json
import sys
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

SOURCE = Path(__file__).resolve().parents[2] / "poc" / "devlake"
sys.path.insert(0, str(SOURCE))

import billing_source


class BillingSourceTests(unittest.TestCase):
    def test_extended_daily_billing_period_remains_bounded(self):
        lower = datetime(2026, 11, 1, 23, tzinfo=timezone.utc)
        self.assertEqual(billing_source.billing_period(lower, lower + timedelta(days=16)),
                         {"Start": "2026-11-01", "End": "2026-11-18"})
        for upper in (lower, lower - timedelta(days=1), lower + timedelta(days=16, seconds=1)):
            with self.subTest(upper=upper), self.assertRaisesRegex(ValueError, "bounded"):
                billing_source.billing_period(lower, upper)

    def setUp(self):
        self.revision = "a" * 40
        self.campaign = "pilot-fixture"
        self.config = {"source_revision": self.revision, "campaign_id": self.campaign,
                       "account": "000000000000", "role": "billing-reader",
                       "label": "selected-billing", "region": "us-east-1"}
        self.lower = datetime(2026, 11, 1, 23, tzinfo=timezone.utc)
        self.end = self.lower + timedelta(hours=4)
        self.now = datetime(2026, 11, 3, 0, 1, tzinfo=timezone.utc)
        self.calls = []

    def read(self, label, service, operation, *arguments):
        self.calls.append((label, service, operation, arguments))
        if service == "sts":
            return {"Account": self.config["account"],
                    "Arn": "arn:aws:sts::000000000000:assumed-role/billing-reader/selected"}
        if operation == "list-cost-allocation-tags":
            self.assertEqual(arguments, ("--region", "us-east-1", "--status", "Active", "--type",
                                         "UserDefined", "--tag-keys", "adp-campaign", "--max-results", "1"))
            return {"CostAllocationTags": [{"TagKey": "adp-campaign", "Type": "UserDefined",
                                             "Status": "Active", "LastUpdatedDate":
                                             (self.lower - timedelta(days=1)).isoformat()}]}
        period = json.loads(arguments[arguments.index("--time-period") + 1])
        filter_selection = json.loads(arguments[arguments.index("--filter") + 1])
        self.assertEqual(period, {"Start": "2026-11-01", "End": "2026-11-03"})
        self.assertEqual(filter_selection["And"][0]["Dimensions"]["Values"], [self.config["account"]])
        self.assertEqual(filter_selection["And"][1]["Tags"],
                         {"Key": "adp-campaign", "Values": [self.campaign], "MatchOptions": ["EQUALS"]})
        return {"ResultsByTime": [
            {"TimePeriod": {"Start": f"2026-11-{day:02}", "End": f"2026-11-{day + 1:02}"},
             "Estimated": False, "Groups": [],
             "Total": {"UnblendedCost": {"Amount": amount, "Unit": "USD"}}}
            for day, amount in ((1, "1.25"), (2, "0.75"))]}

    def observe(self, read=None):
        return billing_source.observe(self.config, self.campaign, self.revision,
                                      self.lower, self.end, lambda: self.now, read or self.read)

    def test_actual_tagged_daily_read_is_not_an_exact_campaign_bill(self):
        result = self.observe()
        self.assertEqual(result["tagged_actual_usd"], "2.00")
        self.assertEqual(result["currency"], "USD")
        self.assertEqual(result["period"], {"Start": "2026-11-01", "End": "2026-11-03"})
        self.assertEqual(result["source"], "aws-cost-explorer-unblended-cost")
        self.assertEqual(result["attribution"], "campaign-tagged-account-daily-only")
        self.assertIsNone(result["campaign_billed_usd"])
        self.assertIsNone(result["estimate_usd"])
        self.assertEqual([call[2] for call in self.calls], ["get-caller-identity", "list-cost-allocation-tags",
                                                       "get-cost-and-usage"])
        self.assertNotIn(self.config["label"], json.dumps(result))
        self.assertNotIn(self.config["account"], json.dumps(result))

    def test_unfinished_utc_day_refuses_even_if_provider_claims_final(self):
        self.now = self.end + timedelta(minutes=1)
        with self.assertRaisesRegex(billing_source.BillingPending, "billing UTC day is unfinished"):
            self.observe()
        self.assertEqual([call[1] for call in self.calls], ["sts"])

        def foreign(*arguments):
            return {"Account": self.config["account"],
                    "Arn": "arn:aws:sts::000000000000:assumed-role/foreign/selected"}

        with self.assertRaisesRegex(ValueError, "wrong authority"):
            self.observe(foreign)

    def test_only_whole_native_days_inside_window_contribute_to_cost_lower_bound(self):
        observed = self.observe()
        self.assertNotIn("billed_lower_bound_usd", billing_source.cost_measurement(observed, None))
        self.lower = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.end = datetime(2026, 11, 2, 3, tzinfo=timezone.utc)
        observed = self.observe()
        cost = billing_source.cost_measurement(observed, 5)
        self.assertEqual(cost["billed_lower_bound_usd"], "1.25")
        self.assertEqual(cost["tagged_actual_usd"], "2.00")
        self.assertEqual(cost["estimate"], 5)
        self.assertIsNone(cost["billed"])
        self.end = datetime(2026, 11, 3, tzinfo=timezone.utc)
        self.assertEqual(billing_source.cost_measurement(self.observe(), None)["billed_lower_bound_usd"], "2.00")

    def test_missing_changed_or_duplicate_daily_breakdown_refuses(self):
        observed = self.observe()
        changes = (
            lambda value: value["daily_actual_usd"].pop(),
            lambda value: value["daily_actual_usd"].reverse(),
            lambda value: value["daily_actual_usd"].append(value["daily_actual_usd"][0]),
            lambda value: value["daily_actual_usd"][0].update(usd="0"),
            lambda value: value["daily_actual_usd"][0].update(usd="NaN"),
            lambda value: value["daily_actual_usd"][0].update(usd=True),
            lambda value: value["daily_actual_usd"][0].update(estimated=True),
            lambda value: value.update(daily_actual_usd=None),
        )
        for change in changes:
            altered = copy.deepcopy(observed)
            change(altered)
            with self.subTest(altered=altered), self.assertRaises(ValueError):
                billing_source.validate_observation(self.config, self.campaign, self.revision,
                                                    self.lower, self.end, altered, self.now)
        legacy = {key: value for key, value in observed.items() if key != "daily_actual_usd"}
        billing_source.validate_observation(self.config, self.campaign, self.revision,
                                             self.lower, self.end, legacy, self.now)
        self.assertNotIn("billed_lower_bound_usd", billing_source.cost_measurement(legacy, None))

    def test_native_daily_precision_is_preserved_without_rounding_down_a_breach(self):
        self.lower = datetime(2026, 11, 1, tzinfo=timezone.utc)
        self.end = datetime(2026, 11, 3, tzinfo=timezone.utc)

        def read(*arguments):
            response = self.read(*arguments)
            if arguments[2] == "get-cost-and-usage":
                for row, value in zip(response["ResultsByTime"], ("100", "0.00000000000000000000000000001")):
                    row["Total"]["UnblendedCost"]["Amount"] = value
            return response

        observed = self.observe(read)
        billing_source.validate_observation(self.config, self.campaign, self.revision,
                                             self.lower, self.end, observed, self.now)
        expected = "100.00000000000000000000000000001"
        self.assertEqual(observed["tagged_actual_usd"], expected)
        self.assertEqual(billing_source.cost_measurement(observed, None)["billed_lower_bound_usd"], expected)

    def test_inactive_or_late_cost_allocation_tag_refuses_before_cost_read(self):
        for change in (
            lambda tags: tags.update(CostAllocationTags=[]),
            lambda tags: tags.update(NextToken="next"),
            lambda tags: tags["CostAllocationTags"][0].update(TagKey="other"),
            lambda tags: tags["CostAllocationTags"][0].update(Type="AWSGenerated"),
            lambda tags: tags["CostAllocationTags"][0].update(Status="Inactive"),
            lambda tags: tags["CostAllocationTags"][0].update(
                LastUpdatedDate=(self.lower + timedelta(seconds=1)).isoformat()),
            lambda tags: tags["CostAllocationTags"][0].update(LastUpdatedDate="2026-10-31T00:00:00"),
            lambda tags: tags["CostAllocationTags"][0].pop("LastUpdatedDate"),
        ):
            def changed(*arguments):
                response = self.read(*arguments)
                if arguments[2] == "list-cost-allocation-tags":
                    response = copy.deepcopy(response)
                    change(response)
                return response

            self.calls.clear()
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "cost allocation tag"):
                self.observe(changed)
            self.assertEqual([call[2] for call in self.calls],
                             ["get-caller-identity", "list-cost-allocation-tags"])
    def test_early_read_at_and_changed_currency_refuse_observation(self):
        observed = self.observe()
        observed["read_at"] = (self.end + timedelta(minutes=1)).isoformat()
        with self.assertRaisesRegex(ValueError, "billing evidence"):
            billing_source.validate_observation(self.config, self.campaign, self.revision,
                                                self.lower, self.end, observed, self.now)
        observed["read_at"] = self.now.isoformat()
        observed["currency"] = "EUR"
        with self.assertRaisesRegex(ValueError, "billing evidence"):
            billing_source.validate_observation(self.config, self.campaign, self.revision,
                                                self.lower, self.end, observed, self.now)

    def test_foreign_role_missing_or_estimated_cost_is_refused(self):
        for replacement in (
            lambda response: response["ResultsByTime"][0].update(Estimated=True),
            lambda response: (response["ResultsByTime"][0].update(Estimated=True),
                              response["ResultsByTime"][1]["Total"]["UnblendedCost"].update(Unit="EUR")),
            lambda response: response["ResultsByTime"][0]["Total"]["UnblendedCost"].update(Unit="EUR"),
            lambda response: response["ResultsByTime"][0]["TimePeriod"].update(Start="2026-10-31"),
            lambda response: response["ResultsByTime"][0]["Total"]["UnblendedCost"].update(Amount="NaN"),
            lambda response: response.update(NextPageToken="more"),
            lambda response: response["ResultsByTime"].pop(),
        ):
            def changed(*args):
                result = self.read(*args)
                if args[2] == "get-cost-and-usage":
                    result = copy.deepcopy(result)
                    replacement(result)
                return result

            with self.subTest(replacement=replacement), self.assertRaisesRegex(ValueError, "billing"):
                self.observe(changed)
        def foreign(*args):
            if args[1] == "sts":
                return {"Account": self.config["account"],
                        "Arn": "arn:aws:sts::000000000000:assumed-role/foreign/selected"}
            return self.read(*args)

        before = len(self.calls)
        with self.assertRaisesRegex(ValueError, "billing"):
            self.observe(foreign)
        self.assertEqual(len(self.calls), before)

    def test_estimated_first_day_does_not_hide_foreign_second_day(self):
        def changed(*arguments):
            response = self.read(*arguments)
            if arguments[2] == "get-cost-and-usage":
                response["ResultsByTime"][0]["Estimated"] = True
                response["ResultsByTime"][1]["Total"]["UnblendedCost"]["Unit"] = "EUR"
            return response

        with self.assertRaises(ValueError) as error:
            self.observe(changed)
        self.assertIs(type(error.exception), ValueError)

    def test_invalid_scope_or_future_window_refuses_before_billing_read(self):
        for change in ({"campaign_id": "foreign"}, {"source_revision": "b" * 40},
                       {"region": "eu-west-1"}, {"role": ""},
                       {"role": "billing-reader/selected"}, {"label": " "}):
            self.config.update(change)
            with self.subTest(change=change), self.assertRaisesRegex(ValueError, "billing"):
                self.observe()
            self.config.update({key: {"campaign_id": self.campaign, "source_revision": self.revision,
                                      "region": "us-east-1", "role": "billing-reader",
                                      "label": "selected-billing"}[key] for key in change})
        self.now = self.lower
        with self.assertRaisesRegex(ValueError, "billing"):
            self.observe()
        self.assertFalse(self.calls)

    def test_selected_connection_is_part_of_observation_pin(self):
        observed = self.observe()
        self.config["label"] = "different-connection"
        with self.assertRaisesRegex(ValueError, "billing evidence"):
            billing_source.validate_observation(self.config, self.campaign, self.revision,
                                                self.lower, self.end, observed, self.now)
