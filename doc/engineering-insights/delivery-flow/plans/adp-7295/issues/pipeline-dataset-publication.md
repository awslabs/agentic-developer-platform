## The problem in plain terms

Collected pipeline records cannot yet become a stable dataset that Product Insights can read and trace back to its sources.

**The fix in one line:** Automatically publish a versioned pipeline dataset from completed, authorized collection evidence.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner.
- **Completion boundary:** Merged and deployed publisher wired to successful collection, with live publication readback; W2 evaluation independently accepts it.
- **Depends on:** W1 accepted collection. Supplies the pipeline schema/manifest to pipeline-history-api.
- **Scope:** Pipeline projection and immutable Parquet publication. Keep existing business-context results and the upstream DevLake model intact.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; owning module `modules/insights`, pending catalog mapping |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Publication must not expose foreign records, silently lose source revisions or claim complete coverage for a failed/capped refresh. Retain source ownership and current evidence authorization. Limit input to existing sealed-batch row/byte bounds; reject overflow. One pipeline dataset format, no new catalog platform.

## Design

**Reuse:** At 768d7adc6203c6e9228448114c12a72d3b73d0c4, the Go worker captures upstream `CICDPipeline` rows in sealed batches; `internal/collection/export.go` provides bounded source-owned export. `modules/insights/poc/devlake/results_publisher.py` demonstrates immutable objects and conditional pointer recovery. Its business-context cost/fact rules are not the pipeline schema.

**Planned files:** proposed `modules/insights/pipelines/publisher.py`, `schemas/pipeline-history-v1.json`, pipeline publisher tests and dataset stage of `scripts/verify_pipeline_release.py`; bounded Go batch export adapter only where current exports omit required native pipeline fields. Update the owning Insights deploy/package wiring as needed.

Consume only completed, digest-verified, currently authorized sealed batches. Extend the existing export path to carry actual upstream pipeline fields and source provenance; never remap to a replacement generic Fact model. Deduplicate by cell/tenant/Project/provider/connection/scope/native ID and source revision; newest accepted source generation wins regardless of arrival order.

Persist immutable Parquet plus manifest under a server-resolved tenant/Project pipeline prefix. Manifest pins exact input batches/digests, source selections/generations, schema/mapping revision, window, observed time, row count, objects and checksums. Scope, role and storage destination come from protected registration, not an uploader's path. Publish only after all objects read back and current publication authority passes; advance one conditional pointer. Retry recognizes the same content; a late/old publication cannot replace newer visible data.

Wire success → export → publish into the optional runtime, including retry after worker/process loss. A user Refresh must not need a second manual publication command. Keep the last good dataset on failed refresh; expose its age and failure reason through the read contract. A complete zero-row window is a valid dataset; incomplete traversal is not. Preserve the existing business-context prefix/schema and receipts.

**Prerequisites:** W1 exact source/batch contract and accepted runtime. Private storage and publication authority are checked at W2 readiness; missing authority blocks deployment, not pure mapping tests.

## Deployment

Insights-owned code under `modules/insights` can trigger `.github/workflows/insights-deploy.yml` on merge; its default is infra/apply. W2 readiness covers that effect. Extend/reuse one optional Insights runtime for publication/query and its owning deploy entry point; do not introduce a deployment per dataset. Operator owns pinned-image rollout and a restart reconciliation check. Retain immutable history; no native-source deletion or shared-data cleanup.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: the accepted GitLab/Jenkins job; When: completion invokes the real export/publication path | Actual normalized pipeline fields and native provenance appear in Parquet; manifest row count and independent source oracle match | Source/batch/manifest/dataset comparison | Integration and live / delivery owner |
| AC-02 | Given: known old/new batches; When: identical input is replayed and an older revision arrives after the newer one | Stable logical row count; newer source state and pointer cannot regress | Pinned fixture rows and pointer/generation assertions | Pre-merge / delivery owner |
| AC-03 | Given: publication in progress; When: interruption occurs before pointer update or after update before acknowledgment, then restart | Prior dataset remains readable or exact new dataset recovered; no visible half-publication | Fault injection and object/pointer readback | Integration plus live restart / delivery owner |
| AC-04 | Given: foreign/corrupt/revoked/capped input and a separate complete empty fixture; When: publication is attempted | Reject before advancing pointer; zero-row complete input remains valid | Negative ingestion tests and storage write count | Pre-merge / delivery owner |
| AC-05 | Given: existing business-context data; When: pipeline publication completes and the existing view is read | Existing schema, prefix and result totals unchanged | Existing Insights result regression suites | Pre-merge / delivery owner |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: completed owned pair; When: real publication callback runs; Then: independently expected fields/count/provenance appear; Controls: fixed window and immutable source oracle | automatic-integration | modules/insights/tests/test_pipeline_publication.py::test_completed_batch_publication | planned |
| SCN-02 | AC-02, AC-03 | Given: known source generations; When: reverse-order replay/crash occurs; Then: no regression/partial visibility; Controls: fixed revisions and pointer write barriers | automatic-integration | modules/insights/tests/test_pipeline_publication.py::test_replay_and_pointer_recovery | planned |
| SCN-03 | AC-04, AC-05 | Given: foreign/corrupt/empty inputs and existing business dataset; When: publish attempts run; Then: specified denial/empty result and unchanged legacy data; Controls: separate prefixes and immutable expected rows | automatic-integration | modules/insights/tests/test_pipeline_publication.py::test_rejected_inputs_and_legacy_compatibility | planned |
| SCN-04 | AC-01, AC-03 | Given: accepted live batch; When: publication and pointer-boundary restart run; Then: source rows reconcile and no partial visibility; Controls: fixed window, independent readback | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_dataset_publication | planned |

**Execution:** Extend the proposed `verify_pipeline_release.py --stage dataset --config PRIVATE_CONFIG --output PRIVATE_DIR` with publication checks; [#10160](https://github.com/aws-e/adp/issues/10160) completes the W2 checks. Implement exact test selectors in the owning CI. No invented live pass.
**Finding closure owner:** delivery owner; report each AC, tested source revision and remaining handoff.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
