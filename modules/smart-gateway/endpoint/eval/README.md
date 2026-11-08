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

**That 88.89% is scoped to the 9 held-out rows only, not the full 36.**
`von calibrate` fits confidence, never the predicted choice (see above), so
the raw model's own accuracy on the 27 *training* rows was never checked by
anything in this directory before #9710 — the held-out number does not
average over them. Running all 36 rows through the raw model directly
(outside this calibration pipeline, same wording, same weights) got 27/36
(75%) before the #9710 wording fix below, 28/36 after it. Mention this when
quoting the held-out figure elsewhere; "88.9%" on its own overstates what has
actually been checked.

## #9710: haiku/sonnet wording fix for scope-blind routing

A live run of the evaluation harness (#9710) showed every classification call
for a self-contained but algorithmically hard single-function task (Exercism's
"say": integer-to-English-words with range validation) routing to `haiku`,
the cheapest tier, while structurally similar but much easier single-function
tasks also route to `haiku` — because the original criteria text defined tiers
purely by file-count scope ("small single-file fixes" vs. "multi-file changes
within one module"), never by how much reasoning the logic itself requires.

Tested two fixes locally against the real `wfzyx/von` weights (CPU, no
gateway/GPU involved) before touching anything committed:

- **Rejected**: rewording all three tiers' criteria, including opus, to
  mention reasoning difficulty directly. This made opus absorb almost
  everything — the full 36-example set's accuracy collapsed from 27/36 to
  12/36. This zero-shot classifier is far more sensitive to criteria wording
  than it looks; a change that reads better to a person can destabilize the
  whole distribution non-locally.
- **Shipped**: a narrow edit to *only* haiku and sonnet's descriptions —
  opus and the `instructions` line are untouched. Haiku now explicitly
  excludes edits "that do not require working through an algorithm or
  nontrivial edge cases"; sonnet now explicitly includes "a single function
  that needs a real algorithm or several edge cases handled correctly."
  Verified against the full 36-example set (27/36 → 28/36, no regression)
  and five new narrow-scope-but-hard probe examples (not yet part of the
  committed eval set — see the follow-up note below) that the old wording
  got wrong and the new wording gets right.

This did **not** fully fix the live "say" case in isolation: the exact
wrapper language a caller uses around a task ("Complete this stub exactly.
Return only the finished Python file ... no explanation.") shifts the
prediction toward haiku independent of the wording fix, because the gateway
forwards a caller's full message text verbatim to the classifier
(`resolve_model_family_from_classification` in
`modules/gateway/src/proxy/service.py`). Stripping that boilerplate and
sending the same unmodified criteria correctly predicts `sonnet`. That is a
caller-phrasing/state-text-construction question, not a criteria-wording one,
and is not addressed here.

**Follow-up not done in this change**: the five narrow-scope-but-hard and
three broad-scope-but-easy probe examples used to validate this fix are not
yet part of the committed 36-row eval set. Adding them would require adding
matching examples to the other tiers too to keep `evaluate_holdout.py`'s
balance check satisfied (max-min tier count difference ≤ 2, ≤ 50 rows total).
