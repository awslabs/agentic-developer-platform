import json
import os
from collections import Counter
from pathlib import Path


EVAL_DIR = Path(__file__).resolve().parent
TIERS = {"opus", "sonnet", "haiku"}


def split_rows(rows):
    if not 30 <= len(rows) <= 50:
        raise ValueError("eval set must contain 30–50 labeled rows")
    counts = Counter(row["gold"] for row in rows)
    if set(counts) != TIERS or max(counts.values()) - min(counts.values()) > 2:
        raise ValueError("eval set has missing or skewed tier labels")

    training = [row for line, row in enumerate(rows, 1) if line % 4 != 0]
    holdout = [(line, row) for line, row in enumerate(rows, 1) if line % 4 == 0]
    held_counts = Counter(row["gold"] for _, row in holdout)
    if set(held_counts) != TIERS or min(held_counts.values()) < 2 or max(held_counts.values()) - min(held_counts.values()) > 1:
        raise ValueError("held-out set has missing or skewed tier labels")
    return training, holdout


def evaluate():
    if "VON_BASE_URL" in os.environ:
        raise ValueError("Unset VON_BASE_URL to evaluate the calibrated holdout with local inference")

    rows = [json.loads(line) for line in (EVAL_DIR / "model_routing_eval.jsonl").read_text().splitlines()]
    training, holdout = split_rows(rows)
    schema = json.loads((EVAL_DIR / "choice_schema.json").read_text())
    calibration_path = EVAL_DIR / "calibrated" / "marker_calibration.json"
    calibration = json.loads(calibration_path.read_text())
    if calibration["calibration_report"]["n"] != len(training):
        raise ValueError("calibration row count does not match the training split")

    os.environ["VON_CALIBRATION"] = str(calibration_path)
    os.environ["VON_CHAINS_DIR"] = "off"
    import von

    predictions = []
    for line, row in holdout:
        answer = von.decide(state=row["state"], instructions=schema["instructions"], choices=schema["criteria"])
        predictions.append({"line": line, "gold": row["gold"], "predicted": answer.choice})

    correct = sum(prediction["gold"] == prediction["predicted"] for prediction in predictions)
    report = {
        "training_rows": len(training),
        "held_out_rows": len(holdout),
        "tier_distribution": dict(sorted(Counter(row["gold"] for _, row in holdout).items())),
        "accuracy": {"correct": correct, "total": len(holdout), "rate": round(correct / len(holdout), 4)},
        "predictions": predictions,
    }
    (EVAL_DIR / "holdout_report.json").write_text(json.dumps(report, indent=2) + "\n")
    print(json.dumps(report, indent=2))


if __name__ == "__main__":
    evaluate()
