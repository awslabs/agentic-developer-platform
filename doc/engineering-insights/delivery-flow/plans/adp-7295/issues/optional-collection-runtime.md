## The problem in plain terms

A refresh request can create a collection job, but someone still has to prepare and launch its worker. That would leave a user-facing refresh waiting indefinitely.

**The fix in one line:** Let the optional Insights runtime pick up admitted work, collect the selected sources and report completion without manual per-job launch.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner; deployment operator handles protected runtime configuration.
- **Completion boundary:** Deployed and live-verified two-source collection after W1 readiness; independent W1 evaluation follows.
- **Depends on:** [#10157](https://github.com/aws-e/adp/issues/10157) for source authority. Credential defect #9910 may proceed independently.
- **Scope:** Small on-demand pickup/launch integration, optional runtime wiring and collection-stage checks. No scheduler, new queue service, campaign engine or provider expansion.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; owning module is `modules/insights`, retained pending catalog mapping |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Keep one active job/cell, two providers, ≤30-day cutoff, ≤5 pages/source and the existing 30-minute job deadline/lease fencing. Idle pickup performs no provider collection. No credential is returned to the worker. Reuse the existing PostgreSQL instance with IAM/TLS and cell isolation.

## Design

**Starting point:** `modules/insights/poc/devlake/cmd/collector-worker/main.go` requires a per-job private config. Existing worker `runtime.go` invokes actual upstream converters. Gateway `src/products/collection_jobs.py` already owns claim/renew/finish and replay. The optional root is `modules/insights/poc/devlake/infra/main.tf`; none of this is an automatic refresh dispatcher yet (baseline 768d7adc6203c6e9228448114c12a72d3b73d0c4).

**Planned files:** the worker entry point and gateway client, a small pickup adapter under the same worker (proposed), narrowly scoped Gateway collection-job pickup endpoint if needed, the existing optional infra/deploy wiring, and new collection-stage checks in proposed `modules/insights/scripts/verify_pipeline_release.py`. Integrate shared Gateway files after managed-gitlab-collection.

Choose the smallest cell-bound pickup implementation using stored job IDs and existing leases. Authenticate the renewable workload identity and derive its assigned cell/consumer server-side. Pickup may return only admitted jobs for that assignment; the subsequent claim revalidates authority. Accept no arbitrary tenant, DB target, role or provider URL. Preserve single-job CLI compatibility. Pickup must recover a lost launch or completion response using stored operations/receipts, with bounded polling and no duplicate committed batch.

Keep `FEATURE_DEVLAKE_CONNECTORS_ENABLED`, `DEVLAKE_COLLECTION_ENABLED` and module admission effective at admission, pickup and execution. Disabled installation creates no collector workload; enabled infra remains separately owned. Reuse native broker egress and verified CA roots. Durable callback reachability must survive pod replacement. Import retained IAM/state before a fresh plan; never replay POC bootstrap creates.

Implement the collection verification command as `python3 modules/insights/scripts/verify_pipeline_release.py --stage collection --config PRIVATE_CONFIG --output PRIVATE_DIR` (proposed). Private config supplies owned sources/runtime and a fixed window. Record revisions, expected/observed rows, job/batch IDs and cleanup; exit 0 only when all required checks pass.

**Prerequisites:** current selected GitLab binding exists; its fresh grant/native login, an accessible Jenkins job, cell/DB configuration and protected deployment authority require W1 readiness. Operator names the missing prerequisite and continues independent code work. No assumption that deleted POC fixtures still exist.

## Deployment

W1 operator uses the existing optional root/pipelines with pinned images and private config; verifies account, imported state, fresh plans and callbacks, and inventories retained resources. Readiness covers automatic Gateway rollouts. Apply accepted optional resources only; retain native/shared data and roll back digest/config if acceptance fails.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: the accepted live GitLab/Jenkins pair and current grants; When: the member POSTs one collection job | Runtime picks it up without per-job shell work; terminal success and sealed source/domain records reconcile with independent provider reads | Source oracle, job receipt, image revision and normalized record comparison | Live / delivery owner |
| AC-02 | Given: a committed batch without completion acknowledgment; When: the worker is killed and restarts | Existing sealed batch/receipt recovered; no duplicate normalized record or second successful logical run | Fault/restart transcript and independent identity/count query | Integration plus live restart / delivery owner |
| AC-03 | Given: prior context; When: feature disable or grant revocation precedes pickup/read/renew | No unauthorized work/source payload/checkpoint; outcome is explicit and retry bounded | Flag/grant denial checks and job readback | Integration and live / delivery owner |
| AC-04 | Given: registered cell identity; When: the pod is replaced and fresh own/foreign DB connections are attempted | IAM/TLS connection works; callback still reachable; foreign identity denied; no password fallback | Runtime and DB identity checks without secret output | Live / operator |
| AC-05 | Given: capped or genuinely empty source fixtures; When: collection traverses the fixed window | Incomplete traversal fails without checkpoint advancement; genuinely empty complete window is distinguishable | Fixed provider fixtures and checkpoint readback | Pre-merge / delivery owner |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01, AC-04 | Given: owned live pair and registered runtime; When: HTTP refresh then pod replacement; Then: independently matching rows and renewable IAM access; Controls: fixed window, bounded deadline, retained runtime inventory | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_collection | planned |
| SCN-02 | AC-02 | Given: committed batch with dropped acknowledgment; When: worker restarts; Then: same logical batch/count; Controls: fault barrier and fixed native fixtures | automatic-integration | internal/worker/recovery_test.go::TestPickupRecoversAcknowledgmentLoss | planned |
| SCN-03 | AC-03, AC-05 | Given: disabled/revoked or capped source; When: pickup/collection executes; Then: denied/incomplete, never false success; Controls: fixed clock, request counter, isolated cells | automatic-integration | internal/worker/pickup_test.go::TestRevokedAndCappedCollection | planned |
| SCN-04 | AC-02, AC-03 | Given: accepted live cell; When: acknowledgment loss/restart and grant/flag denial run; Then: stable batch/count and zero unauthorized reads; Controls: owned context, fault barrier, deadline | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_collection_recovery_and_denial | planned |

Use owning Go/Gateway and Terraform checks. Live SCN-04 covers the existing restart/denial requirements. Go selectors are relative to `modules/insights/poc/devlake/cmd/collector-worker/`. Required not-run checks remain incomplete.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
