"""Manual regression check for the #9710 scope-vs-difficulty routing fix.

Not run by CI and not part of the balanced 36-row calibration/holdout set in
`model_routing_eval.jsonl` -- `evaluate_holdout.py`'s own balance check caps
the tier-count spread at 2 and the total at 50 rows, and these 8 probes are
5 sonnet + 3 haiku with no opus examples, so folding them in as-is would
violate that invariant. They exist to answer one narrow question any future
wording change to haiku/sonnet should re-check: does it correctly separate a
single-function task that needs real algorithmic reasoning (should NOT be
haiku) from a multi-file task that is purely mechanical (should NOT be
sonnet/opus)? The original wording got all 5 narrow-scope-hard probes right
by accident (scope alone happened to agree with difficulty on these
specific inputs) but failed on the exact live case that prompted this file
-- see scope_difficulty_probes.jsonl's rationale for the "say" row and the
eval README's "#9710" section for the full investigation, including the
wrapper-language caveat this script does not cover.

Usage (same local setup as evaluate_holdout.py: von-sdk==1.3.7, the public
wfzyx/von weights available, VON_BASE_URL unset):

    python3 modules/smart-gateway/endpoint/eval/scope_difficulty_probes.py
"""

import json
import os
from pathlib import Path

EVAL_DIR = Path(__file__).resolve().parent


def run():
    if "VON_BASE_URL" in os.environ:
        raise ValueError("Unset VON_BASE_URL to probe with local inference")

    rows = [json.loads(line) for line in (EVAL_DIR / "scope_difficulty_probes.jsonl").read_text().splitlines()]
    schema = json.loads((EVAL_DIR / "choice_schema.json").read_text())
    calibration_path = EVAL_DIR / "calibrated" / "marker_calibration.json"
    os.environ["VON_CALIBRATION"] = str(calibration_path)
    os.environ["VON_CHAINS_DIR"] = "off"
    import von

    correct = 0
    for row in rows:
        answer = von.decide(state=row["state"], instructions=schema["instructions"], choices=schema["criteria"])
        ok = answer.choice == row["gold"]
        correct += ok
        mark = "OK " if ok else "XX "
        print(f"{mark}[{row['quadrant']:18s}] gold={row['gold']:7s} predicted={answer.choice:7s} {row['state'][:70]}")
    print(f"\n{correct}/{len(rows)} probes correct")


if __name__ == "__main__":
    run()
