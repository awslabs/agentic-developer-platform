# Machine evaluation binding

**2026-11-11 refinement:** This document describes the proposed binding after
the source-backed review. The registered flow still holds the old 32/48/52
binding. [Exact inert revision](proposal.refinement.review.json),
[case manifest](cases.refinement.proposed.json) and
[coordinator reconciliation](flow-refinement.json) must move together; no
registered state was changed by this review.

The flow uses the existing `repository-evaluation/v1` reader with machine
acceptance. It verifies accepted story merges, GitHub App checks and a successful
workflow's report. It grants no workflow-dispatch or deployment authority.
`workflow-evaluation/v1` is a different, human-acceptance contract and is not used.

The [qualified baseline run](https://github.com/aws-e/adp/actions/runs/42852313290)
proved two fresh 14/14 qualification runs, real GitHub OIDC, worker observations
and owned cleanup at `42a61b40a9ad7337649c5bbc2717a4b9d5b3858a`.
Its `qualify` report cannot satisfy any delivery evaluation below.

| Evaluation | Complete source | Required report | Cases |
|---|---|---|---|
| W1 | S15's accepted merge, containing every W1 predecessor | `integration`, `w1` | 35 |
| W2 | S16's accepted merge, containing W1 and S4/S5/S7/S8 | `integration`, `w2` | 54, including W1 regression |
| W3 | S12's accepted release source, containing W1/W2 | `live`, `w3` | 58 |

S8 follows S4, S5 and S7 within W2; S16 follows S8. S15/S16 add three independently
specified cases each; original IDs remain with explicit subclaim moves in
[acceptance-moves.json](acceptance-moves.json). Counts are derived from those
cases, not a quota. S4/S5/S7 remain parallel. The native
reader verifies that every direct story predecessor is an ancestor of the tested
revision, so accepting an arbitrarily earlier W2 merge would be incorrect.

Each evaluation declares every direct story predecessor and requires its `check`
check from GitHub Actions (App 15368), alongside the engine's normal reviewed
merge evidence. Its workflow is `.github/workflows/product-context-evaluation.yml`,
job `Evaluate Product Context`, artifact `product-context-evaluation`, file
`report.json`. Source and workflow definition resolve to the terminal story's
accepted merge. The reader verifies repository identity, exact source, definition,
successful job, latest attempt, archive digest and freshness (up to seven days).
Contract-compatible verifier updates do not invalidate this read-only binding.

Report predicates require the correct mode/wave, one full run, all expected case
IDs, every case passed, all three independent selector assertions true, zero
failed/blocked/skipped/not-run cases and successful cleanup. The workflow's
independent `validate_report`/`finalize` checks remain mandatory; a supplied
`accepted: true` or a merged PR alone is insufficient.

## S11's remaining CI integration

S11 extends the existing evaluator; it does not recreate the qualified baseline.
It owns isolated integration fixtures, cleanup, direct/current baseline comparison
and the merge-to-evidence producer. Feature owners implement their own selectors;
S12 owns the final enhanced comparison and installed selectors. CI must automatically produce the W1/W2 report
after the terminal merge, and S12 invokes the same producer after authorized
grouped rollout for W3. No evaluation depends on a person manually dispatching CI.

W1/W2 production now uses the terminal commit's `push` event. The terminal
story changes `modules/agent-context/eval/product_context/wave-request.json` in
that commit, selecting `w1` or `w2` and a distinct request ID. The workflow runs
only for that path on protected `main`, takes both source and definition from the
immutable event SHA, and checks the source before protected credentials. A later
merge cannot change an already queued run. No tag, branch or target permission
is widened. The request file is execution metadata, not generated Product content.

The native contract must explicitly opt into `run_events: [push]` and set
`dispatch_only: false`. Existing contracts still accept only dispatched runs.
Every predecessor ancestry, required check, artifact and scenario predicate
remains mandatory. A corrective harness commit after S15 may be accepted as an
explicit immutable source/definition through the existing evaluation amendment;
it must contain S15 and every other accepted W1 predecessor. It cannot inherit
an old report or claim that the earlier revision contained the correction.

The retry entrypoint finds the original push run at the requested source and
retries its failed jobs. It never dispatches moving `main`, creates another
source, or skips a newer failure to reuse older success. If no push run exists,
the request file must be part of the intended terminal source. W3 stays with
S12's authorized rollout and exact-source evidence contract; this automatic
integration request cannot select live mode or W3.

The producer must deduplicate by wave/source and retain failed attempts. Evidence
production may retry; it must not approve an engine gate or use a different
revision to make a failing wave appear green. Keep reports private except for the
existing sanitized summary. W1/W2 use isolated services and do not release the held
Context backend/worker images. W3 independently checks installed artifacts and
all existing deployment, target and cleanup restrictions.

The baseline qualification is complete. The future-feature selectors and automatic
wave production above remain their named owners' deliverables, and cannot pass before those
deliverables exist.
