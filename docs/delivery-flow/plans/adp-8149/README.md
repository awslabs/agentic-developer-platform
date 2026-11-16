# Product Context #8149 — refined delivery backlog

**Status: revised flow saved and verified; execution remains paused and unaccepted.**
The 2026-11-11 review corrects thirteen original core stories and three evaluations,
adding answer clients [S15 #9831](https://github.com/aws-e/adp/issues/9831) and task
consumption [S16 #9832](https://github.com/aws-e/adp/issues/9832). The existing registered graph has now been revised to match these stories.
No flow/gate was accepted or resumed.

The [source-backed design and size review](../../../product-context/review-8149/design-review.md)
contains wire/storage/authority decisions, focused Context build/deployment findings, simplifications and independent verification contracts.
Product/Profile and native L5 ownership remains intact. Retained #8238 remains
separately owned and required for epic closure. S13 stays deferred.

## Executable stories

All rows are **Medium**, including integration/tests, for the bounded reasons in
the review. Evaluations are **Small run-only** work. Live access does not block
independent code/integration; S12 owns installed acceptance.

| Story | Wave | Depends on | Outcome / stop boundary |
|---|---|---|---|
| [S1 #9789](https://github.com/aws-e/adp/issues/9789) | W1 | Existing contracts | Two relations, wire contracts, admission and corrections; no new source authority. |
| [S11 #9790](https://github.com/aws-e/adp/issues/9790) | W1 | Existing contracts | Qualified fixture/cleanup/CI plumbing and baseline decisions; feature owners supply selectors. |
| [S14 #9791](https://github.com/aws-e/adp/issues/9791) | W1 | S1 | One configuration with existing Setup/API/CLI/tool adapters. |
| [S9 #9793](https://github.com/aws-e/adp/issues/9793) | W1 | S1, S14 | Existing queue/stages, shared snapshot/recovery and frozen index-request receiver. |
| [S2 #9794](https://github.com/aws-e/adp/issues/9794) | W1 | S1, S9, S11 | One structural adapter and graph-disabled Product-safe reads. |
| [S6 #9795](https://github.com/aws-e/adp/issues/9795) | W1 | S1, S9, S11 | One documentation adapter, scoped sections and simple guide clients. |
| [S10 #9792](https://github.com/aws-e/adp/issues/9792) | W1 | S1 | Five-kind normalization and supported reads, not five provider integrations. |
| [S3 #9796](https://github.com/aws-e/adp/issues/9796) | W1 | S1, S10, S2, S6 | Evidence-bound answer API; no client rollout. |
| [S15 #9831](https://github.com/aws-e/adp/issues/9831) | W1 | S3 | Actual Ask/Chat/MCP/CLI and citation UI. |
| [S4 #9797](https://github.com/aws-e/adp/issues/9797) | W2 | S2, S3; W1 evaluation | Supported trace traversal, no runtime discovery. |
| [S5 #9798](https://github.com/aws-e/adp/issues/9798) | W2 | S2, S3; W1 evaluation | Map and accessible list-first Explore, no viewer framework. |
| [S7 #9799](https://github.com/aws-e/adp/issues/9799) | W2 | S2, S3; W1 evaluation | Pinned diff/test relevance and read-only panel. |
| [S8 #9800](https://github.com/aws-e/adp/issues/9800) | W2 | S3, S10; after S4/S5/S7 | Bounded package API/evidence, not runtime injection. |
| [S16 #9832](https://github.com/aws-e/adp/issues/9832) | W2 | S8 | Existing task artifacts, host/SDK consumption and human inspection. |
| [S12 #9801](https://github.com/aws-e/adp/issues/9801) | W3 | S4, S5, S7, S8, S16; W2 and existing deployment gate | Exact release, enhanced comparison, installed proof and cleanup. |

## Cases and ownership

[W1 #9802](https://github.com/aws-e/adp/issues/9802) evaluates S15's complete source;
[W2 #9803](https://github.com/aws-e/adp/issues/9803) evaluates S16's complete source;
[W3 #9804](https://github.com/aws-e/adp/issues/9804) evaluates S12's installed release.
The [proposed manifest](cases.refinement.proposed.json) derives cumulative 35/54/58
cases. Original IDs remain; [subclaim moves](acceptance-moves.json) explain the
splits without silent renumbering. Runtime selectors are not implemented here.

See [test strategy](test-strategy.md), [boundaries](design-boundaries.md),
[EC mapping](criterion-mapping.json), [advisory file groups](file-groups.json) and
[issue snapshots](issues). Each feature supplies its selectors; S11 supplies
fixtures/cleanup/evidence production; S12 supplies final enhanced/live comparison.
Missing/blocked/skipped checks remain incomplete.

## Inert revision and coordinator handoff

[backlog.json](backlog.json) is corrected and unaccepted;
[story-mapping.json](story-mapping.json) records issue body readback.
[proposal.refinement.review.json](proposal.refinement.review.json) is the exact
**sanitized review-only** graph: 19 authored nodes, 53 edges. Policy, expiry,
existing gates and private bindings remain unchanged. [flow-refinement.json](flow-refinement.json)
records the delta/hash and coordinator action. Never submit public placeholders.

The coordinator saved **version 2: 20 registered nodes and 55 edges**, including
the same initial acceptance gate. Live preview, save and readback match the
reviewed graph, 35/54/58 case sets and S15/S16/S12 terminal sources. Product,
Project, repository bindings, proposed policy, expiry and pause are preserved;
no runs exist. Receipts and exact runtime identifiers stay in `.private/`.
No recurring checkpoint is added. Target/deployment/deletion authority remains.

## Preserved historical evidence

PR #9806 merged the original plan. [proposal.review.json](proposal.review.json),
[backlog.draft.json](backlog.draft.json), [publication.json](publication.json) and
[validation.json](validation.json) retain the **prior** registration/preview,
not validation of this refinement. Recorded engine readback was 18 nodes/50 edges,
including its initial acceptance gate. The initial revision preview exposed an
editor limitation, corrected by
[PR #9837](https://github.com/aws-e/adp/pull/9837). The subsequent preview/save
succeeded; see the [revision check](../../../product-context/review-8149/verification.md#coordinator-revision-check-2026-11-11).
`emission.py` now prepares the explicit reviewed refinement using an existing
private plan readback. It preserves the stored Product/Project/repository bindings
and proposed bounds, and writes only the private executable proposal. It does
not submit or approve anything:

```bash
python3 docs/delivery-flow/plans/adp-8149/emission.py \
  --plans-readback docs/delivery-flow/plans/adp-8149/.private/revision-plans-before.json
```

S12 hold and S11 baseline qualification are already merged; see
[preparation status](preparation-status.md) and successful GitHub run
[42852313290](https://github.com/aws-e/adp/actions/runs/42852313290). Baseline
qualification does not accept future features.

Review is charged within the existing $2,000 total. [Budget handoff](budget-handoff.md)
records the refreshed preparation ledger and outstanding settlement. Reconcile
final preparation costs before owner acceptance, reducing proposed delivery
bounds if needed to remain within $2,000. The $200/run financial supplement is
still pending acceptance; concurrency five and the original expiry are preserved.
