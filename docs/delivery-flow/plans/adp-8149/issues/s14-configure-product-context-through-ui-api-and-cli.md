## The problem in plain terms

Product users can choose sources and refresh settings but cannot select the understanding capabilities and engines that should run. Separate client-specific settings would drift.

**The fix in one line:** Save one revisioned Product Context configuration and expose equivalent Setup, API and CLI behavior.

## Description

- **Delivery owner:** S14 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Context-owned capability configuration, dependency resolution, engine availability, source references and Setup/client parity.
- **Out of scope:** Profile/source credential ownership, new service principals, worker orchestration and automatic provider assessment creation.
- **Dependencies:** https://github.com/aws-e/adp/issues/9789. Contributes EC-07, EC-05.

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

Configuration drift or copied source credentials would break execution and Product isolation. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/gateway/src/knowledge/product_source_routes.py`, `modules/gateway/src/knowledge/product_storage_routes.py`, `modules/gateway/frontend/src/components/knowledge/ProductSourcesPanel.tsx`.

1. Propose GET/PUT /agent-context/products/{product_id}/configuration. PUT requires expected revision, qualified source selectors (existing binding or registered asset ID, including documents/URLs/uploads), requested capability keys, qualified engine/version/options, refresh policy and bounded execution settings. Return revision, requested/effective capabilities, dependency reasons, availability and readiness separately. Stale writes return 409; invalid selections return 422; unauthorized writes have no effect.

2. Persist configuration in Context-owned product_context_configuration through an additive migration. GET requires Product read access; shared PUT requires Product owner/platform admin and current access, not membership alone; reference Profile source/L5/storage IDs instead of copying credentials or native service settings. S9 consumes the immutable revision and owns run/stage status.

3. Capability keys are source_search, guides, structure, impact and completed_work. impact implies structure; default choices preserve current source search without enabling all engines. Unsupported engines remain explicit unavailable choices and cannot silently fall back to a paid alternative.

4. Add Product Context Setup within the existing Product Knowledge route; keep personal /knowledge behavior and existing source/storage panels. Reuse platform Tabs, forms, LineIcon/AssetTypeIcon and accessible controls. CLI adds proposed adp knowledge configuration show/set using the same API; update command discovery/help, and add explicitly delegated knowledge___configuration/configure access with separate read/write admission; discovery never grants mutation.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Configuration API and storage<br>`modules/` | `gateway/src/knowledge/capability_configuration.py`<br>`gateway/src/knowledge/capability_routes.py`<br>`agent-context/alembic/versions/020_product_context_configuration.py`<br>`gateway/src/internal/tools_context_configuration.py` | `gateway/src/knowledge/routes.py`<br>`gateway/src/internal/tools_knowledge.py`<br>`gateway/src/agentauth/product_knowledge.py` |
| Setup UI<br>`modules/gateway/frontend/src/` | `components/knowledge/ProductContextSetup.tsx` | `pages/Knowledge.tsx` |
| CLI<br>`modules/gateway/cli/` |  | `adp-knowledge.py`<br>`command-manifest.json` |
| Validation<br>`modules/gateway/` | `tests/knowledge/test_capability_configuration.py`<br>`frontend/src/__tests__/components/knowledge/ProductContextSetup.test.tsx` | `tests/cli/test_adp_knowledge.py` |

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Save repository plus document/URL choices through API/UI/CLI and delegated agent transport; read effective configuration. | All clients expose equivalent normalized configuration/revision; impact includes structure with an explicit reason; configuration never claims indexing has completed. | Assertions | Pre-merge / S14; live / S12 |
| AC-02 | Given scoped fixture, when: Submit an old revision, foreign source or unknown engine; attempt PUT as a read-only member or ungranted agent. | Stale revision yields 409; invalid selections yield 422/denial; member/ungranted-agent writes are denied without changing configuration or credentials. | Assertions | Pre-merge / S14; live / S12 |
| AC-03 | Given scoped fixture, when: Disable a capability and inspect the immutable configuration/source registry; S9 separately proves scheduler suppression. | The new revision encodes disabled work without deleting imports/native assets; connection loss and read invalidation remain distinct. No S9 implementation is needed for this merge check. | Assertions | Pre-merge / S14; live / S12 |
| AC-04 | Given scoped fixture, when: Switch Products in Setup and operate the form using keyboard navigation; inspect personal Context afterward. | No previous Product settings leak into the next view; source/storage controls and personal behavior remain usable; shared platform icons and accessible labels are used. | Assertions | Pre-merge / S14; live / S12 |

### Scenario mapping

Test references are relative to `modules/gateway/tests/knowledge/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_capability_configuration.py::test_client_parity_and_effective_dependencies` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_capability_configuration.py::test_conflict_invalid_engine_and_source_scope` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_capability_configuration.py::test_disable_is_not_source_deletion` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_capability_configuration.py::test_product_switch_and_legacy_compatibility` | planned |

**Execution:** `python3 -m pytest modules/gateway/tests/knowledge/test_capability_configuration.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S14 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
