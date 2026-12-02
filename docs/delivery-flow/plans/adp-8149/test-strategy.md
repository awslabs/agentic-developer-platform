# Product Context acceptance strategy

Status: refined backlog design, 2026-11-11; registered flow remains paused and unaccepted. No new scenario is claimed implemented or passed.

The canonical architecture is [Product Context](../../../product-context/architecture.md). These procedures elaborate its acceptance; they do not create new source authority or replace the repository issue-authoring contract.

## Independent fixtures and outcomes

- F1: version-pinned ADP source and an unrelated Python/TS-JS Product fixture, with two repositories and a technical document. Expected files, symbols, supported edges, endpoint/handler paths, changed spans, tests and citation spans are enumerated independently of the implementation under test.
- F2: two tenants, two Products, sibling Projects and the same repository registered at different revisions in Product and personal scopes. Current signed/installed identities and source grants are obtained through existing APIs; public files contain no real deployment identities or credentials.
- F3: recorded contributions for all five L5 kinds plus one privately referenced existing real completed result. Independently compare native result, admitted projection, retrieved evidence and later task decision. Record assessment submission counters before/after; the expected delta is zero.
- F4: fixed offline clock/seed, duplicate and reordered source events, a body-only code edit, interrupted worker checkpoints, pending artifacts, Context-entry/read-authority revocation, connection loss with retained imports, conflicting claims and preserved corrections.
- F5: release-control fixtures for single/mixed images, migration-only/shared-library changes and later unrelated builds. Independently specify allowed promotion decisions and the complete candidate digest/source set.

Fixtures have run-owned names. The setup records exact source, schema, configuration, adapter/model and target revisions. Use an injected clock and stable set ordering for deterministic assertions. Live model output is evaluated through supported evidence and task predicates, not literal generated wording. Any semantic judge has a versioned rubric and calibrated controls and is not the sole acceptance oracle.

Lifecycle, transport and dependency details: [design-boundaries.md](design-boundaries.md).

## Execution contract

S11 extends the existing runner at `modules/agent-context/eval/product_context/runner.py` and its versioned case/report schemas. Baseline qualification exists; integration/live cleanup remains incomplete. The same runner supports:

- `--mode qualify`: prove real transport/observer/cleanup binding on existing supported behavior and deliberately faulty controls. Missing future capabilities must be accurately reported as failed/incomplete, never forged as positive observations.
- `--mode integration --wave w1|w2`: run the exact source revision against isolated services/worker fixtures and the selected wave's required cases. Include real HTTP/UI/CLI serialization, PostgreSQL and controlled dependency adapters. Contract stubs are labelled; these runs do not claim deployed provider behavior.
- `--mode live --wave w3`: use installed UI/Chat, CLI, MCP, current source grants and actual worker outputs in the privately configured authorized target. Use existing completed L5 work; create no specialist assessment.

All modes take `--target-config PRIVATE_CONFIG --output REPORT`; private configuration is access controlled and never copied into public reports. The report records suite, case/AC IDs, every attempt, planned/executed/failed/blocked/skipped counts, independently evaluated assertions, revisions, coverage, cost/time and owned-cleanup outcome. Exit 0 requires all selected required cases to execute and pass with cleanup. Expected faulty qualification controls must be rejected by the evaluator; rejecting such a control is evidence about the evaluator, not a passing Product capability.

Pre-merge story selectors listed in issue drafts are proposed until implemented. Each implementation supplies runnable fixtures and meaningful negative cases; no test name alone establishes coverage. A run-only wave evaluation must not invent or repair missing tests. Repair belongs to S11 or the implementation owner. Retain failed attempts, then rerun on the corrected revision.

The proposed JSON report has `schema_version`, `wave`, `mode`, `required_case_ids`, `results`, `counts`, revision references and `cleanup.status`. Counts `required/passed/failed/blocked/skipped/not_run` cover only the selected required-case manifest; optional diagnostics are separate. The runner compares exact manifest IDs/independent assertions, not just totals. Cleanup is passed only when owned-resource assertions hold (including an intentionally empty owned set).

## Preparation and delivery order

Baseline qualification and scoped promotion control are already merged with preparation receipts. Retain them; do not repeat them as a new prerequisite or close S11/S12 prematurely. S11 owns fixture/cleanup/CI plumbing, feature owners own their selectors, and S12 owns final enhanced comparison/live proof.

S11's candidate decisions and baseline reports finish in Wave 1. S12 remains the final rollout/recovery owner in Wave 3. Full future feature scenarios are required to pass only after their implementation; the preparation receipt proves the evaluator honestly observes their success or failure.

There is exactly one evaluation issue per wave. W1 checks configured indexing/guides and combined retrieval; W2 checks traces/maps/impact/task preparation plus regression; W3 checks the installed release, final direct/current/enhanced comparison, recovery and cleanup. Machine acceptance binds the verified harness definition/revision and reports before registration; the current default writer must not silently replace that decision with human acceptance.

## Authority, recovery and completion

Recheck current authority before releasing snippets, artifacts, graph edges, answers or task packages, including after a long-running generation. Test denial independently across sources, caches, tasks and Product switching. Genuine source/target unavailability is a blocked live case, not an observed empty Product. Independent code work can continue.

Wait for an observable asynchronous condition within a recorded deadline; no arbitrary sleep constitutes success. Keep fixture ownership records and delete only created fixtures under existing deletion rules. Cleanup failure remains incomplete. Preserve native source data, historical evidence and operator-managed provider resources.

S12 verifies actual installed component digests/schema against the selected release. Completion evidence maps EC -> story AC -> scenario/test -> run/attempt -> assertion/result -> code/requirements/target revision. No invented improvement percentage is a gate; report measured comparative outcomes and satisfy the independently specified behavioral predicates.


The baseline is qualified by GitHub CI; see [preparation status](preparation-status.md). The proposed [machine evidence binding](evaluation-binding.md) derives W1/W2/W3 coverage of 35/54/58 from preserved cases and S15/S16 additions. Terminal sources become S15 and S16, respectively. The registered 32/48/52 binding remains unchanged until coordinator reconciliation. See the [source-backed review](../../../product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation) for concrete commands, fixtures and independent client/host assertions.
