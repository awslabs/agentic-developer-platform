## The problem in plain terms

Context image builds can auto-deploy each Door change, and current build filters miss some packaged dependencies. Merged stories alone cannot prove a compatible, working Product experience.

**The fix in one line:** Deliver one compatible grouped release, with bounded recovery and independently verified human/agent outcomes.

## Description

- **Delivery owner:** S12 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Deployed and live-verified.
- **In scope:** Early scoped promotion control, image/dependency/migration audit, exact release binding, grouped rollout, final live comparison and cleanup.
- **Out of scope:** Unrelated platform deployment refactors, disabling normal Gateway/frontend delivery, mandatory Neptune and new specialist assessments.
- **Dependencies:** https://github.com/aws-e/adp/issues/9797, https://github.com/aws-e/adp/issues/9798, https://github.com/aws-e/adp/issues/9799, https://github.com/aws-e/adp/issues/9800. Contributes EC-01, EC-02, EC-03, EC-04, EC-05, EC-06, EC-07, EC-08.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027, MOD-017 |
| Feature IDs | MOD-017-F001, MOD-017-F003, MOD-027-F001, MOD-027-F002, MOD-027-F003, MOD-027-F004 |

Catalog: `tests/regression/catalog.json` (existing families).

## Impact analysis

Automatic or unpinned promotion can deploy incomplete combinations and defeat the approved deployment budget. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `.github/workflows/agent-context-images-build.yml`, `.github/workflows/agent-context-deploy.yml`, `modules/agent-context/scripts/select-auto-deployment.py`, `codebuild/bs-agent-context-image.yml`.

1. Make the Context batch hold effective atomically with its own first merge/build trigger, before other affected merges/registration. Build/CI continue; held changes cannot promote through later unrelated builds. Release only the exact reviewed source/digests; preserve ingestion/DeepWiki promotion guards.

2. Audit build staging/filters for adp-common, pipeline, Door, workers and migrations. Rebuild every changed packaged dependency; explicitly order compatible schema/readers/writers. Migration-only image publication does not run migrations. Never qualify newest-tag selection as the intended release.

3. Record this preparation on the same S12 issue alongside S11's evaluator preparation; retain one final S12 node. Use existing deployment units and protected target authority, preferably one backend/worker rollout (maximum two). Gateway/frontend autos continue and tolerate disabled capabilities. Rollback preserves evidence/encryption and selects a recorded compatible artifact set.

4. Automatically produce S11's exact-source W3 report after rollout: installed journeys, comparison, denial, refresh/recovery, cleanup and zero new L5 assessments. Follow [evidence binding](https://github.com/aws-e/adp/blob/main/docs/delivery-flow/plans/adp-8149/evaluation-binding.md); merges alone cannot pass.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Promotion and build control | `modules/agent-context/scripts/product-context-release.py` | `.github/workflows/agent-context-images-build.yml`<br>`.github/workflows/agent-context-deploy.yml`<br>`modules/agent-context/scripts/select-auto-deployment.py`<br>`codebuild/bs-agent-context-image.yml` |
| Rollout and recovery |  | `docs/product-context/deployment-and-recovery.md`<br>`modules/agent-context/deploy.sh`<br>`modules/agent-context/manifests/migration-job.yaml` |
| Qualification | `modules/agent-context/tests/test_product_context_release.py` | `modules/agent-context/tests/unit/test_auto_deployment_selection.py`<br>`.github/workflows/product-context-evaluation.yml` (after S11)<br>`modules/agent-context/eval/product_context/cases.json` (after S11) |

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

**Execution:** `python3 -m pytest modules/agent-context/tests/test_product_context_release.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S12 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md

**Preparation:** PR #9807 merged; hold/build selection is effective. Final release/live acceptance remains open.
