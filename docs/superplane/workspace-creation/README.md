# Workspace creation and registration

**The deliverable is one registered workspace with a successful provisioning operation and a fresh Healthy controller heartbeat. An ACTIVE EKS cluster alone does not satisfy it.** The target for a workspace using an existing, healthy cluster is **10 minutes**. That target has not been demonstrated by the measured existing-cluster attempt.

This runbook describes the maintained implementation at commit [`be5dd285f34be5384a5eba52c0d42f4cab848f17`](https://github.com/aws-e/adp/commit/be5dd285f34be5384a5eba52c0d42f4cab848f17). It distinguishes normal creation from recovery of an already-owned cluster. The recovery snapshot below is dated **2026-11-14 19:57 UTC**; the [measured stage timings](#measured-stage-timings) were refreshed from the authenticated API at **20:27:15 UTC**. Neither is a live status feed.

## What should run automatically

The UI at **Superplane → Create workspace** (`/superplane`) and the `adp superplane onboarding` CLI use the same governed service. They submit an operation; the API outbox, native producer, KEDA launcher and paid lifecycle worker execute it. Operators should not install individual objects or reproduce the bootstrap checks with private scripts.

The current product is a **review-and-submit flow with separately admitted lifecycle phases**, not a fully unattended single-click transaction. A managed creation can stop at a saved infrastructure plan and later at a bootstrap proposal. Each continuation requires the exact server-recorded approval. The worker automates the steps within an admitted phase; it does not create its own approval. Existing authorization should be carried through the supported native path, without repeatedly asking for generic permission.

| Entry | Maintained implementation | Result |
|---|---|---|
| UI request and progress | `ui/OnboardingView.tsx`, `CreateWorkspaceFlow.tsx`, `LifecycleProposalPanel.tsx`, `WorkspaceDetails.tsx` | Review, stable request identity, submit, and follow the original workspace. |
| CLI | `modules/gateway/cli/adp-superplane-onboarding.py` | `plan`, `create`, `adopt`, lifecycle continuation, operation observation, readiness. |
| Public API | Gateway prefix `/api/superplane/v1`; domain `app/routers/onboarding.py` and `workspaces.py` | Authenticate the original organization/principal, validate placement and approval, admit the operation. |
| Dispatch | `app/adapters/operation_dispatch.py`; `installation/lifecycle_worker.py`; `executor/deploy/paid-worker.yaml` | Publish admitted work and start the qualified `superplane-paid-worker` image. |
| Provider phase | `workspace_provisioning/runtime.py::run_lifecycle` | Prepare a managed plan or discover adoption, apply an approved plan when required, then invoke bootstrap. |
| Bootstrap | `workspace_provisioning/bootstrap_runtime.py::bootstrap` → `superplane_bootstrap/workspace.py::bootstrap_workspace` | Compose real authority, run the gate sequence, journal effects, and register or recover the interlock on failure. |

Paths without a repository prefix in this document are under `modules/domain-apps/superplane/`; `app/` is under `src/superplane-api/`.

## Before admitting execution

1. Verify the selected ADP deployment and original authenticated organization/subject. Verify the target AWS account and region through the configured provider; a successful devbox AWS login is not an ADP login or a worker binding.
2. Read capabilities and the exact placement. For a **new** workspace, choose managed infrastructure or adoption of an eligible existing cluster. For an **existing** workspace, follow its recorded operation and cluster ownership; do not submit a second creation to escape recovery.
3. Require compatible installed API, Gateway, worker and controller releases, the migration for bootstrap telemetry, and working provider/read credentials. Check the **actual serving image digests and source**, not only PR merge or image-build success.
4. Validate the current plan, native approval, allocation, provider authority, admission capacity and worker dispatch state. Preserve the configured cost limits. Report one concrete failed check if admission is unavailable.
5. Check time remaining before starting. Native execution, provider credentials and any observations must cover the intended work and cleanup. Every new role session in `credentials.assume_session()` requests **900 seconds**; it refuses when the authority deadline cannot contain that session. A ten-minute execution target does not mean a ten-minute credential lifetime is sufficient.

These are installation/admission prerequisites. If they fail, report **blocked before bootstrap**. Do not describe an unstarted worker as “verifying tenant isolation.”

## Exact execution sequence and ten-minute target

The table follows the **dedicated-cluster** production path. Shared namespace placement uses a separate namespace admission interlock and is not the measured dedicated-cluster path.

In the five-stage breakdown, **stage 1 is request validation and deployment planning**, **stage 2 is infrastructure provisioning or discovery**, **stage 3 is workspace bootstrap (3.1–3.7)**, **stage 4 is registration**, and **stage 5 is Ready with a healthy heartbeat**. The API displays request acceptance and planning as two separate rows within stage 1; its broader configure/verify rows contain the numbered bootstrap substages.

The target budget totals **600 seconds** from admission of the bootstrap operation to verified Ready, including worker startup and removal of temporary access. Also record the separate **user submission → admission** interval: a long plan/approval/queue wait still misses the user's ten-minute experience. Full VPC, NAT, EKS and node-group creation is outside this existing-cluster budget; it must be displayed separately and must not be silently rebuilt.

| Step shown to the user | Automatic action, in order | Evidence required to advance | Target / cumulative |
|---|---|---|---|
| **1 — Validate request and prepare deployment plan** | Validate account, placement, request identity and approval; prepare the infrastructure plan or adoption discovery. | Accepted original operation and recorded lifecycle artifact for the next phase. | Record separately; historical timing unavailable |
| **2 — Provision or discover infrastructure** | Apply the approved infrastructure plan for a new managed cluster, or verify eligible existing infrastructure. | Recorded bootstrap continuation; expected cluster and node group exist. For this recovery, reuse the already-owned cluster. | New infrastructure outside existing-cluster target; no rebuild in this attempt |
| Admission / dispatch | Consume the exact approved bootstrap continuation; outbox and launcher dispatch one operation. | Operation ID, current lease/fence, installed source and actual worker pod identity. | 30s / 0:30 |
| **3.1 — Start worker and check cluster** | Verify operation authority, AWS account/region, cluster ARN, endpoint and CA; check the network path; take the exclusive registration reservation. | `verify_target` passes; original target matches; reservation belongs to this operation. No competing unresolved claim. | 30s / 1:00 |
| **3.2 — Prepare workspace access** | Journal and establish the exact registrar, installer and supervisor grants through trusted service composition. | Immutable grant identities match; required/forbidden effective permissions checked; access-item progress reaches its recorded total. | 90s / 2:30 |
| **3.3 — Check cluster prerequisites** | Verify private API/STS connectivity, exact security-group identities and attributed ownership. | `verify_prerequisites` succeeds and records the prerequisite inventory. | 30s / 3:00 |
| **3.4 — Install workspace components** | Install or safely adopt the release-pinned namespace, CRDs and component objects; configure management observation. | `install_components` succeeds; journal records created/adopted ownership and exact object UIDs. | 45s / 3:45 |
| **3.5 — Check controller and system health** | Prepare system workloads while tenant scheduling stays closed; establish runtime readiness through the configured controller/management observation. | `establish_runtime_readiness` returns usable; expected system workloads are ready. | 60s / 4:45 |
| **3.6 — Verify tenant isolation** | Run the five live checks below against the actual workspace namespace and tenant identities. | `IsolationEvidence.may_clear_taint` is true, with no unanswered required check. | 150s / 7:15 |
| **3.7 — Remove temporary access and recheck** | Revoke installer/registrar access; retain only the journal-owned bounded supervisor; repeat tenant-authority and runtime checks. | Positive revocation evidence; tenant cannot weaken admission; readiness still usable. | 90s / 8:45 |
| **4 — Register workspace** | Record `taint_clear_pending`; remove and verify the bootstrap taint; atomically finalize canonical workspace/cluster registration under the reservation. | Taint removed only after isolation/readiness; canonical registration committed; reservation completed; opaque credential reference recorded. | 30s / 9:15 |
| **5 — Confirm workspace is ready** | Settle the original provisioning operation and observe the registered controller through the normal API. | Workspace active, operation `succeeded`, `cluster_health=Healthy`, heartbeat no older than five minutes. | 45s / **10:00** |

These are **target allocations, not measured production timings or newly implemented timeouts**. The current incident has exceeded them. The target is only achieved when the entire measured path passes, including step 3.7; a passing synthetic test or an earlier cluster heartbeat does not establish it.

### Measured stage timings

**Observed 2026-11-14 at 20:27:15 UTC:** the measured workspace remains `Provisioning`, with no heartbeat. These are one recorded attempt's actual durations from `provisioning_progress.steps[].substeps[]`, running source `35a86b614e2e7e5128cc9332094454cfaecc363b`. The API labels this attempt `current`, but execution has **stopped at 3.6**. This public case study omits deployment identities; exact operation and worker provenance remain in private records.

All times below are UTC on **2026-11-14**. Timestamps are displayed to the second and durations rounded to the nearest second. The [timing snapshot](timings-2026-11-14T202715Z.json) preserves exact timestamps, millisecond durations and targets; deployment identities and private evidence references are omitted. Durations measure elapsed wall time, including calls and waits inside each stage.

| Stage | Recorded result | Started | Ended | Actual duration | Target |
|---|---|---|---|---|---|
| **1 — Request validation and deployment planning** | Request accepted and plan both marked completed | Not recorded | Not recorded | **Not recorded** | Measured separately |
| **2 — Infrastructure provisioning / discovery** | Completed; existing cluster reused | Not recorded | Not recorded | **Historical duration not recorded; no new build in this attempt** | New infrastructure outside existing-cluster target |
| Admission / dispatch | Worker acquired at 17:37:54 | Not recorded | Not recorded | Full interval not recorded | 30s |
| **3.1 — Start worker and check cluster** | Completed | 17:40:09 | 17:47:11 | **7m 02s** | 30s |
| **3.2 — Prepare workspace access** | Completed, **29/29** access items | 17:47:11 | 18:13:10 | **25m 59s** | 1m 30s |
| **3.3 — Check cluster prerequisites** | Completed | 18:13:10 | 18:14:57 | **1m 47s** | 30s |
| **3.4 — Install workspace components** | Completed | 18:14:57 | 18:52:30 | **37m 33s** | 45s |
| **3.5 — Check controller and system health** | Completed | 18:52:30 | 19:05:02 | **12m 32s** | 1m |
| **3.6 — Verify tenant isolation** | **Failed; no completed isolation verdict** | 19:05:02 | 19:32:36 | **27m 34s** | 2m 30s |
| **3.7 — Remove temporary access and recheck** | Not started | — | — | **Not started** | 1m 30s |
| **4 — Register workspace** | Not started | — | — | **Not started** | 30s |
| **5 — Confirm workspace is ready** | Not started | — | — | **Not started** | 45s |

The measured substages **3.1–3.6 took 1h 52m 26s**, ending in failure. Worker acquisition to the first substage added **2m 15s**, making acquisition to failure **1h 54m 41s**. The full submission/admission-to-Ready duration is unavailable because admission timing is not recorded here and Ready has not been reached. The largest measured delays are component installation, isolation and access preparation. A completed stage in this failed attempt is historical evidence; it does not certify the next attempt.

**Stages 1 and 2 are complete, but their original durations cannot be reported from the available telemetry.** A follow-up authenticated read at **20:39 UTC** found no stage timestamps in the original operation response and no currently listed lifecycle proposals from which to recover them. The exact API responses remain in the protected operator evidence store. Completion flags do not supply missing start/end times. The latest bootstrap attempt reused the existing cluster; its cluster checks are timed under 3.1 and 3.3, not counted as a new stage-2 build.

**Recovery is timed separately:** from the 3.6 failure at **19:32:36 UTC** to this snapshot, another **54m 40s** elapsed without Ready. This interval includes failure handling, settlement and source/recovery work; it is not continued tenant-isolation execution, nor a measurement of CI alone. The last durable progress event was **19:33:06 UTC**. Missing request/plan/infrastructure timings are telemetry gaps, not zero-duration stages; the age of the EKS cluster is not its provisioning duration.

For each subsequent attempt, preserve this snapshot and record the same stage IDs, states, start/end timestamps, elapsed seconds and item counts from a fresh workspace read. Keep its operation/fence/source identity, observation time and separate recovery interval. For a running stage without an end timestamp, label its duration **elapsed so far**; for a pending stage use **not started**. Never carry a failed stage's timer forward into recovery or replace missing historical timestamps with estimates.

### The five checks inside tenant isolation

`superplane_bootstrap/admission.py::prove_tenant_isolation` verifies:

1. The actual namespace enforces the release-pinned **Restricted Pod Security** policy.
2. Tenant identities cannot patch or update namespace admission labels. Inventory covers EKS access entries/policies, service accounts and RBAC subjects; unknown or incomplete authorization inventory refuses.
3. A restricted probe pod cannot reach **IPv4 or IPv6 IMDS**, including token and credential paths. A failed probe is unanswered; an HTTP response, even 401, means reachable.
4. Admission rejects tenant pods requesting **hostNetwork, hostPID, privileged, or hostPath** access.
5. CNI uses its dedicated IRSA identity and the node role lacks the forbidden broad credential permissions.

The proof list comes from the infrastructure module's declared scheduling prerequisites. Temporary proof namespaces, operator-only checks and AWS cluster health cannot substitute for this final workspace proof.

## Normal UI / CLI operation

For a **new** workspace, use the UI review/submit controls or the commands below. Values in capitals are references returned by the selected deployment; do not invent approvals, revisions or authority documents.

```bash
adp --deployment DEPLOYMENT superplane onboarding capabilities --json
adp --deployment DEPLOYMENT superplane account list

# New managed workspace: review the service's plan.
adp --deployment DEPLOYMENT superplane onboarding plan \
  --name NAME --account ACCOUNT --region REGION --isolation dedicated --json

# Request the exact reviewed approval when the service requires it.
adp --deployment DEPLOYMENT superplane onboarding approval request \
  --name NAME --account ACCOUNT --region REGION --isolation dedicated \
  --plan-revision REVISION --yes --json
adp --deployment DEPLOYMENT superplane onboarding approval show \
  --approval-id APPROVAL_ID --json

# The selected eligible approver records the native decision in their own session.
adp --deployment DEPLOYMENT superplane onboarding approval decide \
  --approval-id APPROVAL_ID --result allowed-once --yes --json

adp --deployment DEPLOYMENT superplane onboarding create \
  --name NAME --account ACCOUNT --region REGION --isolation dedicated \
  --plan-revision REVISION --approval-id APPROVAL_ID --yes --json
```

For a **new adoption**, pass `--cluster CLUSTER_REFERENCE` to `onboarding plan` and `onboarding approval request`, then use `onboarding adopt` instead of `create`, with the same inputs plus `--cluster CLUSTER_REFERENCE`. The service verifies discovery and ownership; this is not permission to reuse an arbitrary cluster. Pass any selected budget flags identically during plan, approval request and submission. `--yes` confirms the CLI action; it does not bypass the native decision.

Managed creation prepares an immutable infrastructure proposal, then applies the approved saved plan; adoption discovers the existing cluster and skips infrastructure creation. Both then expose their bootstrap proposal. Use the **returned** artifact and revision for each required continuation:

```bash
adp --deployment DEPLOYMENT superplane onboarding lifecycle list --workspace WORKSPACE_ID --json
adp --deployment DEPLOYMENT superplane onboarding lifecycle plan \
  --workspace WORKSPACE_ID --artifact-id ARTIFACT_ID --json
adp --deployment DEPLOYMENT superplane onboarding lifecycle request-approval \
  --workspace WORKSPACE_ID --artifact-id ARTIFACT_ID \
  --plan-revision PHASE_REVISION --yes --json
# Read/decide that exact approval through the approval commands above.
adp --deployment DEPLOYMENT superplane onboarding lifecycle continue \
  --workspace WORKSPACE_ID --artifact-id ARTIFACT_ID \
  --plan-revision PHASE_REVISION --approval-id PHASE_APPROVAL_ID --yes --json
```

The corresponding API routes, beneath `/api/superplane/v1`, are:

| Purpose | Method and route |
|---|---|
| Capability / placement review | `GET /capabilities`; `POST /workspaces/preview` |
| Native approval | `POST /operation-approvals`; `GET /operation-approvals/{approval_id}`; `POST /operation-approvals/{approval_id}/decision` |
| New workspace / new adoption | `POST /workspaces`; `POST /workspaces/adopt` |
| Saved phase | `GET /workspaces/{workspace_id}/lifecycle-proposals`; `POST /workspaces/{workspace_id}/lifecycle-proposals/{artifact_id}/preview` and `/continue` |
| Follow the existing request | `GET /operations/{operation_id}`; `GET /operations/by-idempotency/{idempotency_key}` |
| Workspace and substages | `GET /workspaces/{workspace_id}` → `provisioning_progress` |

### Observe without starting another operation

```bash
adp --deployment DEPLOYMENT superplane workspace describe --workspace WORKSPACE_ID --json
adp --deployment DEPLOYMENT superplane onboarding operation show --operation-id OPERATION_ID --json
adp --deployment DEPLOYMENT superplane onboarding readiness --workspace WORKSPACE_ID --json
# Use only when the original submission's reply was lost:
adp --deployment DEPLOYMENT superplane onboarding operation recover --key REQUEST_ID --json
```

The readiness command reports control-plane, workspace and optional provider readings separately. Combine the workspace reading with the original operation's terminal result; control-plane health alone is insufficient. An uncertain POST is reconciled by its original request identity, not by generating another workspace request.

### Maintained bootstrap CLI: service tooling, not an authorization shortcut

From `modules/domain-apps/superplane/`:

```bash
python -m workspace_bootstrap.superplane_bootstrap --help
python -m workspace_bootstrap.superplane_bootstrap plan --help
python -m workspace_bootstrap.superplane_bootstrap bootstrap --help
python -m workspace_bootstrap.superplane_bootstrap recover --help
python -m workspace_bootstrap.superplane_bootstrap state --help
```

These are real entrypoints. Production `bootstrap`/`recover` require the installed trusted binding and authority resolvers, verified Terraform outputs, pinned target transport and real registration store. The binding file contains **only** `{"operation_id":"…"}`; it does not grant authority. The normal lifecycle worker composes those dependencies in `bootstrap_runtime.bootstrap`. A hand-written resolver, fabricated binding, arbitrary kubeconfig or direct SQL write is not a supported substitute. `state` reports durable local evidence, not fresh cluster readiness.

## Progress and timeout handling

The creation/details UI polls workspace progress every **five seconds**. It shows substage state, actual start/end times, elapsed time, last durable observation, execution expiry and current versus previous attempt. Stage 3.2 also exposes completed/total access items.

* After **90 seconds without a durable observation**, the UI warns that the worker has not reported a new result, even if API polling succeeds. This is a stale-observation warning, not proof that the worker failed.
* If a row exceeds its target above, inspect the current operation and that stage's last actual result. At **600 seconds**, record a missed target and the exact unfinished stage. This runbook does not introduce a blind process kill, repeat POST or authority extension.
* On a recorded refusal, expired execution or uncertain mutation, preserve the first failed stage and retained journal. Determine native settlement and cleanup requirements before any continuation. A dead pod does not prove its grants or partial effects are absent.
* On a source fix, test the affected path, pass applicable CI, build the selected images, deploy through installation ownership, and verify serving digests. **Merged is not deployed.** Keep any permit-bound cleanup on its qualified service source until it closes.
* On an actual IAM denial, report the current principal/account, action, resource and condition. On authentication expiry, report the original-account sign-in requirement separately. Neither is resolved by restarting bootstrap.

## Measured existing-cluster recovery

| Item | Recorded fact at the snapshot |
|---|---|
| Workspace / operation | Original owned workspace and provisioning operation; identifiers retained privately. |
| Existing owned cluster | Dedicated EKS cluster and node group already exist; no infrastructure rebuild is needed. |
| Failed worker | Paid lifecycle worker running source `35a86b614e2e7e5128cc9332094454cfaecc363b`; exact pod, fence and image are recorded privately. |
| Actual result | Worker acquired at **17:37:54 UTC**, failed around **19:33 UTC** at **3.6**. No completed isolation verdict. Registration/Ready not reached. |
| Immediate failure | `credentials.assume_session.refresh()` refused because remaining authority was shorter than STS's **900-second minimum**. Failure cleanup hit the same refusal. This was not an AWS `AccessDenied` or a proven isolation violation. |
| Native settlement | Operation `unknown`, version **7**; worker lease closed at **19:41:26 UTC**. Worker deleted; dispatch and KEDA paused. |
| Retained work | Attempts **5/5**; five component objects retained; reservation `reserved`; authority journal phase `revoking` with `cleanup-system-binding` at `revoke_intent`. |

**Do not run the new-workspace `create` or `adopt` examples for this workspace.** Continue its recorded operation against its already-owned cluster. Do not build a parallel cluster, recreate/destroy the owned cluster, erase attempts or manually edit native rows.

The remaining work is concrete:

1. **Finish source rollout for PR 9995.** It merged at `be5dd285…`; deployment was still held for source CI at this snapshot. It removes redundant native verification from cached Kubernetes discovery, while actual HTTP requests remain freshly authorized. It also fixes stopped-pod audit selection used for recovery qualification. These changes have offline test evidence, not a live ten-minute result.
2. **Close this failed component attempt.** Use maintained settled-bootstrap reads and `installation.closed_cleanup.prepare` for the exact original component journal (`acquisition=False`). Fresh qualification, current service source, native cleanup authority and a newly prepared/published exact permit must precede the service's `src.internal.domain_closed_cleanup` execution. No old permit or saved grant plan is executable. Verify original/verifier access removal independently; reconcile app-owned IAM/Terraform, revoke the permit and respect all recorded session expiries. Preserve cluster ownership and retained native history.
3. **Make one bounded additional attempt supportable.** At the snapshot, existing validators reject the required component-recovery extension at **5/5**. Supporting an explicitly owner-bound **5→6** attempt requires a narrow compatible source change across the installer/Gateway/harness readers and worker packaging, with tests and verified rollout. No counter reset or implicit retry supplies it.
4. **Execute the real native continuation once it is eligible.** Use fresh original-owner review/decision/admission through the deployed recovery path, then let the lifecycle worker run its complete gate sequence. Follow steps 3.1–5 above; do not jump past 3.6 using the previous attempt's observations.
5. **Report Ready only with current proof.** Read the canonical workspace, original operation and heartbeat after completion. Record their identifiers, final timestamps and elapsed duration.

The authoritative pause receipt and exact source/operation lineage remain in the protected operator evidence store. This anonymized case study cannot authorize recovery or substitute for those private records.

## Completion checklist and source references

Completion requires all of the following from the same workspace/operation lineage:

* Canonical workspace `active`/`Active`, bound to the expected cluster and namespace.
* Provisioning operation `succeeded`; no unresolved bootstrap or registration claim.
* Isolation and readiness passed before taint removal; temporary registrar/installer access positively revoked, with any retained supervisor explicitly owned.
* `cluster_health` is `Healthy` and `last_heartbeat` is no more than **five minutes** old. Obtain a fresh post-registration observation; do not reuse a historical heartbeat.
* UI final milestone **5** is complete, with no invented timestamps. Record whether the ten-minute target was met.

The definitive Ready predicate is `app/services/provisioning_progress.py::project_progress`: **active registration AND succeeded operation AND fresh healthy heartbeat**. A replayed registration alone does not assert fresh readiness.

Source and existing regression coverage:

| Behavior | Source / tests at the inspected commit |
|---|---|
| Ordered bootstrap, claim, rollback and finalization | [workspace.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/workspace_bootstrap/superplane_bootstrap/workspace.py); `workspace_bootstrap/tests/test_workspace.py`, `test_registration.py`, `test_recovery_postgres.py` |
| Real worker composition and phase handoff | [runtime.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/workspace_provisioning/runtime.py), [bootstrap_runtime.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/workspace_provisioning/bootstrap_runtime.py); `workspace_provisioning/tests/test_lifecycle_runtime_postgres.py`, `test_bootstrap_runtime_postgres.py` |
| Isolation, authority and actual request authorization | [admission.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/workspace_bootstrap/superplane_bootstrap/admission.py); `workspace_bootstrap/tests/test_admission.py`, `test_authority_runtime_postgres.py`; `workspace_provisioning/tests/test_cluster_clients.py` |
| User-facing substages and Ready predicate | [provisioning_progress.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/src/superplane-api/app/services/provisioning_progress.py), [bootstrap-progress.md](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/domain-apps/superplane/docs/bootstrap-progress.md); `src/superplane-api/tests/test_provisioning_progress.py`, `test_provisioning_progress_postgres.py` |
| CLI/API parity and retained requests | [adp-superplane-onboarding.py](https://github.com/aws-e/adp/blob/be5dd285f34be5384a5eba52c0d42f4cab848f17/modules/gateway/cli/adp-superplane-onboarding.py); `modules/gateway/tests/cli/test_superplane_onboarding.py`, `test_superplane_contract.py` |

Offline tests validate implementation behavior. Only the live completion checklist establishes a working workspace.
