# Engineering Insights reuse audit

Refreshed 2026-11-16 against `768d7adc6203c6e9228448114c12a72d3b73d0c4`.
Newer Product-owned credential visibility and source authority changes must be
preserved. The selected pipeline worker, optional root and Product Insights UI
remain as described below; unrelated criterion-producer updates do not deliver
this pipeline view. #9910 remains open without an implementation PR identified
by its issue reference.

The refreshed audit also confirmed two additional integration points:
`connector_grants.py` explicitly rejects managed GitLab, and the worker entry
point still requires an assigned per-job config. The native collection story
therefore covers grant/delegation/broker continuity, and the runtime story covers
automatic pickup. Both are required for the accepted user Refresh outcome.

The Product now has its native GitLab repository binding. This confirms source
registration, not current live collection consent or a reusable Jenkins fixture.
Those remain recorded prerequisites for operational readiness.

Read-only audit against `cd267735b2ab859b07ce8f9fe22960155e1e24e5` on
2026-11-14. Relevant Insights and connector code is unchanged from merged
[PR #9929](https://github.com/aws-e/adp/pull/9929). This inventory separates
implementation from live release acceptance; it does not change issue status.

The [focused POC #8887](https://github.com/aws-e/adp/issues/8887) and its delivery
flow are complete. They proved live Profile discovery for the selected
connectors. The later managed GitLab check proved the existing native connection
through deployed Go discovery to a saved Profile. Historical collection,
normalization acceptance and a served analytical view remain distinct work.

| Area | Verified code or issue evidence | Implication |
| --- | --- | --- |
| Upstream normalization | `modules/insights/poc/devlake/cmd/collector-worker/internal/worker/native_tasks.go` and `runtime.go` invoke upstream conversion for seven added providers | Reuse these implementations; old prose saying expanded collection is absent is stale |
| Managed GitLab authority | `modules/gateway/src/products/collection_jobs.py` still requires credential identity for non-GitHub collection; #9929 adds native managed-home discovery | Add a bounded collection bridge; do not demand another vault credential |
| Collection controls | Existing grants, leases/fences, immutable batches, checkpoints, IAM/TLS clients and recovery; current request limits are two providers, 30 days and five pages/source | Qualify and integrate; do not replace with a generic collector platform |
| Credential lifecycle | [#9910](https://github.com/aws-e/adp/issues/9910) remains open: secret removal can be scheduled before metadata deletion fails against retained Profile references | Reuse the defect and preserve historical references; qualify revocation and deterministic retries |
| Pipeline coverage | GitLab pipeline-detail conversion and ordinary selected Jenkins job collection are present | Do not infer GitLab MR/deployment coverage or complete DORA metrics |
| Publication | `results_publisher.py` implements immutable publication and a conditional visible pointer | Reuse this pattern; the pipeline Parquet publisher and served view are new integrations |
| Product UI | Existing `ProductInsights.tsx` serves business-context results and truthful unavailable metrics | Integrate a real qualified dataset; do not merely enable existing unavailable metric cards |
| Analytical storage | `docs/engineering-insights/architecture.md` section 3.1 selects private S3, curated Parquet and bounded DuckDB for the initial requirements/test path | Applying this pattern to pipeline history is a proposed first-release decision; Iceberg/Athena remains later scope |
| Auto deployment | `.github/workflows/gateway-deploy.yml` and `insights-deploy.yml` react to main-branch path changes; Insights defaults to infra/apply | Merge effects must be included in readiness and budget planning |

## Existing epic work to reconcile before publication

| Existing issue or PR | Observed disposition |
| --- | --- |
| #7296, #7297, #7301, #7302, #7304 | Issues open; corresponding implementation PRs #7306, #7307, #7308, #7309, #7305 are merged. Reconcile remaining acceptance against code |
| #7298 / PR #7314 | PR open; main already contains nullable Flow Project binding plus later Product integration. Do not rebuild it based on old issue text |
| #7303 / PR #7313 | PR open; overlaps lineage chips and bounded prompt projection. Preserve for the lineage follow-up |
| #7316 | Current verifier already checks the complete policy set, selectors/ports and approved destinations. Reassess acceptance before proposing another implementation |
| #7299 / #7300 | General engine export/emitter and distiller remain outstanding. Pipeline history does not claim to complete them |
| #8239 and #8274/#8275/#8294/#8276 | Implementation in merged #8366/#8378/#8383/#8429; live acceptance is separate |
| #8373, #8374, #8375 | Existing historical catalog provenance, durable registry ingestion and runtime publication/deployment work. Import only genuinely necessary dependencies |
| #9809 / #9830 | Merged collection/replay acceptance integration; explicit remaining lineage unavailability. Neither proves the wider lineage release |

Preserve the native hierarchy, stable acceptance/scenario IDs and the existing
epic's design-gate history. The proposed first-release subset must not silently
approve that gate, close wider stories or replace their requirements. The
subsequent backlog review determines which existing issues can be reused and
which small new issues are needed.

No tests or deployments were run as part of this read-only code audit. Private
live evidence and environment configuration are deliberately excluded from
public planning artifacts.
