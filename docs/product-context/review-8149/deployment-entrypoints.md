# Build and deployment entrypoint audit

Source: `922a8fcbc6c7a880e27a2655aba5a13c98274722`. These are the build,
packaging and deployment paths needed by the Product Context stories. They
identify what must be included in the grouped release. This is source review,
not evidence that a live installation is running these artifacts.

| Component / entry chain | Build, publication and deployment behavior | Design consequence |
|---|---|---|
| `.github/workflows/agent-context-images-build.yml` → `modules/agent-context/scripts/select-build-images.py` → `codebuild/bs-agent-context-image.yml` | Main path-filtered builds and manual image selection; exact source supplied to CodeBuild; staging copies out-of-context dependencies. | Rebuild changed packaged libraries, not only Dockerfile paths. Document-only changes are excluded. |
| `modules/agent-context/images/context-mcp/Dockerfile` | Installs `adp-common`, copies `door/` and `personal_context/`. | S1/S3 readers belong in copied `door/` tree; the earlier proposed `agent_context/understanding/` was not packaged. |
| `modules/agent-context/images/ingestion/Dockerfile` | Copies ingestion scripts, pipeline, personal_context and Alembic; currently no `adp-common` installation. | S9 must add shared-contract installation and matching build-selector edge if it imports the new contract. Staging alone does not install it. |
| `modules/agent-context/images/{deepwiki,codegraph-context,litellm-proxy}/` | Separate existing optional image contexts, included in build selection as appropriate. | Do not install/rebuild every optional engine just to enable understanding. Preserve their existing callers. |
| `.github/workflows/agent-context-deploy.yml` → `select-auto-deployment.py` → `modules/agent-context/deploy.sh` | Build-completion trigger plus guarded manual dispatch. Existing deployment policy holds automatic full promotion; targeted ingestion/DeepWiki promotion has separate controls. | Keep the hold, select exact reviewed artifacts and preserve narrow promotion guards. CI success alone is not installed readback. |
| `modules/agent-context/manifests/migration-job.yaml` and `alembic/` | Ingestion image carries migrations; explicit migration Job runs them. | Image publication alone does not migrate. Apply additive schema before enabling new writers; retain nonempty history on rollback. |
| `modules/agent-context/manifests/` and deployment manifest helpers | Door/search/optional engines, refresh CronJobs, worker/scaled-job and shared config/RBAC. | S9 changes actual `queue-refresh.py`/SQS path, not the legacy default refresh script. S12 verifies selected worker and service images. |
| `.github/workflows/gateway-deploy.yml`, `modules/gateway/Dockerfile`, `codebuild/` Gateway definitions | Existing main/dispatch Gateway release and packaged backend/CLI behavior; Gateway migrations use its separate database. | Preserve normal autos; new routes tolerate disabled Context until its schema/readers are installed. |
| `.github/workflows/run-gateway-migrations.yml` and Gateway Alembic | Separate migration entrypoint; parallel migration branches exist. | Check affected migration heads and follow `down_revision`, including merge revisions. No proposed duplicate Product identity tables. |
| `.github/workflows/gateway-frontend-deploy.yml` and frontend `package.json` | Main frontend path trigger and manual dispatch; `build` is `tsc && vite build`; `test` is Vitest. | UI can deploy normally with unavailable states. A server-unit test cannot establish browser/keyboard behavior. |
| `modules/gateway/cli/` and command manifest | Existing Knowledge command and command/help discovery, distributed through existing Gateway CLI surface. | S14/S15/S16 add thin verbs and discovery, not a second CLI release service. |
| `.github/workflows/agent-worker-image.yml` → `modules/agent-factory/agent-worker-image/Dockerfile` | Packages Python host, task agents and Codex harness through multi-stage builds. | S16 modifies existing artifact consumers; S12 must bind this artifact as well as Context/Gateway, not assume a Door rollout updates tasks. |
| `.github/workflows/webhook-ingress-deploy.yml`, `modules/agent-factory/webhook-ingress/scripts/deploy-webhook-ingress.sh` | Existing agent runtime/webhook deployment entrypoint. | No webhook/dispatch redesign. Only relevant artifact promotion when task-consumer changes are packaged. |
| `modules/tools/facade/`, `modules/harness/` | Existing tool descriptor/mediation paths and packaging. | New tool schemas must reach actual discovery/call paths. Do not add another read/write authority service. |
| `modules/L5-services/` and its workflows/manifests | Native result execution/publication owners. | Read existing results through supported APIs; no assessment/provider rollout or peer DB access. |
| `.github/workflows/product-context-evaluation.yml` → `modules/agent-context/scripts/product-context-ci.py` → `eval/product_context/runner.py` | Qualified `qualify` mode exists; `integration/live` intentionally lack complete fixture cleanup. | S11 extends lifecycle/evidence producer; feature owners supply selectors; S12 supplies live comparison. Existing 32/48/52 runtime manifest is not altered by this design PR. |
| `.github/workflows/{agent-context-ci,gateway-ci,codex-harness-tests,adp-ci}.yml` and component test helpers | Pre-submit checks, not live qualification. | Run focused tests in each changed component, then wave integration. No fabricated passing selectors. |

## Verified dependency edges and gaps

`select-build-images.py` currently maps Door/common to context-mcp,
pipeline/migrations to ingestion, personal_context to both, and security/shared
inputs to their declared consumers. Do not claim a current common→ingestion
staleness defect: ingestion does not yet install that package. The new dependency
needs **both** install and selector changes in S9, with an actual packaged-import
test. S12 rechecks the final closure and records the selected source/digests.

The proposed S1 metadata mutations use Gateway's existing
`get_agent_context_db`, while Door queries use the Context pool. This fits the
existing boundary; it does not require another server package copied into every
image. Shared wire types are the only new library import required in workers.

Static source review does not establish remote image contents, current AWS IAM
grants, deployed image/schema versions or provider exports. S12 verifies the
selected release's installed behavior under protected target authority, including
any changed packaging dependency. No repository-wide inventory is required.
