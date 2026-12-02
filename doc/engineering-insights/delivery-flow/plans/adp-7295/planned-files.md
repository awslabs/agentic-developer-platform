# Planned implementation files and integration ownership

Paths are scoped guidance. A necessary adjacent fix within a story's behavior is
allowed; unrelated refactors and wholesale POC moves are excluded. All listed
implementation changes belong to `aws-e/adp`. New paths are marked **proposed**.
Baseline: `768d7adc6203c6e9228448114c12a72d3b73d0c4`.

| Story | Existing files/interfaces to reuse or change | Proposed additions | Shared-file integration |
|---|---|---|---|
| #9910 credential removal | `modules/gateway/src/auth/vault_service.py`, vault routes/models, `src/products/verification_operations.py`; `tests/auth/test_vault_routes.py` and PostgreSQL authority tests | Small lifecycle test/migration only if required by retained metadata | Keep new Product-owned credential visibility from current main; no rewrite of the connection broker |
| Native GitLab collection | `modules/gateway/src/products/connector_grants.py`, `collection_jobs.py`, `source_routes.py`; `src/gitlab/managed_source.py`; internal connector context/source/work authority; matching Product tests | Minimal typed native delegation support/migration if existing model cannot represent it | Own the source identity/authority contract; runtime pickup integrates afterward |
| Automatic pickup/runtime | Collector `main.go`, `internal/worker/gateway.go`, `runtime.go`; optional `modules/insights/poc/devlake/infra/main.tf` and deploy helpers; owning image/CI workflow | Cell-bound pickup adapter and narrow Gateway pickup route; `modules/insights/scripts/verify_pipeline_release.py` collection stage | Reuse existing leases/receipts. Serialize shared collection route edits after native bridge |
| Pipeline publication | `internal/collection/export.go` and sealed-batch types; publication primitives/patterns in `poc/devlake/results_publisher.py`; Insights deployment/package wiring | `modules/insights/pipelines/publisher.py`, pipeline schema under `modules/insights/schemas/`, publication tests; verification dataset stage | Own schema, source envelope and manifest version before reader integration; preserve business-context publication |
| Pipeline read API | `modules/gateway/src/insights_results/routes.py` authorization patterns and router registration; Insights result/service/deploy conventions | `modules/insights/pipelines/reader.py`, optional query-service entry point, thin Gateway route sibling, query/preparation contracts/tests | Deploy compatible reader after publisher schema. Queries execute in bounded Insights workers |
| Product view | `modules/gateway/frontend/src/pages/products/ProductInsights.tsx`, `src/services/engineeringInsights.ts`, relevant Product client helpers, existing component/service tests | Focused pipeline browser case and client types derived from the backend schema | Consume W2 contract without inventing fields; abort/clear state on scope changes |
| Release qualification | Story-delivered verification command and browser checks; `doc/engineering-insights/` | Product stage, private report schema/fixture helpers as necessary, sanitized operating handoff | One integration owner reconciles revisions and in-scope defects; no new campaign framework |

## Deployment surfaces

- Gateway and frontend changes: existing `.github/workflows/gateway-deploy.yml`
  main-branch path triggers.
- Non-POC Insights changes: existing `.github/workflows/insights-deploy.yml`
  path trigger, currently defaulting to infra/apply. Service-image rollout uses
  the owning module's supported entry point and exact reviewed digest.
- Collector code/image: reuse existing DevLake build tooling and optional root;
  automatic Gateway/Insights rollout does not imply the collector image changed.
  The runtime story owns the explicit compatible image handoff.
- Source state, private receipts and IAM handoffs: protected operator
  configuration; never public plan files. Do not change IAM from this authoring
  task or replay saved bootstrap creates.

Do not disable shared deployment triggers or schedule extra manual deployments
for each story. Reuse automatic rollout evidence, retain one accepted optional
runtime and perform one final integrated release qualification.
