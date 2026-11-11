## The problem in plain terms

Existing wiki publishing is repository-global and does not carry Product asset/attempt provenance. Product users therefore lack safely maintained guides and reusable onboarding sections.

**The fix in one line:** Generate, refresh and read attributable Product guides through a qualified documentation adapter.

## Description

- **Delivery owner:** S6 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** One qualified primary documentation adapter, versioned pages/sections, incremental checkpoints, guide read surfaces and source-backed onboarding.
- **Out of scope:** Mandatory OpenWiki replacement, running competing engines by default, repository commits, new graph dependencies and Profile onboarding configuration.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789, https://github.com/aws-e/adp/issues/9793, https://github.com/aws-e/adp/issues/9790. Contributes EC-02, EC-03, EC-04, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F001, MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — one documentation adapter, scoped sections and simple list/read clients; reuse common recovery.

## Impact analysis

Global wiki keys, stale explanations or unsanitized content could mislead users or disclose another Product's material. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/agent-context/images/ingestion/wiki_store.py`, `modules/agent-context/images/ingestion/ingest-repo.py`, `modules/gateway/frontend/src/pages/Knowledge.tsx`.

Use one existing DeepWiki-compatible documentation adapter by default; S11 may justify a bounded alternative without making it mandatory. Generate ordered guide sections as S1 items from S9 snapshots, with exact source/producer/config revisions and evidence. Reuse S9 checkpoint lifecycle; do not build another incremental scheduler or tour engine. Body-only edits refresh affected prose, and never commit generated content to source repositories.

GET .../guides and .../guides/{guide_id} supports source/role/objective filters and returns sections, citations, analyzed revision and coverage. Simple Guides panel and CLI list/read use that API, including empty/loading/partial/stale states. Tours are ordered admitted sections; missing map/trace is optional. Generated/source text is untrusted display data. Own frontend tests separately from Python store assertions; S3 consumes sections without being a producer prerequisite.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s6`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Generate and read guide sections for two authorized Product sources through API/UI/CLI. | Sections resolve to admitted source revisions/spans and producer versions; list/read views agree; another Product's sections are absent. | Assertions | Pre-merge / S6; live / S12 |
| AC-02 | Given scoped fixture, when: Interrupt generation after a persisted checkpoint and resume under the same compatible work identity. | Retained sections/checkpoints are reused; published output has one current version and complete receipt evidence; no source-repository files are committed. | Assertions | Pre-merge / S6; live / S12 |
| AC-03 | Given scoped fixture, when: Change behavior inside a function without changing its signature, then refresh the guide. | Affected explanation sections reference the new source revision; stale sections are explicitly superseded or unavailable according to the reader contract. | Assertions | Pre-merge / S6; live / S12 |
| AC-04 | Given scoped fixture, when: Make the documentation engine or an optional map unavailable and inspect the Product search/guide surfaces. | Coverage explains the unavailable stage; authorized source search and available guide sections remain usable; untrusted prose cannot inject active content. | Assertions | Pre-merge / S6; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_guides.py::test_scoped_sections_and_clients` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_guides.py::test_incremental_resume_without_repo_write` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_guides.py::test_body_only_refresh_updates_explanations` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_guides.py::test_partial_engine_failure_and_untrusted_content` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_guides.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S6 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
