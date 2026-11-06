# Offline model-tier routing calibration

`choice_schema.json` defines von's three-way Choice question: `opus`, `sonnet`,
or `haiku`. These are routing labels, not model IDs; resolution to versioned
models belongs to the separate gateway-integration work. Labeled rows repeat
this question using von's `state`/`instructions`/`choices`/`gold` shorthand;
`rationale` records the human labeling rubric. Choose the higher tier on a tie.

The eval set has 36 examples, 12 per tier. Every fourth row is held out for
evaluation (nine rows, three per tier); the remaining 27 rows fit the
confidence map. From the repository root, with `von-sdk==1.3.7` installed and
the public `wfzyx/von` weights available:

```sh
awk 'NR % 4 != 0' modules/smart-gateway/endpoint/eval/model_routing_eval.jsonl > /tmp/model_routing_train.jsonl
von calibrate /tmp/model_routing_train.jsonl --device cpu --folds 3 --seed 0 --out modules/smart-gateway/endpoint/eval/calibrated/marker_calibration.json
```

`von calibrate` accepts labeled JSONL, not a `--schema` option. It refits
confidence without changing the predicted choice. The committed
`marker_calibration.json` retains the shipped checkpoint's scoring-mode fields;
the von backend loads it when `VON_CALIBRATION` points to its absolute path.
This node does not change gateway traffic or deploy the artifact.

Run the held-out check locally with the same weights and `von-sdk==1.3.7`:

`VON_BASE_URL` must be unset, not empty. The evaluator rejects this variable
before importing von or writing a report so remote predictions cannot be
reported as results from the local calibration artifact.

```sh
python3 modules/smart-gateway/endpoint/eval/evaluate_holdout.py
```

The committed `holdout_report.json` records 8/9 correct (88.89%): the
concurrency-related request on line 24 was labeled `opus` and predicted
`sonnet`. Nine synthetic held-out examples do not establish live accuracy.
