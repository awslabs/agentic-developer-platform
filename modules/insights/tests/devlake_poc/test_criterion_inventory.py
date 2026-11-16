"""Frozen criterion inventory must report unsupported live proof as missing."""

import copy
import contextlib
import io
import hashlib
import json
import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[4]
SOURCE = ROOT / "modules/insights/poc/devlake"
MAPPING = (
    ROOT / "docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json"
)


class CriterionInventoryTests(unittest.TestCase):
    def setUp(self):
        sys.path.insert(0, str(SOURCE))
        self.addCleanup(lambda: sys.path.remove(str(SOURCE)))
        import criterion_inventory

        self.module = criterion_inventory
        self.mapping = json.loads(MAPPING.read_text())

    def test_all_original_rows_report_producers_or_explicit_missing_live_proof(self):
        report = self.module.pinned_inventory()
        self.assertEqual(
            (
                report["pilot_criterion_count"],
                report["closure_criterion_count"],
                report["offline_selector_count"],
            ),
            (46, 49, 28),
        )
        self.assertEqual((report["original_pilot_criterion_count"], report["original_closure_criterion_count"]),
                         (41, 44))
        self.assertEqual((len(report["missing_pilot"]), len(report["missing_closure"])), (24, 24))
        self.assertEqual(len([criterion for criterion in report["missing_pilot"] if not criterion.startswith("S14-")]), 23)
        self.assertEqual(len([criterion for criterion in report["missing_closure"] if not criterion.startswith("S14-")]), 23)
        self.assertEqual({criterion for criterion in report["missing_pilot"] if criterion.startswith("S14-")},
                         {"S14-AC-02"})
        self.assertEqual(report["status"], "incomplete")
        self.assertEqual(
            report["missing_pilot"],
            [
                row["criterion_id"]
                for row in self.mapping["criteria"]
                if row["story"] != "S08" and row["criterion_id"] not in ("S01-AC-01", "S01-AC-03", "S07-AC-01", "S07-AC-02", "S07-AC-03", "S07-AC-04", "S09-AC-01", "S09-AC-02", "S09-AC-03", "S12-AC-01", "S12-AC-02", "S12-AC-03", "S14-AC-01", "S14-AC-03", "S14-AC-04", "S14-AC-05") and row["story"] not in ("S06", "S13")
            ],
        )
        self.assertEqual(
            report["missing_closure"],
            [row["criterion_id"] for row in self.mapping["criteria"] if row["story"] != "S08" and row["criterion_id"] not in ("S01-AC-01", "S01-AC-03", "S07-AC-01", "S07-AC-02", "S07-AC-03", "S07-AC-04", "S09-AC-01", "S09-AC-02", "S09-AC-03", "S12-AC-01", "S12-AC-02", "S12-AC-03", "S14-AC-01", "S14-AC-03", "S14-AC-04", "S14-AC-05") and row["story"] not in ("S06", "S13")],
        )
        self.assertEqual(
            report["source_revision"],
            subprocess.check_output(
                ["git", "rev-parse", "HEAD"], cwd=ROOT, text=True
            ).strip(),
        )
        self.assertEqual(
            report["mapping_sha256"], hashlib.sha256(MAPPING.read_bytes()).hexdigest()
        )
        self.assertEqual(
            [entry["criterion_id"] for entry in report["criteria"]],
            [row["criterion_id"] for row in self.mapping["criteria"]],
        )
        for entry in report["criteria"]:
            with self.subTest(criterion_id=entry["criterion_id"]):
                self.assertEqual(entry["missing_pilot_links"],
                                 [field for field in ("live_producer", "independent_live_oracle", "pilot_consumer")
                                  if not entry[field]] if entry["story"] != "S08" else [])
                self.assertEqual(entry["missing_closure_links"],
                                 [field for field in ("live_producer", "independent_live_oracle", "closure_consumer")
                                  if not entry[field]])
                if entry["story"] == "S02":
                    contract = self.module.S02_CELL_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertIsNone(entry["independent_live_oracle"])
                    self.assertEqual(entry["missing_pilot_links"], ["independent_live_oracle"])
                    self.assertEqual(entry["missing_closure_links"], ["independent_live_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                elif entry["criterion_id"] == "S09-AC-01":
                    self.assertEqual(entry["live_producer"], self.module.S09_BUILD_CONTRACT["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], self.module.S09_BUILD_CONTRACT["binary_oracle"])
                    self.assertEqual(entry["pilot_consumer"], self.module.S09_BUILD_CONTRACT["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], self.module.S09_BUILD_CONTRACT["pilot_consumer"])
                elif entry["criterion_id"] == "S09-AC-02":
                    contract = self.module.S09_PUBLICATION_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract["image_inspector"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["pilot_consumer"])
                elif entry["criterion_id"] == "S07-AC-01":
                    contract = self.module.S07_OPERATING_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["criterion_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract["bounds_consumer"])
                    self.assertEqual(entry["pilot_consumer"], contract["bounds_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["bounds_consumer"])
                elif entry["criterion_id"] in ("S07-AC-02", "S07-AC-03", "S07-AC-04", "S09-AC-03"):
                    contract = (self.module.S09_RETRY_CONTRACT if entry["criterion_id"] == "S09-AC-03"
                                else self.module.S07_RECOVERY_CONTRACT)
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract[
                        "build_entrypoint" if entry["criterion_id"] == "S09-AC-03" else "checkpoint_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["pilot_consumer"])
                elif entry["criterion_id"] in ("S12-AC-01", "S12-AC-02", "S12-AC-03"):
                    contract = self.module.S12_POLICY_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract["policy_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["consumer"])
                elif entry["criterion_id"] in ("S01-AC-01", "S01-AC-03"):
                    contract = (self.module.S01_EVALUATION_CONTRACT if entry["criterion_id"] == "S01-AC-01"
                                else self.module.S01_MEASUREMENT_CONTRACT)
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract["definition_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["pilot_consumer"])
                elif entry["criterion_id"] == "S14-AC-03":
                    contract = self.module.COLLECTION_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract["source_producer"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                elif entry["story"] in ("S06", "S13"):
                    contract = self.module.S06_RESULT_CONTRACT if entry["story"] == "S06" else self.module.S13_POLICY_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract[
                        "result_oracle" if entry["story"] == "S06" else "policy_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                    self.assertEqual(entry["missing_pilot_links"], [])
                    self.assertEqual(entry["missing_closure_links"], [])
                elif entry["criterion_id"] in ("S10-AC-01", "S14-AC-01", "S14-AC-05"):
                    incomplete = entry["criterion_id"] == "S10-AC-01"
                    contract = self.module.S10_EXECUTION_CONTRACT if incomplete else self.module.S14_PROFILE_CONTRACT
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], None if incomplete else contract["profile_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                    self.assertEqual(entry["missing_pilot_links"], ["independent_live_oracle"] if incomplete else [])
                    self.assertEqual(entry["missing_closure_links"], ["independent_live_oracle"] if incomplete else [])
                elif entry["story"] == "S08" or entry["criterion_id"] == "S14-AC-04":
                    recommendation = entry["criterion_id"] in ("S08-AC-01", "S08-AC-02")
                    tool_cleanup = entry["criterion_id"] == "S14-AC-04"
                    contract = (self.module.S08_RECOMMENDATION_CONTRACT if recommendation else
                                self.module.S14_CLEANUP_CONTRACT if tool_cleanup else
                                self.module.S08_CLEANUP_CONTRACT)
                    self.assertEqual(entry["live_producer"], contract["source_workflow"])
                    self.assertEqual(entry["independent_live_oracle"], contract[
                        "review_oracle" if recommendation else "source_producer" if tool_cleanup else
                        "shared_data_observer"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"] if tool_cleanup else None)
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                    self.assertEqual((entry["missing_pilot_links"], entry["missing_closure_links"]), ([], []))
                elif entry["story"] in ("S03", "S04"):
                    contract = self.module.COLLECTION_CONTRACT
                    self.assertIsNone(entry["live_producer"])
                    self.assertIsNone(entry["independent_live_oracle"])
                    self.assertEqual(entry["pilot_consumer"], contract["pilot_consumer"])
                    self.assertEqual(entry["closure_consumer"], contract["closure_consumer"])
                    self.assertEqual(entry["missing_pilot_links"], ["live_producer", "independent_live_oracle"])
                    self.assertEqual(entry["missing_closure_links"], ["live_producer", "independent_live_oracle"])
                else:
                    self.assertIsNone(entry["live_producer"])
                    self.assertIsNone(entry["independent_live_oracle"])
                    self.assertIsNone(entry["pilot_consumer"])
                    self.assertIsNone(entry["closure_consumer"])
                self.assertEqual(entry["partial_live_contract"],
                                 self.module.S02_CELL_CONTRACT if entry["story"] == "S02" else
                                 self.module.COLLECTION_CONTRACT if entry["story"] in ("S03", "S04") else
                                 self.module.S10_EXECUTION_CONTRACT if entry["criterion_id"] == "S10-AC-01" else
                                 self.module.S01_PARTIAL_PROVIDER_CONTRACT
                                 if entry["criterion_id"] == "S01-AC-02" else None)
                self.assertEqual(
                    entry["controlled_source_contract"],
                    (self.module.S02_CELL_CONTRACT if entry["story"] == "S02" else
                     self.module.S01_EVALUATION_CONTRACT if entry["criterion_id"] == "S01-AC-01" else
                     self.module.S01_MEASUREMENT_CONTRACT if entry["criterion_id"] == "S01-AC-03" else
                     self.module.S07_OPERATING_CONTRACT if entry["criterion_id"] == "S07-AC-01" else
                     self.module.S07_RECOVERY_CONTRACT if entry["criterion_id"] in ("S07-AC-02", "S07-AC-03", "S07-AC-04") else
                     self.module.S10_EXECUTION_CONTRACT if entry["criterion_id"] == "S10-AC-01" else
                     self.module.S14_PROFILE_CONTRACT if entry["criterion_id"] in ("S14-AC-01", "S14-AC-05") else
                     self.module.S06_RESULT_CONTRACT if entry["story"] == "S06" else
                     self.module.S13_POLICY_CONTRACT if entry["story"] == "S13" else
                     self.module.COLLECTION_CONTRACT if entry["story"] in ("S03", "S04") or entry["criterion_id"] == "S14-AC-03" else
                     self.module.S09_BUILD_CONTRACT if entry["criterion_id"] == "S09-AC-01" else
                     self.module.S09_RETRY_CONTRACT if entry["criterion_id"] == "S09-AC-03" else
                     self.module.S09_PUBLICATION_CONTRACT if entry["criterion_id"] == "S09-AC-02" else
                     self.module.S12_POLICY_CONTRACT if entry["criterion_id"] in ("S12-AC-01", "S12-AC-02", "S12-AC-03") else
                     self.module.S08_RECOMMENDATION_CONTRACT if entry["criterion_id"] in ("S08-AC-01", "S08-AC-02") else
                     self.module.S14_CLEANUP_CONTRACT if entry["criterion_id"] == "S14-AC-04" else
                     self.module.S08_CLEANUP_CONTRACT if entry["criterion_id"] == "S08-AC-03" else None),
                )
                if entry["offline_producer"]:
                    self.assertEqual(
                        entry["offline_oracle"], entry["scenario_reference"]
                    )
                    self.assertEqual(
                        entry["offline_artifact"],
                        f"devlake-offline-{entry['criterion_id']}-{{run_id}}-{{run_attempt}}",
                    )
                else:
                    self.assertIsNone(entry["offline_artifact"])
                self.assertEqual(
                    entry["offline_consumer"],
                    "verify_campaign.closure_document"
                    if entry["story"] == "S08"
                    else "verify_campaign.pilot_document",
                )

    def test_measurement_definition_adds_only_one_supported_row(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        self.assertEqual((len(report["missing_pilot"]), len(report["missing_closure"])), (24, 24))
        entry = next(entry for entry in report["criteria"] if entry["criterion_id"] == "S01-AC-03")
        self.assertEqual(entry["missing_pilot_links"], [])
        self.assertEqual(entry["missing_closure_links"], [])
        self.assertIsNone(entry["offline_producer"])
        self.assertEqual(entry["controlled_source_contract"], self.module.S01_MEASUREMENT_CONTRACT)

    def test_four_recovery_and_retry_paths_preserve_original_mapping_and_other_gaps(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        rows = {row["criterion_id"]: row for row in report["criteria"]}
        accepted = {"S07-AC-02": "test_integrated_recovery", "S07-AC-03": "test_compatibility_recovery",
                    "S07-AC-04": "test_end_to_end_isolation", "S09-AC-03": "test_failed_build_retry"}
        for criterion_id, selector in accepted.items():
            with self.subTest(criterion_id=criterion_id):
                row = rows[criterion_id]
                contract = (self.module.S09_RETRY_CONTRACT if criterion_id == "S09-AC-03"
                            else self.module.S07_RECOVERY_CONTRACT)
                self.assertEqual(row["scenario_id"], "SCN-" + criterion_id[-2:])
                self.assertTrue(row["scenario_reference"].endswith("::" + selector))
                self.assertEqual(row["controlled_source_contract"], contract)
                self.assertEqual((row["missing_pilot_links"], row["missing_closure_links"]), ([], []))
                changed = copy.deepcopy(self.mapping)
                next(item for item in changed["criteria"] if item["criterion_id"] == criterion_id)[
                    "scenario_reference"] = "modules/insights/tests/devlake_poc/test_s07.py::test_freshness_and_bounds"
                with self.assertRaisesRegex(ValueError, "frozen criterion"):
                    self.module.inventory(changed, "a" * 40, "b" * 64)
        self.assertEqual(len(rows), 49)
        self.assertTrue({"S03-AC-01", "S04-AC-01", "S10-AC-01", "S14-AC-02"} <= set(report["missing_pilot"]))
        self.assertEqual(report["status"], "incomplete")

    def test_collection_handoff_retains_original_ids_without_crediting_unqualified_live_results(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        rows = {row["criterion_id"]: row for row in report["criteria"]}
        original = {f"{story}-AC-{number:02}" for story in ("S03", "S04") for number in range(1, 4)}
        self.assertTrue(original <= rows.keys())
        for criterion_id in original:
            with self.subTest(criterion_id=criterion_id):
                row = rows[criterion_id]
                self.assertEqual(row["scenario_id"], "SCN-" + criterion_id[-2:])
                self.assertEqual(row["partial_live_contract"], self.module.COLLECTION_CONTRACT)
                self.assertEqual(row["missing_pilot_links"], ["live_producer", "independent_live_oracle"])
                self.assertEqual(row["missing_closure_links"], ["live_producer", "independent_live_oracle"])
        supplement = rows["S14-AC-03"]
        self.assertEqual(supplement["scenario_id"], "SCN-03")
        self.assertEqual(supplement["controlled_source_contract"], self.module.COLLECTION_CONTRACT)
        self.assertEqual(supplement["missing_pilot_links"], [])
        self.assertEqual(supplement["missing_closure_links"], [])
        self.assertEqual({criterion for criterion in report["missing_pilot"] if criterion.startswith("S14-")},
                         {"S14-AC-02"})
        self.assertEqual(report["status"], "incomplete")

    def test_evaluation_contract_has_a_distinct_producer_and_definition_oracle(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        entry = next(entry for entry in report["criteria"] if entry["criterion_id"] == "S01-AC-01")
        self.assertEqual(entry["controlled_source_contract"], self.module.S01_EVALUATION_CONTRACT)
        self.assertEqual(entry["missing_pilot_links"], [])
        self.assertEqual(entry["missing_closure_links"], [])
        self.assertIsNone(entry["offline_producer"])

    def test_estimate_qualified_operating_row_keeps_other_missing_chains_visible(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        entry = next(row for row in report["criteria"] if row["criterion_id"] == "S07-AC-01")
        contract = self.module.S07_OPERATING_CONTRACT
        self.assertEqual(entry["live_producer"], contract["criterion_workflow"])
        self.assertEqual(entry["independent_live_oracle"], contract["bounds_consumer"])
        self.assertEqual(entry["pilot_consumer"], contract["bounds_consumer"])
        self.assertEqual(entry["closure_consumer"], contract["bounds_consumer"])
        self.assertEqual(entry["controlled_source_contract"], contract)
        self.assertEqual(entry["missing_pilot_links"], [])
        self.assertEqual(entry["missing_closure_links"], [])
        self.assertTrue((ROOT / contract["estimate_oracle"]).is_file())
        readiness = self.module.readiness(report, "a" * 40)
        self.assertEqual((len(readiness["missing_pilot"]), len(readiness["missing_closure"])), (24, 24))
        self.assertIn("S05-AC-03", readiness["missing_closure"])
        self.assertEqual(report["status"], "incomplete")

    def test_unsupported_fixture_manual_and_closure_rows_are_visible(self):
        entries = {
            entry["criterion_id"]: entry
            for entry in self.module.pinned_inventory()["criteria"]
        }
        for criterion_id in (
            "S01-AC-01",
            "S10-AC-01",
            "S11-AC-01",
            "S12-AC-01",
        ):
            with self.subTest(criterion_id=criterion_id):
                self.assertIsNone(entries[criterion_id]["offline_producer"])
        self.assertIsNotNone(entries["S09-AC-01"]["offline_producer"])
        self.assertIsNotNone(entries["S08-AC-03"]["offline_producer"])

    def test_two_provider_contract_keeps_missing_pass_oracle_visible(self):
        report = self.module.pinned_inventory()
        rows = {row["criterion_id"]: row for row in report["criteria"]}
        row = rows["S10-AC-01"]
        contract = self.module.S10_EXECUTION_CONTRACT
        self.assertEqual((row["scenario_id"], row["scenario_reference"]),
                         ("SCN-01", next(original["scenario_reference"] for original in self.mapping["criteria"]
                                         if original["criterion_id"] == "S10-AC-01")))
        self.assertEqual(row["controlled_source_contract"], contract)
        self.assertEqual(row["missing_pilot_links"], ["independent_live_oracle"])
        self.assertEqual(row["missing_closure_links"], ["independent_live_oracle"])
        self.assertIn("S10-AC-01", report["missing_pilot"])
        self.assertIn("S10-AC-01", report["missing_closure"])
        self.assertTrue(all((ROOT / path).is_file() for path in contract.values()))

    def test_reconciled_links_cannot_conceal_unimplemented_sources(self):
        report = self.module.inventory(self.mapping, "a" * 40, hashlib.sha256(MAPPING.read_bytes()).hexdigest())
        rows = {row["criterion_id"]: row for row in report["criteria"]}
        for criterion_id in ("S05-AC-01", "S05-AC-02", "S05-AC-03"):
            self.assertIsNone(rows[criterion_id]["live_producer"])
            self.assertIsNone(rows[criterion_id]["independent_live_oracle"])
            self.assertIn(criterion_id, report["missing_pilot"])
            self.assertIn(criterion_id, report["missing_closure"])
        for criterion_id in ("S10-AC-01", "S11-AC-01", "S14-AC-02"):
            self.assertIn(criterion_id, report["missing_pilot"])
            self.assertIn(criterion_id, report["missing_closure"])
        self.assertEqual(report["status"], "incomplete")
        for criterion_id, field in (("S05-AC-01", "live_producer"),
                                    ("S10-AC-01", "independent_live_oracle")):
            forged = copy.deepcopy(report)
            entry = next(row for row in forged["criteria"] if row["criterion_id"] == criterion_id)
            entry[field] = "unimplemented-source"
            with self.subTest(criterion_id=criterion_id), self.assertRaisesRegex(ValueError, "conceals missing"):
                self.module.readiness(forged, "a" * 40)
        self.assertIsNone(rows["S14-AC-02"]["controlled_source_contract"])
        self.assertIsNone(rows["S10-AC-02"]["controlled_source_contract"])
        self.assertEqual(report["status"], "incomplete")

    def test_execution_and_profile_contracts_refuse_changed_sources(self):
        for label, path in (("controlled two-provider execution", self.module.S10_EXECUTION_CONTRACT["gateway_binding"]),
                            ("controlled seven-provider Profile", self.module.S14_PROFILE_CONTRACT["profile_oracle"])):
            def run(arguments, **kwargs):
                if arguments[1:] == ["show", f"HEAD:{path}"]:
                    return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
                kwargs.pop("check")
                return subprocess.run(arguments, check=False, **kwargs)

            with self.subTest(path=path), self.assertRaisesRegex(
                    ValueError, f"{label} source differs from pinned checkout"):
                self.module.pinned_inventory(run=run)

    def test_controlled_build_contract_refuses_changed_or_absent_source(self):
        for path in self.module.S09_BUILD_CONTRACT.values():

            def run(arguments, **kwargs):
                if arguments[1:] == ["show", f"HEAD:{path}"]:
                    return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
                kwargs.pop("check")
                return subprocess.run(arguments, check=False, **kwargs)

            with (
                self.subTest(path=path),
                self.assertRaisesRegex(
                    ValueError, "controlled build source differs from pinned checkout"
                ),
            ):
                self.module.pinned_inventory(run=run)

    def test_controlled_cleanup_source_refuses_changed_checkout(self):
        self.assertEqual(self.module.S08_CLEANUP_CONTRACT["owned_untagged_digest_observer"],
                         "modules/insights/poc/devlake/registry_preservation_source.py")
        for path in self.module.S08_CLEANUP_CONTRACT.values():
            def run(arguments, **kwargs):
                if arguments[1:] == ["show", f"HEAD:{path}"]:
                    return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
                kwargs.pop("check")
                return subprocess.run(arguments, check=False, **kwargs)
            label = next(label for label, contract in (
                ("controlled build", self.module.S09_BUILD_CONTRACT),
                ("accepted measurement definition", self.module.S01_MEASUREMENT_CONTRACT),
                ("accepted evaluation definition", self.module.S01_EVALUATION_CONTRACT),
                ("controlled cleanup", self.module.S08_CLEANUP_CONTRACT),
            ) if path in contract.values())
            with self.subTest(path=path), self.assertRaisesRegex(
                    ValueError, f"{label} source differs from pinned checkout"):
                self.module.pinned_inventory(run=run)

    def test_publication_image_inspector_cannot_change_under_pinned_inventory(self):
        path = self.module.S09_PUBLICATION_CONTRACT["image_inspector"]

        def run(arguments, **kwargs):
            if arguments[1:] == ["show", f"HEAD:{path}"]:
                return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
            kwargs.pop("check")
            return subprocess.run(arguments, check=False, **kwargs)

        with self.assertRaisesRegex(ValueError, "controlled publication source differs from pinned checkout"):
            self.module.pinned_inventory(run=run)

    def test_operating_contract_refuses_changed_source_without_claiming_aggregate_qualification(self):
        criterion = next(entry for entry in self.module.pinned_inventory()["criteria"]
                         if entry["criterion_id"] == "S07-AC-01")
        self.assertEqual(criterion["controlled_source_contract"], self.module.S07_OPERATING_CONTRACT)
        for field in ("live_producer", "independent_live_oracle", "pilot_consumer", "closure_consumer"):
            self.assertIsNotNone(criterion[field])
        for path in self.module.S07_OPERATING_CONTRACT.values():
            def run(arguments, path=path, **kwargs):
                if arguments[1:] == ["show", f"HEAD:{path}"]:
                    return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
                kwargs.pop("check")
                return subprocess.run(arguments, check=False, **kwargs)

            label = ("controlled build" if path in self.module.S09_BUILD_CONTRACT.values()
                     else "controlled operating")
            with self.subTest(path=path), self.assertRaisesRegex(
                    ValueError, f"{label} source differs from pinned checkout"):
                self.module.pinned_inventory(run=run)
        for changes in ({"scenario_kind": "manual"},
                        {"scenario_reference": "modules/insights/tests/devlake_poc/test_s07.py::test_integrated_recovery"}):
            mapping = copy.deepcopy(self.mapping)
            row = next(item for item in mapping["criteria"] if item["criterion_id"] == "S07-AC-01")
            row.update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "controlled operating source differs from frozen criterion"):
                self.module.inventory(mapping, "a" * 40, "b" * 64)

    def test_s09_contract_cannot_follow_changed_criterion_selector(self):
        for changes in (
            {
                "scenario_reference": "modules/insights/tests/devlake_poc/test_s09.py::test_publication"
            },
            {"scenario_kind": "manual"},
        ):
            with (
                self.subTest(changes=changes),
                self.assertRaisesRegex(
                    ValueError, "controlled build source differs from frozen criterion"
                ),
            ):
                mapping = copy.deepcopy(self.mapping)
                row = next(
                    row
                    for row in mapping["criteria"]
                    if row["criterion_id"] == "S09-AC-01"
                )
                row.update(changes)
                self.module.inventory(mapping, "a" * 40, "b" * 64)

    def test_publication_contract_cannot_follow_changed_criterion_selector(self):
        for changes in ({"scenario_reference": "modules/insights/tests/devlake_poc/test_s09.py::test_source_build"},
                        {"scenario_kind": "manual"}):
            mapping = copy.deepcopy(self.mapping)
            row = next(row for row in mapping["criteria"] if row["criterion_id"] == "S09-AC-02")
            row.update(changes)
            with self.subTest(changes=changes), self.assertRaisesRegex(
                    ValueError, "controlled publication source differs from frozen criterion"):
                self.module.inventory(mapping, "a" * 40, "b" * 64)

    def test_incomplete_duplicate_and_misbound_mapping_refuses(self):
        for mutate in (
            lambda rows: rows.pop(),
            lambda rows: rows.append(copy.deepcopy(rows[0])),
            lambda rows: rows[0].update(scenario_id="SCN-99"),
            lambda rows: rows[0].update(scenario_reference=""),
        ):
            with self.subTest(mutate=mutate):
                mapping = copy.deepcopy(self.mapping)
                mutate(mapping["criteria"])
                with self.assertRaisesRegex(
                    ValueError, "inventory is missing or changed"
                ):
                    self.module.inventory(mapping, "a" * 40, "b" * 64)

    def test_changed_checkout_source_refuses_before_reporting(self):
        def run(arguments, **kwargs):
            if arguments[1] == "show":
                return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
            kwargs.pop("check")
            return subprocess.run(arguments, check=False, **kwargs)

        with self.assertRaisesRegex(ValueError, "differs from pinned checkout"):
            self.module.pinned_inventory(run=run)

    def test_changed_offline_producer_refuses_before_reporting(self):
        def run(arguments, **kwargs):
            if arguments[1] == "show" and arguments[2].endswith("test_s02.py"):
                return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
            kwargs.pop("check")
            return subprocess.run(arguments, check=False, **kwargs)

        with self.assertRaisesRegex(ValueError, "offline selector source differs"):
            self.module.pinned_inventory(run=run)

    def test_absent_offline_selector_refuses_even_with_matching_source_bytes(self):
        source = ROOT / "modules/insights/tests/devlake_poc/test_s02.py"
        content = b"def test_other(): pass\n"
        read_bytes = Path.read_bytes

        def read(path):
            return content if path == source else read_bytes(path)

        def run(arguments, **kwargs):
            if arguments[1] == "show" and arguments[2].endswith("test_s02.py"):
                return subprocess.CompletedProcess(arguments, 0, stdout=content)
            kwargs.pop("check")
            return subprocess.run(arguments, check=False, **kwargs)

        with (
            patch.object(Path, "read_bytes", read),
            self.assertRaisesRegex(ValueError, "offline selector is missing"),
        ):
            self.module.pinned_inventory(run=run)


    def test_changed_live_gated_selector_refuses_without_claiming_a_live_oracle(self):
        def run(arguments, **kwargs):
            if arguments[1] == "show" and arguments[2].endswith("test_devlake_connectors.py"):
                return subprocess.CompletedProcess(arguments, 0, stdout=b"changed")
            kwargs.pop("check")
            return subprocess.run(arguments, check=False, **kwargs)

        with self.assertRaisesRegex(ValueError, "automatic selector source differs"):
            self.module.pinned_inventory(run=run)


    def test_placeholder_or_forced_skip_cannot_be_reported_as_a_producer(self):
        read_bytes = Path.read_bytes
        for filename, content, label in (
            ("modules/insights/tests/devlake_poc/test_s02.py",
             b"def test_install(): pass\n", "offline selector"),
            ("tests/e2e/product_onboarding/test_devlake_connectors.py",
             b"@pytest.mark.skip\ndef test_provider_reuse(): assert True\n", "automatic selector"),
        ):
            source = ROOT / filename

            def read(path):
                return content if path == source else read_bytes(path)

            def run(arguments, **kwargs):
                if arguments[1] == "show" and arguments[2] == f"HEAD:{filename}":
                    return subprocess.CompletedProcess(arguments, 0, stdout=content)
                kwargs.pop("check")
                return subprocess.run(arguments, check=False, **kwargs)

            with (
                self.subTest(filename=filename),
                patch.object(Path, "read_bytes", read),
                self.assertRaisesRegex(ValueError, f"{label} is a placeholder"),
            ):
                self.module.pinned_inventory(run=run)

    def test_protected_pilot_preflight_accepts_complete_producer_chain_before_effects(self):
        report = copy.deepcopy(self.module.inventory(self.mapping, "a" * 40, "b" * 64))
        for row in report["criteria"]:
            if row["story"] != "S08":
                for field in row["missing_pilot_links"]:
                    row[field] = "independent-fixture-source"
                row["missing_pilot_links"] = []
            row["missing_closure_links"] = [
                field for field in ("live_producer", "independent_live_oracle", "closure_consumer")
                if not row[field]
            ]
        report["missing_pilot"] = []
        report["missing_closure"] = [row["criterion_id"] for row in report["criteria"]
                                     if row["missing_closure_links"]]
        self.assertEqual(report["status"], "incomplete")
        output = io.StringIO()
        with (patch.object(self.module, "pinned_inventory", return_value=report),
              patch.object(sys, "argv", ["criterion_inventory.py", "--require-pilot-ready"]),
              contextlib.redirect_stdout(output)):
            self.module.main()
        self.assertEqual(json.loads(output.getvalue()), report)
        workflow = (ROOT / ".github/workflows/devlake-poc-qualify.yml").read_text()
        job = workflow.split("  fixture-recovery:", 1)[1].split("  window-00:", 1)[0]
        self.assertLess(job.index("criterion_inventory.py --require-pilot-ready"),
                        job.index("operating_batch_source.py"))
        self.assertLess(job.index("criterion_inventory.py --require-pilot-ready"),
                        job.index("aws-actions/configure-aws-credentials@"))
        authority = workflow.split("  authority:", 1)[1].split("  fixture-recovery:", 1)[0]
        self.assertLess(authority.index("criterion_inventory.py --require-pilot-ready"),
                        authority.index("authority_job.py"))
        window = (ROOT / ".github/workflows/_devlake-poc-window.yml").read_text()
        self.assertLess(window.index("criterion_inventory.py --require-pilot-ready"),
                        window.index("aws-actions/configure-aws-credentials@"))
        self.assertLess(window.index("criterion_inventory.py --require-pilot-ready"),
                        window.index("operating_batch_source.py"))

    def test_protected_pilot_preflight_refuses_current_missing_producers(self):
        output = io.StringIO()
        with (patch.object(sys, "argv", ["criterion_inventory.py", "--require-pilot-ready"]),
              contextlib.redirect_stdout(output),
              self.assertRaisesRegex(ValueError, "pilot launch requires live producers")):
            self.module.main()
        self.assertEqual(output.getvalue(), "")


    def test_missing_pilot_configuration_stops_protected_jobs_before_effects(self):
        workflow = (ROOT / ".github/workflows/devlake-poc-qualify.yml").read_text()
        authority = workflow.split("  authority:", 1)[1].split("  fixture-recovery:", 1)[0]
        fixture = workflow.split("  fixture-recovery:", 1)[1].split("  window-00:", 1)[0]
        window = (ROOT / ".github/workflows/_devlake-poc-window.yml").read_text()
        configurations = {
            "authority": (authority, "Require pilot configuration before authority publication",
                          ("AUTHORITY_CONFIG", "FIXTURE_CONFIG", "NATIVE_SOURCE_CONFIG",
                                          "CAMPAIGN_ROOT", "STORE_CONFIG", "BATCH_SOURCE_CONFIG")),
            "fixture": (fixture, "Require pilot configuration before fixture recovery",
                        ("FIXTURE_CONFIG", "NATIVE_SOURCE_CONFIG",
                                        "CAMPAIGN_ROOT", "STORE_CONFIG", "BATCH_SOURCE_CONFIG")),
            "window": (window, "Require window configuration before observation",
                       ("CAMPAIGN_ROOT", "STORE_CONFIG",
                                                          "BATCH_SOURCE_CONFIG")),
        }
        for job, (text, label, names) in configurations.items():
            before, after = text.split("      - name: " + label, 1)
            self.assertIn("criterion_inventory.py --require-pilot-ready", before)
            script = after.split("        run: |\n", 1)[1].split("\n      - ", 1)[0]
            self.assertEqual(script.count("test -n"), len(names))
            with tempfile.TemporaryDirectory() as directory:
                marker = Path(directory) / "effect"
                environment = {**os.environ, "READY_MARKER": str(marker),
                               **{"ADP_DEVLAKE_" + name: "configured" for name in names}}
                command = ["bash", "-e", "-c", script + '\nprintf ready > "$READY_MARKER"']
                ready = subprocess.run(command, env=environment, capture_output=True, check=False)
                self.assertEqual(ready.returncode, 0, job)
                self.assertTrue(marker.exists(), job)
                for name in names:
                    with self.subTest(job=job, missing=name):
                        marker.unlink(missing_ok=True)
                        missing = subprocess.run(command, env={**environment, "ADP_DEVLAKE_" + name: ""},
                                                 capture_output=True, check=False)
                        self.assertNotEqual(missing.returncode, 0)
                        self.assertFalse(marker.exists())

    def test_missing_producer_cli_refuses_without_a_passing_summary(self):
        completed = subprocess.run(
            [sys.executable, str(SOURCE / "criterion_inventory.py"), "--require-pilot-ready"],
            cwd=ROOT, capture_output=True, text=True, check=False,
        )
        self.assertNotEqual(completed.returncode, 0)
        self.assertIn("pilot launch requires live producers", completed.stderr)
        self.assertEqual(completed.stdout, "")



if __name__ == "__main__":
    unittest.main()
