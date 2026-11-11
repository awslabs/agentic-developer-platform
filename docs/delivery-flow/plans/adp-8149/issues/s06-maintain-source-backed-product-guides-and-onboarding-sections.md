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

## Impact analysis

Global wiki keys, stale explanations or unsanitized content could mislead users or disclose another Product's material. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/agent-context/images/ingestion/wiki_store.py`, `modules/agent-context/images/ingestion/ingest-repo.py`, `modules/gateway/frontend/src/pages/Knowledge.tsx`.

1. Use S11's OpenWiki/DeepWiki comparison to select the initial adapter; retain an explicit availability/alternative decision. Reuse section chunking and existing worker packaging, but replace repository-global wiki keys for Product work with S1/S9 publication identity, source provenance and current grants.

2. Persist pages/checkpoints and producer/model/configuration versions under the Product asset/attempt boundary. Resume uses S1/S9 server-authorized exact-version checkpoint reads, not a widened Product prefix grant. Restore compatible incremental state in ephemeral workers; a body-only source change invalidates dependent prose even if symbol signatures are unchanged.

3. Propose GET /agent-context/products/{product_id}/guides and GET .../guides/{guide_id} with source/role/objective filters and explicit analyzed revision. Return ordered sections, evidence references, uncertainty and coverage. UI adds a Guides panel using shared components; CLI adds matching list/read operations through the same API.

4. Guide sections become searchable S1 items for S3, without depending on S3's answer generator. Tours use admitted sections and optional maps/traces; missing enrichment yields a partial guide. Treat source/generated text as untrusted display data and keep generated instructions advisory; no automatic source-repository modification.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Guide producer<br>`modules/agent-context/images/ingestion/` | `guide_adapters.py` | `wiki_store.py`<br>`capability_plan.py` (after S9) |
| Guide reads and clients<br>`modules/gateway/` | `src/knowledge/guide_routes.py`<br>`frontend/src/components/knowledge/ProductGuidesPanel.tsx` | `frontend/src/pages/Knowledge.tsx`<br>`cli/adp-knowledge.py` |
| Validation<br>`modules/` | `agent-context/tests/integration/test_product_guides.py`<br>`gateway/frontend/src/__tests__/components/knowledge/ProductGuidesPanel.test.tsx` | `agent-context/tests/unit/test_wiki_store.py` |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_guides.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S6 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
