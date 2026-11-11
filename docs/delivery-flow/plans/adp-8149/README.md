# Product Context #8149 — delivery backlog

**Status:** confirmed backlog published on 2026-11-10. All 13 implementation stories and three evaluations are native children of #8149. The S12 hold is merged and S11 has two passing preparatory qualification runs; autonomous registration awaits their final workflow/financial bindings; no flow has been registered or accepted.

Reuse [epic #8149](https://github.com/aws-e/adp/issues/8149): **13 implementation stories, three wave evaluations, one epic amendment**. Optional S13 remains deferred. Existing #8238 retains its ownership and acceptance outside this flow; completing this flow does not by itself close the whole epic.

The [confirmed intent](intent.md) carries the approved outcome, three-wave sequence, $2,000 combined preparation/delivery ceiling, at most $300/run, five concurrent actions and a 14-day window. Preparation spend/reservations reduce the eventual flow allowance. One grouped backend/worker rollout is preferred, at most two including live recovery activations; normal Gateway/frontend delivery continues.

## Numbered backlog

Every story has the six canonical sections, concrete design/entry points, advisory create/modify file groups, four stable ACs and four scenario mappings. Dependencies below describe capability/merge order; the wave evaluation joins all required outcomes. Predecessor tests use controlled contract adapters where downstream code does not yet exist.

| # | Story | Wave | Requires | Artifact groups |
|---|---|---|---|---|
| 1 | [S1 — Admit versioned Product understanding with evidence and scoped storage](https://github.com/aws-e/adp/issues/9789) | W1 | Existing contracts | Contracts; Context storage; Authority integration; Validation |
| 2 | [S11 — Qualify engines and the Product Context evaluation harness](https://github.com/aws-e/adp/issues/9790) | W1 | Existing contracts | Harness; Evaluation CI; Controls and methodology |
| 3 | [S14 — Configure Product Context through UI, API and CLI](https://github.com/aws-e/adp/issues/9791) | W1 | S1 | Configuration API and storage; Setup UI; CLI; Validation |
| 4 | [S9 — Execute shared indexing and recover Product refresh work](https://github.com/aws-e/adp/issues/9793) | W1 | S1, S14 | Gateway scheduling; Worker stages and recovery; Validation |
| 5 | [S2 — Index and retrieve Product-scoped code structure without Neptune](https://github.com/aws-e/adp/issues/9794) | W1 | S1, S9, S11 | Structural producer; Product structural reads; Validation |
| 6 | [S6 — Maintain source-backed Product guides and onboarding sections](https://github.com/aws-e/adp/issues/9795) | W1 | S1, S9, S11 | Guide producer; Guide reads and clients; Validation |
| 7 | [S10 — Reuse admitted L5 findings and supported service reads](https://github.com/aws-e/adp/issues/9792) | W1 | S1 | Context service adapters; Authority mediation; Capability documentation; Validation |
| 8 | [S3 — Answer Product questions across sources with verifiable citations](https://github.com/aws-e/adp/issues/9796) | W1 | S1, S10, S2, S6 | Retrieval and explanation; API and tool mediation; Ask and citations; Validation |
| 9 | [S4 — Trace supported Product features across components](https://github.com/aws-e/adp/issues/9797) | W2 | S2, S3 | Trace read model; Clients and authority; Validation |
| 10 | [S5 — Explore Product architecture with evidence drill-down](https://github.com/aws-e/adp/issues/9798) | W2 | S2, S3 | Map read model; Explore UI; Validation |
| 11 | [S7 — Explain diff impact and recommend relevant tests](https://github.com/aws-e/adp/issues/9799) | W2 | S2, S3 | Diff analysis; API and CLI; Validation |
| 12 | [S8 — Prepare bounded evidence for an agent task](https://github.com/aws-e/adp/issues/9800) | W2 | S3, S10; integration after S4, S5, S7 | Task context assembly; Task bootstrap integration; Validation |
| 13 | [S12 — Control grouped rollout and qualify the complete Product experience](https://github.com/aws-e/adp/issues/9801) | W3 | S4, S5, S7, S8 | Promotion and build control; Rollout and recovery; Qualification |

## Wave boundaries and evaluations

| Wave | Boundary | Evaluation |
|---|---|---|
| W1 — Configure and query | Merged and integration-tested configuration, indexing/refresh, guides, structural data, L5 adapters and cited queries. | [W1 evaluation](https://github.com/aws-e/adp/issues/9802) |
| W2 — Understand and prepare changes | Merged and integration-tested traces/maps, diff/test impact and task packages, plus selected W1 regression. | [W2 evaluation](https://github.com/aws-e/adp/issues/9803) |
| W3 — Install and qualify | Compatible grouped release, installed human/agent journeys, final comparison and recovery/cleanup. | [W3 evaluation](https://github.com/aws-e/adp/issues/9804) |

No recurring human wave evaluation is proposed. S11 qualifies the machine harness before registration; final execution still retains initial owner acceptance and actual target/deployment/deletion authorization. No authoring action approves those gates.

## Preparation and shared ownership

S11 first qualifies the evaluator on current supported paths and faulty controls. S12 makes Context promotion control effective with its own bootstrap merge, before other affected merges can trigger deployment. These are partial deliverables of the same open issues, not duplicated story nodes. S11 finishes engine/baseline work in W1; S12 remains final integration/rollout owner in W3.

S9 owns configuration-to-stage execution and adapter registration; S14 owns persisted configuration. S3 integrates common query/Chat surfaces after structural/guide producers. S12 coordinates shared-file merges. The file list is informational, not a file-locking or execution-permission mechanism.

- [Epic amendment](issues/epic-8149.md)
- [Implementation boundaries](design-boundaries.md): retained imports, exact-version checkpoints, mutation authority, transport limits and preparation accounting.
- [Evaluation strategy](test-strategy.md): fixture/oracle, report and live/integration contracts.
- [Existing-work reconciliation](overlap-review.md): retain native hierarchy and consume existing capability deltas.
- [Confirmed published backlog](backlog.json) and [publication ledger](story-mapping.json): real issue identities and verified body hashes. The original reviewed snapshot remains in [backlog.draft.json](backlog.draft.json).
- [Full EC → qualified AC mapping](criterion-mapping.json).
- [Flow-node file groups](file-groups.json): full repository-relative create/modify/modify-after paths in the existing display schema.

## Publication and registration handoff

[Plan PR #9806](https://github.com/aws-e/adp/pull/9806) records this backlog. [Merged preparation PR #9807](https://github.com/aws-e/adp/pull/9807) implements the S12 hold/build-selection portion. Merged evaluator PR #9812 and follow-up fixes passed [actual GitHub CI](https://github.com/aws-e/adp/actions/runs/42852313290): two fresh 14/14 runs, real OIDC and cleanup. See [preparation status](preparation-status.md) for exact completed checks and remaining prerequisites.

Publication is complete: GitHub bodies were read back, dependency/criterion links resolved and native children verified. Existing #8238 remains under #8149; #8149 remains under #5411. All bodies retain the canonical sections and fit the 8 KiB limit. Detailed files remain advisory.

The emission adapter preserves machine evaluations and advisory file groups that the stock writer omits. Local validation and live Gateway preview passed: 17 nodes, 48 edges, bounded execution, no violations. The separate financial supplement/readback remains an activation step; draft registration alone cannot apply the run/chain limits.

The owner confirmed intent and backlog granularity/dependencies before publication. Baseline preparation is complete. The flow is registered inert, with execution paused and no agent dispatched.


## Emitted plan

[Machine evidence binding](evaluation-binding.md) and [budget allocation](budget-handoff.md)
reconcile preparation with remaining work. [proposal.review.json](proposal.review.json)
is a sanitized **review-only** copy: Product/Project/installation values are placeholders.
Never submit it. `emission.py` uses the installed skill writer and verified private
facts to produce `.private/proposal.authored.json`; executable facts and submission
receipts are excluded from Git. Story file groups use the existing advisory display
schema and do not constrain implementation paths.

Registered readback: **18 nodes and 50 edges**, including the engine-added initial acceptance gate. The budget UI exposes the proposed $1,700 limit, concurrency five and expiry. All 13 story cards retain their advisory file groups. Initial owner acceptance and the separate financial-limit readback precede resuming execution. The existing W3 deployment checkpoint remains. Exact flow/gate identities and plan hash are retained privately in `.private/submission.json`.
