# Repeatable deployment acceptance

`Deployment Live Tests` extends the existing live suites with the normal owner
paths used during deployment qualification. An agent can dispatch it, watch the
run, and continue the same recorded operation. It does not install infrastructure
or change platform budgets. Configure a dedicated test identity and fixtures once
per deployment; subsequent releases use the same workflow.

| Suite | Real acceptance | Cleanup |
|---|---|---|
| Dev Box | Stopped test box → Start → published host-key enrollment when needed → Crew target → native Crew dashboard reply → normal owner SSH and managed Codex reply; ADP CLI present | Stop the same generation, verify EC2 stopped and model receipts; retain workspace |
| Tools | Canonical `adp mcp` discovery, Search with sources, Answer with citations, Browser content/inspection/link navigation | Close original Browser/executions; independently read provider termination |
| GitLab | New test issue → actual `@agent-aidlc` invocation with EKS worker/image/exit proof → four published, digest-bound inception approvals → Product-bound flow acceptance → Developer and Reviewer execution → verified MR merge → independent merged-file/diff checks → native human evaluation gate | Close test issue and archive completed flow; retain planner artifacts and delivery evidence |

The GitLab task adds one run-specific JSON file with independently specified
content. It tests the delivery mechanism without executing agent-generated code
on a credentialed runner. Existing Product/API/orchestration regression suites
continue to own application-specific behavior. Ordinary GitLab CI runner
qualification remains in `gitlab-runners-apply.yml` / `runner_workflow.py`; this
suite does not repeat its paid qualification.

ADP Browser is tested through the **agent-visible MCP surface**. Its current
`browser.step` contract supports inspection/navigation, not form filling or login.
The Tools suite therefore requires actual public fixture text and navigation;
opening a session or observing a loading spinner is insufficient. Dev Box's
authenticated native Crew UI check uses Playwright and is identified separately.
It is not reported as ADP Browser authentication coverage.

## One-time deployment setup

Use an existing protected GitHub environment, its `ADP_DEPLOY_ROLE_ARN` and
`ADP_REGION`. The trusted role uses the repository's normal protected-environment
OIDC convention. Do not supply credentials in dispatch inputs.

1. Create a dedicated ADP test user with the owner/Product/flow and budget-read
   permissions needed by these scenarios. Use a separate Cognito app client that
   supports `USER_PASSWORD_AUTH`, without a client secret or interactive challenge.
   Store `{"username":"...","password":"..."}` in Secrets Manager. No existing
   operator refresh token is copied, refreshed or revoked. The workflow creates a
   new session for the dedicated test user and an isolated named CLI deployment.
2. Allocate that user's test Dev Box once using the normal UI/CLI setup. Stop it.
   Configure bounded lease, owner model and running-hours allowances through the
   normal platform controls. The suite starts/stops this retained box; it does not
   replace it or delete its workspace. This is runtime regression, not a repeat of
   foundation/image installation.
3. Create a dedicated test Product/Project and its native hosted GitLab repository.
   Configure the Product profile, AI-DLC/Developer/Reviewer model selection, native
   connections and worker readiness through normal setup. Grant finite Project and
   user limits that cover inception as well as delivery. The workflow never raises
   those limits; `max_spend_usd` is the additional accepted *delivery-flow* ceiling.
   Configure the actual EKS cluster, namespace, worker service account, ScaledJob
   and agent authority table. The first planner's two-way invocation/Pod binding,
   image digest, exit and Job completion are captured before its first approval,
   while the short-lived completed Job still exists. Developer/Reviewer history
   proves subsequent delivery; the workflow does not claim a Pod trace for every
   later worker.
4. Supply stable HTTPS fixture pages containing public text and one ordinary link
   for ADP Browser. Select bounded Search/Answer queries. Do not use a customer
   dashboard, login page, private document or a page that requires a challenge.
   Enable Search, Answer, Browser start/inspect/step/close through normal tenant,
   team and owner tool controls. Preflight checks each capability's effective
   `/auth/tools/access` readiness before paid calls; installation or discovery
   alone does not establish permission to navigate.
