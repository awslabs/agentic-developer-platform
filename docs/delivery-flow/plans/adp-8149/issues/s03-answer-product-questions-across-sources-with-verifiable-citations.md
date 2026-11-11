## The problem in plain terms

Current search returns excerpts without a combined, cited answer across Product repositories, guides and L5 results.

**The fix in one line:** Serve cited Product answers through Ask/Chat, MCP and CLI.

## Description

- **Delivery owner:** S3 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Common retrieval/answer assembly, claim-level evidence, supported service-read composition, Ask/Chat integration and new explain operation.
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

## Impact analysis

A plausible combined answer can hide unsupported claims, stale evidence or cross-scope cache leakage. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/gateway/src/knowledge/search.py`, `modules/gateway/src/agentauth/chat_answer_evidence.py`, `modules/gateway/frontend/src/pages/AgentChat.tsx`, `modules/tools/facade/tools_facade/server.py`.

1. Create one retrieval pipeline over current authorized S1 source/guide items and S10 service evidence. Optional S2 expansion adds qualified relationships; lack of graph/guides returns explicit partial coverage. Revalidate source/attempt visibility before snippets, answers and cache release; keys include applicable authority and source versions.

2. Propose POST /agent-context/products/{product_id}/explain with question, optional source-binding filters, max_items (default 20, maximum 50), max_tokens (default 4000, maximum 16000) and freshness policy. Return answer sections, claim-to-evidence references, source/native/analyzed revisions, conflicts, coverage and truncation. Invalid bounds return 422; unavailable evidence never becomes an invented fact.

3. Preserve knowledge___search/understand and legacy personal behavior. Add knowledge___explain through actual Gateway/facade/private-mediator/Door transport with matching operation allowlists and discoverable schemas. CLI adds adp knowledge explain against the same authorized surface; existing asset search remains compatible.

4. Wire existing Chat generation/tool execution to this retrieval pipeline; assert it is actually invoked. Ask reuses /chat?product=...&project=... and its server-bound session. Extend AnswerEvidence/ChatMessageRenderer for claim citations and source-owner corrections; prompt/URL fields cannot grant authority.

5. Use existing model/budget admission and bounded service reads. Cite only admitted evidence. Stale serving needs explicit reader policy and current authority; show mixed analyzed revisions.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Retrieval and explanation<br>`modules/agent-context/door/` | `retrieval.py`<br>`explain_backend.py` | `server.py` |
| API and tool mediation<br>`modules/gateway/` | `src/knowledge/understanding_routes.py` | `src/agentauth/product_knowledge.py`<br>`src/internal/tools_knowledge.py`<br>`src/agentauth/chat_answer_evidence.py`<br>`cli/adp-knowledge.py`<br>`src/knowledge/routes.py`<br>`src/agentauth/chat_tools.py`<br>`src/agentauth/chat_platform_tools.py` |
| Ask and citations<br>`modules/gateway/frontend/src/` | `services/productUnderstanding.ts` | `pages/Knowledge.tsx`<br>`pages/AgentChat.tsx`<br>`components/chat/ChatMessageRenderer.tsx`<br>`types/chat.ts` |
| Validation<br>`modules/` | `agent-context/tests/integration/test_product_explain.py` | `gateway/tests/knowledge/test_content_search.py`<br>`gateway/tests/internal/test_tools_knowledge.py`<br>`gateway/frontend/src/__tests__/pages/Knowledge.test.tsx` |

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Ask a fixture question requiring known facts from two repositories, a document and one admitted L5 result through API/MCP/CLI and Product Chat. | Returned claims cite the independently known supporting evidence and revisions; interfaces use the same scoped answer contract and disclose missing optional sources. | Assertions | Pre-merge / S3; live / S12 |
| AC-02 | Given scoped fixture, when: Remove a cited Context entry/revoke caller or contribution read access during generation; repeat from another Product/role. | Protected snippets, answer claims and citations are removed or the request is denied before release; no cached cross-scope disclosure occurs. | Assertions | Pre-merge / S3; live / S12 |
| AC-03 | Given scoped fixture, when: Provide conflicting native revisions, an unavailable service and a generated unsupported claim. | Conflicts/mixed revisions and partial coverage are explicit; unsupported claim citations are rejected; no new service assessment is created. | Assertions | Pre-merge / S3; live / S12 |
| AC-04 | Given scoped fixture, when: Exceed request bounds, inspect a truncated answer and then use existing personal search/target-based understand. | Invalid bounds yield 422; valid output stays bounded and reports omissions; legacy callers keep their existing semantics and budget accounting. | Assertions | Pre-merge / S3; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_multi_source_answer_and_client_parity` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_revocation_during_answer_and_cache_isolation` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_conflicts_missing_provider_and_citation_validation` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_explain.py::test_bounds_billing_and_legacy_compatibility` | planned |

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_explain.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S3 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
