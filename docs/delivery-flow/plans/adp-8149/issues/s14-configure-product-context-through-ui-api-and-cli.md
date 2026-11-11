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

**Size: Medium** — one configuration history relation, existing Setup forms and thin client adapters; no engine-management service.

## Impact analysis

Configuration drift or copied source credentials would break execution and Product isolation. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/src/knowledge/product_source_routes.py`, `modules/gateway/src/knowledge/product_storage_routes.py`, `modules/gateway/frontend/src/components/knowledge/ProductSourcesPanel.tsx`.

GET/PUT /agent-context/products/{product_id}/configuration stores schema_version=1, expected_revision on writes, selected Profile bindings or registered Context assets, capabilities, supported engine versions, refresh and existing resource ceilings. Return requested/effective settings, dependency reasons, availability and revision, separately from execution progress. Unknown engines/sources are 422/denied; stale revision is 409. Impact implies structure. Disable updates configuration, never deletes imports.

Use one Context configuration history relation and existing owner/platform-admin management authority; membership alone cannot write. Agent configuration/configure descriptors use the existing mediated path with distinct explicit write delegation, never require_read_admission. Same service serves API/CLI/tool clients; CLI configuration show/set has JSON output and nonzero errors. No new credential store or auto-installation.

Setup stays inside the existing Product Knowledge route with shared forms/icons and source/storage panels; preserve personal /knowledge. Show loading, saved, conflict, unavailable and partial states; cancel stale Product requests. Own real frontend keyboard/switch tests plus backend/client parity. S9 separately consumes configuration revisions.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s14`; behavior, not paths, bounds implementation.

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

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/gateway/tests/knowledge/test_capability_configuration.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S14 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