5. Use a private, versioned S3 bucket for `deployment-live/*` journals. The scoped
   role needs Get/PutObject and prefix-limited ListBucket, read access to the exact
   test login secret, and the selected artifact/provider read APIs (EC2, ECR,
   Lambda, EKS, AgentCore gateway/targets/session, and the exact Tools execution,
   Browser operations and agent authority DynamoDB tables). Configure the test
   user's actual nonempty Tools team ID; it binds provider/store ownership.
   It does not need IAM
   writes, account teardown, `ssm:SendCommand`, broad secrets access or admin tokens.
   Owner SSH receives short-lived permissions from the deployed Dev Box service.
6. Put the reviewed configuration in the protected environment secret
   `ADP_LIVE_TARGET_JSON`. Start from `target.example.json`, replacing fictional
   values privately. Do not commit a real target configuration.

The runner needs Python 3.12, Bash, Git, `jq`, AWS CLI v2, OpenSSH, OpenSSL, Session
Manager plugin, `kubectl`, and GitLab CLI **1.125.0 or newer**. The ARC runner must
support the existing `sudo apt-get` setup. Before assuming the target identity,
the workflow installs `libatomic1` for Playwright's bundled Node, Python
dependencies, then Chromium with `--with-deps` to install its required system
libraries. Required host dependencies and the minimum `glab`
version are checked before target role assumption, and again before AWS/auth in
local runs. Only selected-suite clients and configured provenance clients are
required.
The runner also needs network access to the deployed API, native GitLab, Crew,
and the AWS/provider endpoints. OIDC credentials are always checked against the
configured account before runtime work.

## Release and artifact provenance

`release_sha` is the installed release. `test_source_sha` is the harness source;
these can differ. The workflow accepts only test-source commits already on main.
On recovery it requires exactly the original source and configuration hash.

Each suite requires its relevant components; a gateway-only receipt cannot
qualify another runtime. The configuration uses these exact module names:

| Suite | Required provenance components |
|---|---|
| Dev Box | `gateway` (Kubernetes), `devbox-image` (AMI) |
| Tools | `gateway`, `tools-facade`, `tools-browser` (Kubernetes), `tools-shared` (Lambda) |
| GitLab | `gateway` (Kubernetes), `agent-worker` (ECR) |

Each selected module is read live (digest-pinned Kubernetes deployment, Lambda
image/code hash, ECR digest, or qualified AMI). Its exact artifact is compared with the
configuration and a versioned private compatibility receipt. Normalize the
canonical installer's reviewed artifact/fingerprint evidence into this small
receipt, retaining its original evidence references in the private object:

```json
{
  "module": "devbox-image",
  "target_release_sha": "0000000000000000000000000000000000000000",
  "source_sha": "1111111111111111111111111111111111111111",
  "artifact": "ami-00000000000000000",
  "inputs_sha256": "0000000000000000000000000000000000000000000000000000000000000000",
  "compatible": true
}
```

Do not invent a compatibility receipt from image tags. Retained artifacts may
come from older source only when canonical input/fingerprint verification proves
compatibility. Tests record the actual source/artifact and proof hash. Dev Box compares the
started instance's actual AMI. Tools checks facade → AgentCore target → shared
Lambda and Browser execution-store bindings. GitLab compares the initial
planner's actual EKS worker image with the qualified ECR artifact. Worker Pod
specs must use that digest-pinned image and the normal shared ScaledJob template
without a `JOB_NAME` override.
The tracked `.adp-deploy-state.json` is historical source data and is never read
as current deployment state. Use the target's actual release-install/upgrade
receipts and runtime readback when preparing its private configuration.

## Dispatch and monitor

After installation has completed and its write window is closed:

```bash
gh workflow run deployment-live-tests.yml --ref main \
  -f environment=example-acceptance -f mode=preflight -f suite=all \
  -f release_sha=0000000000000000000000000000000000000000
gh run list --workflow deployment-live-tests.yml --limit 5
gh run watch RUN_ID --exit-status
```

Replace the example release with the real installed commit. Inspect preflight,
then dispatch `mode=run` with the same protected configuration. That explicit
dispatch authorizes the fixed bounded test and its recorded stage decisions; it
does not grant unrelated deployment/budget authority. A preflight success says
**ready, live tests not run**. A cleanup-only success says **not acceptance**.

