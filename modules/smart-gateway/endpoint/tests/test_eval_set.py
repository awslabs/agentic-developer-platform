import json
import os
import sys
from importlib.util import module_from_spec, spec_from_file_location
import unittest
from collections import Counter
from pathlib import Path
from unittest.mock import Mock, call, patch


EVAL_DIR = Path(__file__).parents[1] / "eval"
TIERS = {"opus", "sonnet", "haiku"}

SPLIT_SPEC = spec_from_file_location("evaluate_holdout", EVAL_DIR / "evaluate_holdout.py")
SPLIT_MODULE = module_from_spec(SPLIT_SPEC)
SPLIT_SPEC.loader.exec_module(SPLIT_MODULE)


def load_rows():
    return [json.loads(line) for line in (EVAL_DIR / "model_routing_eval.jsonl").read_text().splitlines()]


class TestEvalSet(unittest.TestCase):
    def test_example_count_and_tier_coverage(self):
        rows = load_rows()
        self.assertGreaterEqual(len(rows), 30)
        self.assertLessEqual(len(rows), 50)
        self.assertEqual(set(Counter(row["gold"] for row in rows)), TIERS)
        self.assertEqual(len({row["state"] for row in rows}), len(rows))

    def test_each_example_cites_its_rubric_tier(self):
        for row in load_rows():
            with self.subTest(state=row["state"]):
                rationale = row["rationale"]
                self.assertEqual(rationale.splitlines(), [rationale])
                self.assertTrue(rationale.startswith(row["gold"].capitalize() + ": "))
                self.assertGreater(len(rationale.split(": ", 1)[1]), 10)

    def test_each_example_is_a_von_choice_request(self):
        instructions = set()
        choices = []
        for row in load_rows():
            with self.subTest(state=row["state"]):
                self.assertEqual(set(row), {"state", "instructions", "choices", "gold", "rationale"})
                self.assertTrue(row["state"].strip())
                self.assertEqual(set(row["choices"]), TIERS)
                self.assertTrue(all(description.strip() for description in row["choices"].values()))
                self.assertIn(row["gold"], row["choices"])
                self.assertIn("higher tier", row["instructions"])
                instructions.add(row["instructions"])
                choices.append(row["choices"])
        self.assertEqual(len(instructions), 1)
        self.assertTrue(all(option == choices[0] for option in choices))

    def test_schema_matches_each_calibration_request(self):
        schema = json.loads((EVAL_DIR / "choice_schema.json").read_text())
        self.assertEqual(schema["type"], "choice")
        self.assertEqual(set(schema["criteria"]), TIERS)
        for row in load_rows():
            self.assertEqual(row["instructions"], schema["instructions"])
            self.assertEqual(row["choices"], schema["criteria"])

    def test_calibration_artifact_is_loadable(self):
        artifact = json.loads((EVAL_DIR / "calibrated" / "marker_calibration.json").read_text())
        calibration_map = artifact["calibration_map"]
        self.assertTrue(artifact["independent_options"])
        self.assertEqual(set(calibration_map), {"bias", "entropy", "log_tokens", "n_options", "lo", "hi"})
        self.assertLess(calibration_map["lo"], calibration_map["hi"])
        self.assertEqual(artifact["calibration_report"]["n"], 27)
        self.assertIn("von calibrate", artifact["calibration_fitted_on"])
        self.assertEqual(artifact["calibrated_with_engine"], "von-sdk 1.3.7")
        self.assertTrue(artifact["weights_id"])

    def test_holdout_is_balanced_and_outside_training(self):
        rows = load_rows()
        training, holdout = SPLIT_MODULE.split_rows(rows)
        self.assertEqual(len(training), 27)
        self.assertEqual(len(holdout), 9)
        self.assertEqual(Counter(row["gold"] for _, row in holdout), {tier: 3 for tier in TIERS})
        self.assertEqual([line for line, _ in holdout], list(range(4, 37, 4)))
        self.assertFalse({row["state"] for row in training} & {row["state"] for _, row in holdout})

    def test_holdout_report_matches_labeled_split(self):
        training, holdout = SPLIT_MODULE.split_rows(load_rows())
        report = json.loads((EVAL_DIR / "holdout_report.json").read_text())
        self.assertEqual(report["training_rows"], len(training))
        self.assertEqual(report["held_out_rows"], len(holdout))
        self.assertEqual(report["tier_distribution"], {tier: 3 for tier in TIERS})
        self.assertEqual([(item["line"], item["gold"]) for item in report["predictions"]],
                         [(line, row["gold"]) for line, row in holdout])
        self.assertEqual(report["accuracy"]["total"], len(holdout))
        correct = sum(item["gold"] == item["predicted"] for item in report["predictions"])
        self.assertEqual(report["accuracy"]["correct"], correct)
        self.assertAlmostEqual(report["accuracy"]["rate"], correct / len(holdout), places=4)

    def test_rejects_undersized_eval_set(self):
        with self.assertRaisesRegex(ValueError, "30–50"):
            SPLIT_MODULE.split_rows(load_rows()[:27])

    def test_evaluation_rejects_remote_configuration_before_import_or_write(self):
        for base_url in ("https://von.example.invalid", "http://localhost:8000", ""):
            with self.subTest(base_url=base_url):
                with patch.dict(os.environ, {"VON_BASE_URL": base_url}), \
                     patch.dict(sys.modules, {"von": None}), \
                     patch.object(Path, "write_text") as write_report:
                    with self.assertRaisesRegex(ValueError, "Unset VON_BASE_URL"):
                        SPLIT_MODULE.evaluate()
                    write_report.assert_not_called()

    def test_evaluation_without_remote_configuration_uses_calibration(self):
        _, holdout = SPLIT_MODULE.split_rows(load_rows())
        schema = json.loads((EVAL_DIR / "choice_schema.json").read_text())
        von = Mock()
        von.decide.side_effect = [Mock(choice=row["gold"]) for _, row in holdout]
        with patch.dict(os.environ, {}, clear=True), \
             patch.dict(sys.modules, {"von": von}), \
             patch.object(Path, "write_text") as write_report, \
             patch("builtins.print"):
            SPLIT_MODULE.evaluate()
            self.assertEqual(os.environ["VON_CALIBRATION"],
                             str(EVAL_DIR / "calibrated" / "marker_calibration.json"))
            self.assertEqual(os.environ["VON_CHAINS_DIR"], "off")
        self.assertEqual(von.decide.call_args_list, [
            call(state=row["state"], instructions=schema["instructions"], choices=schema["criteria"])
            for _, row in holdout
        ])
        write_report.assert_called_once()
        report = json.loads(write_report.call_args.args[0])
        self.assertEqual(report["accuracy"], {"correct": 9, "total": 9, "rate": 1.0})
        self.assertEqual(report["predictions"], [
            {"line": line, "gold": row["gold"], "predicted": row["gold"]}
            for line, row in holdout
        ])

    def test_rejects_skewed_eval_set(self):
        rows = [{**row, "gold": "haiku"} if row["gold"] == "sonnet" else row for row in load_rows()]
        with self.assertRaisesRegex(ValueError, "skewed tier labels"):
            SPLIT_MODULE.split_rows(rows)

    def test_rejects_skewed_holdout_even_if_overall_balanced(self):
        rows = load_rows()
        held_sonnet = [index for index, row in enumerate(rows) if (index + 1) % 4 == 0 and row["gold"] == "sonnet"][:2]
        train_haiku = [index for index, row in enumerate(rows) if (index + 1) % 4 != 0 and row["gold"] == "haiku"][:2]
        for index in held_sonnet:
            rows[index] = {**rows[index], "gold": "haiku"}
        for index in train_haiku:
            rows[index] = {**rows[index], "gold": "sonnet"}
        with self.assertRaisesRegex(ValueError, "skewed tier labels"):
            SPLIT_MODULE.split_rows(rows)
