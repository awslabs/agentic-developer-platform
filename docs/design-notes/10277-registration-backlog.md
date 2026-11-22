# Registration implementation backlog

Implements the [approved design](10277-existing-cluster-registration.md) for
[#10277](https://github.com/aws-e/adp/issues/10277). PranavSharma1000 coordinates;
the implementation assignee owns integration and review fixes through merge.
Design approval does not grant cloud access, approve a GitHub PR or prove deployment.

| Task | Concrete changes | Acceptance |
| --- | --- | --- |
| T1 — public API and existing Gateway session | Add typed registration schemas/route to Superplane and Gateway allowlist; existing organization auth and target-policy projection. Add a secret-safe bearer adapter to existing Product list/connection/session endpoints. Resolve and pin Base project. No new credential endpoint or tenant bridge. | AC-01,02,04,06 |
| T2 — atomic registration and access | Account/cluster/workspace reference rows, Product target metadata, creator-admin initializer and audit in one transaction; additive request-receipt migration; canonical locks, replay and conflicts. No fake human-owned provider connection or manual credential-registry prerequisite. | AC-01,03,07 |
| T3 — target readiness and execution handoff | Add non-mutating readiness/shared target resolver beside existing workload admission. Integrate #10276's external-target consumer, worker Product authority, execution-context probe and reusable installation-authorized profile. No per-workspace manual activation. If support is absent, fail specifically before canonical writes. | AC-01,04,05 |
| T4 — external ownership and existing readers | Recognize registered target in read/workload paths; protect external infrastructure at lifecycle/reconcile/canonical/cleanup boundaries. Workload effects remain authorized, operation-owned and separately recorded. No broad status-as-ownership shortcut. | AC-05,07 |
| T5 — CLI and checks | Extend existing cluster parser/dispatch/manifest/download/help. Product/connection/project/namespace fields, receipt recovery, JSON/dry-run/yes. Implement the full real-route/PostgreSQL/CLI acceptance matrix and execute it in existing CI. | AC-01–07 / SCN-01–05 |

Implementation paths are under `modules/domain-apps/superplane/`, except shared
Gateway ownership below. These names guide the edits; behavior defines the boundary.

- API: `src/superplane-api/app/routers/onboarding.py`, `schemas/`,
  `endpoint_inventory.py`, `services/workspace_access.py`, account/cluster/workspace
  models, new registration service and receipt model/migration.
- Credentials: new small API adapter; existing Gateway
  `src/auth/product_aws_routes.py`, `product_aws_authority.py`,
  `internal/assume_role_routes.py`, Product metadata/listing and
  `domain_proxy/superplane.py`. Preserve endpoint authorization/version checks.
- Target consumers: `services/controller_deployments.py`, `deployment_operations.py`,
  selected proxy/kubeconfig path, `executor/superplane_executor/workspace.py`,
  `provider.py` and existing Product worker/run credential delivery. Do not
  synthesize `ProjectRun`, leases, profiles or a managed role to pass a check.
- Protection: `services/workspace_reconciler.py`, lifecycle admission/retirement,
  `workspace_bootstrap/superplane_bootstrap/canonical.py`, installation/default
  record writers and cleanup loaders. Preserve externally owned resources.
- CLI: domain `cli/adp-superplane-lifecycle.py` plus Gateway's existing
  `cli/adp-superplane.py`, command manifest, documentation and distribution tests.

T1/T2/T4 can be implemented with agreed fixtures. T3 must compose with the real
#10276 consumer before readiness is enabled in an installation. This is an internal
code dependency, not another user registration/activation step. Do not expose the
writer before external-aware consumers/migration and readiness checks are present.

## Verification

Extend existing Product session, Superplane permission/workspace-access, lifecycle,
CLI dispatch and PostgreSQL suites. Add registration route and PostgreSQL cases
beside the current onboarding tests. Required assertions are AC-01–07 in the design;
retain all IDs and add evidence for SCN-01–05. Test membership changes during session
delivery, Base-project changes between retries, missing/reserved namespaces, explicit region overriding session
default, no plaintext sessions, and real creator-admin permission expansion.

For readiness, a stubbed helper returning true is insufficient: compose actual
registration→target resolver→existing workload admission, mocking AWS/Kubernetes
and runtime transport only. Missing executor/profile/credential support must fail.
Registration makes no paid allocation; later live GPU/inference acceptance belongs
to the coordinated runtime rollout, not this documentation PR.

Run existing domain/Gateway CI gates for affected code; PostgreSQL concurrency
checks must execute rather than skip. After implementation, hand source revisions,
AC evidence and exact installation/access prerequisites to the coordinator.
No image build, rollout, DB write or paid test is performed by this design change.

## Design validation

Source facts and the 23 executed existing Product-session tests are recorded in
the design. The existing audit script checks historical source inventory/migrations,
current document links and JSON examples; it does not prove a working registration
endpoint. Public-doc/whitespace checks are required before publication.
