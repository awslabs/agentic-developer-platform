## The problem in plain terms

Current search returns excerpts without a combined, cited answer across Product repositories, guides and L5 results.

**The fix in one line:** Serve cited Product answers through Ask/Chat, MCP and CLI.

## Description

- **Delivery owner:** S3 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Common retrieval/answer API, claim evidence and service-read composition. [S15 #9831](https://github.com/aws-e/adp/issues/9831) owns client/Chat delivery.
- **Out of scope:** Natural-language reinterpretation of structural understand, new chat runtime, specialist assessment submission and copying source authority into prompt text.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789, https://github.com/aws-e/adp/issues/9792, https://github.com/aws-e/adp/issues/9794, https://github.com/aws-e/adp/issues/9795. Contributes EC-02, EC-04, EC-05, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F001, MOD-027-F001, MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — one retrieval/answer API; client rollout is split into S15.

## Impact analysis

A plausible combined answer can hide unsupported claims, stale evidence or cross-scope cache leakage. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/src/knowledge/search.py`, `modules/gateway/src/agentauth/chat_answer_evidence.py`, `modules/gateway/frontend/src/pages/AgentChat.tsx`, `modules/tools/facade/tools_facade/server.py`.

Own common retrieval and evidence-bound answer assembly over authorized S1 sources/guides and S10 evidence, optionally S2 relationships. Use existing search and model/budget admission, no new cache or chat runtime. Filter before ranking/model input and recheck authority before release. Missing optional enrichment yields partial coverage; revoked content never returns.

POST /agent-context/products/{product_id}/explain accepts question, source filters, max_items 20/50, max_tokens 4000/16000 and freshness policy. Return sections, claim evidence, native/analyzed revisions, corrections/conflicts, coverage and truncation. Invalid bounds 422, unavailable required capability 503. Unsupported citations are rejected; stale evidence requires explicit policy/current authority. Register the human-authorized API router; do not infer authority from request text.

S15 owns MCP/CLI/Ask/Chat wiring and real client parity. S3 supplies contract fixtures and API integration tests without waiting for S15. Keep existing search/target-based understand semantics and personal behavior. Original AC-01/04 client subclaims move to S15 AC-01; revocation during actual Chat delivery moves to S15 AC-02. Original IDs remain for backend predicates.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s3`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Ask a fixture question requiring known facts from two repositories, a document and one admitted L5 result through the real human-authorized API; S15 owns the client subclaim. | Returned claims cite the independently known supporting evidence and revisions; the API uses the scoped answer contract and disclose missing optional sources. | Assertions | Pre-merge / S3; live / S12 |
| AC-02 | Given scoped fixture, when: Remove a cited Context entry/revoke caller or contribution read access during generation; repeat from another Product/role. | Protected snippets, answer claims and citations are removed or the request is denied before release; no cached cross-scope disclosure occurs. | Assertions | Pre-merge / S3; live / S12 |
| AC-03 | Given scoped fixture, when: Provide conflicting native revisions, an unavailable service and a generated unsupported claim. | Conflicts/mixed revisions and partial coverage are explicit; unsupported claim citations are rejected; no new service assessment is created. | Assertions | Pre-merge / S3; live / S12 |
| AC-04 | Given scoped fixture, when: Exceed request bounds, inspect a truncated answer and then use existing personal search/target-based understand. | Invalid bounds yield 422; valid output stays bounded and reports omissions; legacy callers keep their existing semantics and budget accounting. | Assertions | Pre-merge / S3; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_multi_source_answer_api` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_revocation_during_answer_and_cache_isolation` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_conflicts_missing_provider_and_citation_validation` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_bounds_billing_and_legacy_compatibility` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_explain.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S3 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
