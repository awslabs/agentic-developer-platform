## The problem in plain terms

Context image builds can auto-deploy each Door change, and current build filters miss some packaged dependencies. Merged stories alone cannot prove a compatible, working Product experience.

**The fix in one line:** Deliver one compatible grouped release, with bounded recovery and independently verified human/agent outcomes.

## Description

- **Delivery owner:** S12 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Deployed and live-verified.
- **In scope:** Early scoped promotion control, image/dependency/migration audit, exact release binding, grouped rollout, final live comparison and cleanup.
- **Out of scope:** Unrelated platform deployment refactors, disabling normal Gateway/frontend delivery, mandatory Neptune and new specialist assessments.
- **Dependencies:** https://github.com/aws-e/adp/issues/9797, https://github.com/aws-e/adp/issues/9798, https://github.com/aws-e/adp/issues/9799, https://github.com/aws-e/adp/issues/9800. Also depends on S16 https://github.com/aws-e/adp/issues/9832. Contributes EC-01, EC-02, EC-03, EC-04, EC-05, EC-06, EC-07, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F001, MOD-017-F003, MOD-027-F001, MOD-027-F002, MOD-027-F003, MOD-027-F004 |

Catalog: `tests/regression/catalog.json` (existing families).

**Size: Medium** — remaining exact-release integration and final proof; hold and focused release-path analysis already supplied.

## Impact analysis

Automatic or unpinned promotion can deploy incomplete combinations and defeat the approved deployment budget. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `.github/workflows/agent-context-images-build.yml`, `.github/workflows/agent-context-deploy.yml`, `modules/agent-context/scripts/select-auto-deployment.py`, `codebuild/bs-agent-context-image.yml`.

The automatic Context hold/build-selection preparation is merged; revalidate it, do not reinstall it. The review documents relevant Context, Gateway/frontend and task-runtime build/deployment paths. Bind the actual release artifacts and verify changes affecting their packaging or migrations. No repository-wide inventory is required.

Pin Gateway/Door/ingestion/task-runtime/CLI/frontend source/digests and both schema heads; new shared ingestion imports require packaging/build coverage. Apply additive migrations before enabling writers. Existing Gateway/frontend autos continue with disabled-capability compatibility. One grouped backend/worker activation preferred, at most two including recovery; no newest-tag acceptance. Preserve ingestion/DeepWiki targeted promotion guards and private target/deletion authority.

After S15/S16 and wave integration, run direct/current/enhanced comparison and actual installed UI/Chat/CLI/MCP/task journeys, graph disabled/optional failure, denial, refresh and prior L5 reuse (assessment delta zero). S11 supplies evidence plumbing; S12 owns final selectors, installed readback and independent cleanup. Rehearse rollback in isolated fixtures; retain evidence, tombstones and encryption state. No additional human wave gate and no unrelated platform updates.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s12`; behavior, not paths, bounds implementation.

## Deployment

Completion is deployed and live-verified; S12 delivery/integration owner fixes in-scope qualification failures. Early preparation alone does not close the issue. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Test the hold-installing merge/build itself, then Door-only, mixed-image, migration-only and later unrelated candidates. | Automatic candidates carrying held changes do not promote; CI/builds continue; normal Gateway/frontend delivery is preserved; exact approved release and recovery paths are tested. | Assertions | Pre-merge/live; S12 |
| AC-02 | Given scoped fixture, when: Assemble a candidate after common-library/pipeline/migration changes and perform compatible grouped promotion using private target configuration. | All packaged dependencies are rebuilt, required migrations precede enabling writers, exact component digests/source revisions match the receipt, and backend/worker rollout count is at most two. | Assertions | Pre-merge controls; live / S12 |
| AC-03 | Given scoped fixture, when: Run qualified W3 UI/Chat/CLI/MCP journeys using owned two-Product/source fixtures and one existing real L5 result. | All required contracts and independent denial/reuse assertions pass on installed behavior; no new L5 assessment occurs; comparison reports actual outcomes and usage. | Assertions | Pre-merge controls; live / S12 |
| AC-04 | Given scoped fixture, when: Rehearse destructive rollback/replay in isolated fixtures; count every live activation including recovery toward two; inject cleanup failure. | Recovery preserves a compatible state/evidence; no three-activation live campaign is planned. Only owned fixtures are cleaned; cleanup failure remains incomplete. | Assertions | Pre-merge controls; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_release.py::test_batch_hold_and_later_builds` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_release.py::test_dependency_coverage_and_exact_release` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-e2e | `test_product_context_release.py::test_installed_product_journeys` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_context_release.py::test_recovery_and_owned_cleanup` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/test_product_context_release.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S12 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

**Preparation:** PR #9807 merged; hold/build selection is effective. Final release/live acceptance remains open.

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