Jobs run independently in parallel. The summary gives each suite's result and
cleanup state. Only private S3 evidence contains fixture identities. The durable
journal is at `deployment-live/live-RUN_ID/SUITE/journal.json`; the normal private
CI evidence uploader retains a checksummed final copy. No raw browser storage,
auth headers, handoff URLs, SSH keys or Terraform state are uploaded.

## Timeout, continuation and cleanup

Do not click **Re-run jobs** to retry a new `run`: attempts after the first are
refused. Record the original `live-RUN_ID`, release SHA, test-source SHA, selected
suite and private journal. Dispatch a new workflow using:

```bash
gh workflow run deployment-live-tests.yml --ref main \
  -f environment=example-acceptance -f mode=observe -f suite=gitlab \
  -f qualification=live-123 -f release_sha=0000000000000000000000000000000000000000 \
  -f test_source_sha=1111111111111111111111111111111111111111
```

- `observe` performs reads against the recorded operations. It does not approve
  another gate or issue another prompt.
- `continue` can answer **unattempted** GitLab stage decisions and finish that
  same flow within its original bounds. It never creates a new issue/flow or
  replays a paid trigger. Lost GitLab gate/archive replies require exact recorded
  plan, gate, reason/time or archive readback. For Dev Box/Tools it observes the
  original acceptance and performs cleanup. A lost Stop response can use the
  existing canonical POST with the **same** owner, box, action, body and
  idempotency key to recover its receipt; the server checks replay before state
  changes. It never submits Start in a restored mode or selects a replacement key.
  Tools closing/pending responses are polled by the exact owned execution store,
  requiring both `closed` and `cleanup_status=confirmed`. Unknown model/UI output
  remains incomplete when no safe readback is available.
- `cleanup` acts on recorded test fixtures only. Dev Box stops, Tools closes, and
  completed GitLab flows archive. An active/failed GitLab flow is left bounded by
  its accepted expiry/cap and reported `cleanup_pending` for canonical owner
  cancellation/settlement; it is never called a pass or forcibly deleted.

Normal failures run cleanup in `finally`. Runner loss/job cancellation can prevent
that code running, so the S3 journal commits intent before mutations. MCP uses the
canonical CLI's operation record, mirrored before its provider request. Restore
and reconcile original IDs after loss; do not issue a replacement operation to
hide uncertainty. A mutated target, owner, source, artifact or config stops
recovery until the discrepancy is understood.

GitLab approvals require the original expiry, explicit human evaluation and the
exact bounded story description, then read back the published story before flow
acceptance. Merely mentioning the output filename somewhere in a plan cannot
pass. Acceptance preserves the reviewed draft and verifies the canonical next
plan version: its exact human decision, granted principal/content stamps, and
unchanged graph/scope/bounds. Delivery and evaluation use that granted version's
new hash, including recovery after a lost acceptance response. Model-producing inception stages require completed invocations and recorded
UsageLog cost/call/token totals. When run-cap reservation data is exposed, it must
show zero outstanding reservations; when the optional display is absent, the
report states that reservation visibility is unavailable and makes no settlement
claim for it. The accepted delivery flow still requires its enforced budget to
have no unresolved reservations. The host's publication/registration-only stages are checked for
completion separately; missing model fields there are not reported as measured
zero. Tools verifies all tracked Search/Answer operations settled and provider
cleanup; this is not a reconciliation of the provider invoice.

GitLab OAuth cleanup uses strict remote revocation. If it cannot be confirmed,
the run fails and retains only the isolated private runner credential directory
for immediate recovery; that directory is never uploaded to S3/evidence. It is
not durable across ephemeral-runner loss. The test owner must then use GitLab's
**Authorized Applications** to revoke the dedicated ADP CLI authorization. A
successful local file deletion or CLI logout exit code is not revocation proof.

The implementation is offline-tested. A deployment is qualified only after its
actual dispatched suites pass, independent checks pass, and cleanup/usage settle.
No historical live receipt is reused as evidence of a new run.
