# DevOps release qualification (DA19)

This is a **build-phase** operator guide, not evidence of a deployed or qualified
DevOps release. The `journeys` selector invokes four native operations through
first-party Product, installed CLI, MCP and browser clients, then compares their
run IDs and native job IDs with independent readbacks. It does not create a
Product, provision a validation service or prove the complete epic. DA19 must
run the eventual grouped release and all four accepted live scenarios after the
harness merges, using one compatible
artifact set and two real, independently authorized non-ADP projects. Offline
examples in this repository are synthetic and cannot close acceptance.

## Private preparation

An authorized delivery owner supplies a JSON manifest outside the checkout in a
mode-0600 file and a pre-existing private mode-0700 evidence directory outside
the checkout. Never commit the manifest, credentials, real account/resource IDs,
operator identities, target addresses or evidence. Select a protected target and
verify the chosen AWS account **and role** through the credential broker before
provider operations. Do not inherit budgets or access from a previous flow.

The manifest pins `requirements_revision: R3-secure-native-ui-ingress`, a reviewed
40-character source SHA, deployment ID, deployed timestamp and SHA-256 hashes for
`api`, `ui`, `cli`, `mcp` and `worker`. It has `authorized: true`, a private owner
and target reference. `authorization` specifies the matching source SHA, unique
run ID, `journeys` selector and an aware expiry no more than 24 hours ahead. Each
of the six committed capabilities has its own positive spend, request and time
limits. Four HTTPS `readback_channels` named `release`, `ingress`, `capabilities`
and `journeys` specify their corresponding `source`, `url` and `token_env`. Supply
each environment variable privately; four distinct readback credentials are
required. Endpoints must actually fetch deployed state and native results, not
replay caller-provided claims. Native capability and entry-point observations must
carry the matching qualification run ID and measured usage. For `journeys` and
`acceptance`, also
provide a private `ingress_policy` object: `connection_label` for the selected
AWS credential-broker connection, `account_id`, the exact IAM `role_arn`,
`distribution_id` for the deployed gateway CloudFront distribution,
`gateway_origin_id` and `gateway_origin_domain` for the API origin, the full
`/api/v1/products/.../browser-launch` `launch_path`, and `functions` containing every deployed SSO/helper Lambda.
`allowed_invoke_statements` maps each function and each `function:alias` to its
reviewed, exact resource-policy statement list (empty if absent). The selected
connection must permit read-only STS, CloudFront distribution, and Lambda URL,
alias and resource-policy reads. The operator must verify the inventory of
helpers and aliases against the deployed release, not just choose names from an
HTTP readback. This is a private, authorized target read; no ambient AWS role
or owner-supplied HTTP assertion substitutes for it.

The same manifest's private `journey_driver` selects one exact Product/project/
binding, the HTTPS `gateway_url` for that owner-authorized target, the expected
native `provider_hostname`, and four explicit `inputs` (`product`, `cli`, `mcp`,
`ui`) using the current DevOps run schema and binding revision. Choose only
supported native run capabilities: investigation, release readiness or release
verification. Supply distinct `receipts` for the first three submissions; the
first-party UI generates and privately journals its own run receipt. Supply
`api_token_env` and `mcp_token_env` as separate authorized credentials,
different from every readback credential. The `cli_executable` must be an
installed, executable file outside the checkout matching the private
`cli_sha256`; `cli_deployment` names its registered deployment, verified
against `gateway_url` before any actions. `cli_home` is a private existing
directory holding that deployment's signed-in session. `browser_storage_state`
is a private existing Playwright storage-state file containing a current
authorized first-party login. Install the frontend's existing `@playwright/test`
dependency and browser executable before running the selector; the script does
not install them or create a test service. Provide per-capability bounds large
enough for four submissions and bounded native polling; aggregate measured
usage must stay within each capability's budget. Resolve identities and input
sources through authorized Product configuration, not static lineage defaults.

From the reviewed checkout, after installing the L5 project dependencies and
preparing the authorized private inputs, run:

```bash
python3 modules/L5-services/scripts/qualify-devops.py journeys \
  "$REVIEWED_SOURCE_SHA" "$PRIVATE_DEVOPS_MANIFEST" "$PRIVATE_DEVOPS_EVIDENCE_DIR"
```

The script writes a mode-0600, exclusive `devops-<run-id>-journeys.json` file in
the private directory. It rejects reused run IDs, public files, expired authority,
missing bounds, non-HTTPS or shared-credential readbacks, mismatched artifacts,
wrong selected AWS identity, deployed Lambda Function URLs (including aliases),
public launch behaviors, unexpected invoke grants, missing native capabilities
and unrelated Product/UI/CLI/MCP results. It emits no raw evidence to public Actions artifacts or logs.
Reconcile uncertain jobs and cleanup privately before authorizing a fresh run.

This bounded selector is only one check: it does **not** prove two users and
denied provider calls, attest later Context reuse, validate both non-ADP
projects, qualify owned POC route cleanup or independently confirm every
committed capability from native provider APIs. It journals prepared,
acknowledged and uncertain first-party attempts privately; a timeout must be
reconciled using the same receipt, never retried with a new one. The browser
run's actual first-party receipt is captured before forwarding its request;
no handoff ticket is printed or stored in the selector output. If authorization,
provider login or readback fails, keep the original private journal and
reconcile before a new run. Those remaining checks require independent live
readbacks after the grouped release. A green selector or an open PR is not
merge, deployment or acceptance evidence. Keep missing or failed criteria open
under DA19 ownership.

## Isolated recovery selector

The `recovery` selector uses the same private manifest, reviewed release, current
run ID, protected evidence directory and per-capability bounds as `journeys`.
It requires `authorization.scenarios` to include `recovery`. `recovery` selects
an exact Product/project and distinct foreign Product/project, two separate
human session credential environment variables, isolated agent space and worker
pool, unique idempotency receipts for worker/event/reporting faults, explicit
owned POC and retained routes, and a bounded deadline and request count with a
separate 10–60 second cleanup grace period and five reserved cleanup/readback
requests. The
owner must independently authorize the injected faults and cleanup; this is
not permission to delete shared or adopted assets.

The private manifest supplies seven `action_channels` (`launch`, `logout`,
`revoke`, `inject_fault`, `submit`, `restart_worker`, `cleanup_routes`) and seven
separately credentialed `readback_channels` (`routes`, `route_owners`,
`route_inventory`, `spaces`, `sessions`, `provider_calls`, `work`). These are
**existing, owner-authorized HTTPS target interfaces**, not services to create
for testing. They must accept a run-bound target/scope selection, make real
scoped calls, return run-bound observations and independently read the gateway,
provider, worker and owned-resource state. A channel that replays the submitted
request or fabricates a provider session is not an independent oracle. Faults
must be safe for the isolated worker pool, and the selected gateway must reject
missing, invalid, foreign, throttled, logged-out and revoked launches before
provider session creation.

After the `journeys` readbacks exist for the same run, the operator can run:

```bash
python3 modules/L5-services/scripts/qualify-devops.py recovery \
  "$REVIEWED_SOURCE_SHA" "$PRIVATE_DEVOPS_MANIFEST" "$PRIVATE_DEVOPS_EVIDENCE_DIR"
```

Before any action, the selector verifies private authority, separate credentials,
exact owned-route readback, current release and approved bounds. It writes a
fresh mode-0600 JSONL journal before each external effect and fsyncs it; the
journal records prepared, acknowledged or uncertain status and receipt without
credentials. A failure leaves the journal for reconciliation; do not rerun with
the same ID or delete it to bypass uncertainty. Successful verification writes
private `devops-<run-id>-recovery.json`. Route absence and unchanged unrelated
routes/spaces require independent readback even if the action reports success.
A green offline fixture or a generic HTTP probe is **not** proof of two real
users, deployed gateway policy, real faults or cleanup; DA19 must check those
against an authorized deployed target after the grouped release.

## Later Context and final acceptance

After a verified source-backed native result and publication, select a bounded
`context` operation for a later authorized user and set
`authorization.scenarios` to include `context`. Its private manifest selection
pins Product/project, source revisions and hashes, result/publication/native
asset references, the decision intent, a fresh idempotency receipt and a
positive spend/request/deadline allocation. The private `context.action_channels`
contains `run_later`; eleven separately authorized `readback_channels` identify
`result`, `native_job`, `source`, `publication`, `asset`, `receipt`, `visibility`,
`baseline`, `later`, `usage` and `denial`. A source readback returns actual
base64-encoded content, not just a declared hash. All endpoints must refer to
existing scoped Product, native-provider and Context sources; do not create a
validation service to satisfy the harness. Action, release and reader credentials
must differ. The selector journals the request and any uncertain acknowledgment
before relying on independently fetched later-decision and denial evidence.

```bash
python3 modules/L5-services/scripts/qualify-devops.py context \
  "$REVIEWED_SOURCE_SHA" "$PRIVATE_DEVOPS_MANIFEST" "$PRIVATE_DEVOPS_EVIDENCE_DIR"
```

Run `acceptance` **only after** every accepted story journey, including the
second Product's portability journey, has produced readbacks under the same
run ID and release. This read-only selector requires `acceptance` in the
owner's scenario authorization, a private request/deadline bound and five
credential-separated `readback_channels`: `report`, `epic`, `check`, `case` and
`cleanup`. The report must cover the current R3 revision, all 63 AC/SCN pairs,
ten epic criteria, the two gateway-only SSO checks, actual native results and
completed cleanup. Independent channels reread each case, scope, revision and cleanup; attempt
statuses must be complete, and a report of itself is not independent evidence.

```bash
python3 modules/L5-services/scripts/qualify-devops.py acceptance \
  "$REVIEWED_SOURCE_SHA" "$PRIVATE_DEVOPS_MANIFEST" "$PRIVATE_DEVOPS_EVIDENCE_DIR"
```

The selector refuses a reused evidence filename. Its successful private output
is a verified count and revision, not the public record of target identities.
Offline tamper fixtures demonstrate rejection, not live exposure or live
acceptance. DA19 remains responsible for resolving failed cases and executing
the authorized post-merge evaluation; an open PR is not the grouped release.

## Two-project portability

Run `portability` after the shared release's journeys and Context have produced
current-run readbacks, but **before** final `acceptance`. Select exactly two
non-ADP Product/projects through private Product configuration: separate
repositories, teams, policies, environments and roles, plus at least one
supported non-EKS workload and selected cross-account resource role. Pin a
source SHA for each, specify two independent positive spend/request/deadline
allocations for operation and later Context use, and list only owned resources
eligible for cleanup; separately list retained assets that must stay unchanged.
Every configuration, native operation, Context operation and cleanup action
needs its own unique idempotency receipt. ADP may be an additional fixture but
never substitutes for either of these two projects.

The private `portability` selection sets `authorization.scenarios` to include
`portability`, bounds the overall request/deadline and a 10–60 second cleanup
grace, and specifies five existing HTTPS `action_channels`: `configure`,
`run_operation`, `run_context`, `probe_foreign` and `cleanup_owned`. Nine
independently credentialed `readback_channels` provide `platform`, `product`,
`assets`, `configuration`, `access`, `native`, `context`, `foreign_denial` and
`usage`. Keep these authorities separate from all action and release readers.
Do not provision a test service merely to satisfy this selector.

```bash
python3 modules/L5-services/scripts/qualify-devops.py portability \
  "$REVIEWED_SOURCE_SHA" "$PRIVATE_DEVOPS_MANIFEST" "$PRIVATE_DEVOPS_EVIDENCE_DIR"
```

The selector verifies Product registry identity before changing configuration,
then reads the configured scope, selected account/role, actual native result,
later cited Context result, foreign denial, usage and cleanup. It compares the
platform source/deployment/artifact identity and build ID throughout both
projects. It journals side effects and leaves uncertain attempts private for
reconciliation; only independently owned assets can be removed. A passing
synthetic test does not prove real non-ADP portability, native execution or
selected cross-account permissions. DA19 must retain the release through
repair and check all four AC/SCN pairs on the authorized deployed target.

## Public delivery evidence rollup

After the five selectors have written their private run-bound summaries, the
release owner rolls them up into the single public record the independent
verifier reads:

```bash
python3 modules/L5-services/scripts/qualification-rollup.py \
  --service devops \
  --release "$PRIVATE_RELEASE_IDENTITY" --evidence "$PRIVATE_DEVOPS_EVIDENCE_DIR" \
  --output qualification.json
```

The emitted `delivery-evidence/v2` document is named `l5-devops-qualification`
and keeps the reviewed source, workflow definition and runtime revisions, the
run ID and attempt, the required `L5 release and live qualification` job, the
exact ten epic criteria and 63 AC/SCN pairs, both R3 live checks, the selected
two-project scope, later Context reuse, the completed native results and the
confirmed cleanup. It publishes no manifest, credential, address or target
identity: every private reference becomes a re-derivable SHA-256 digest, so a
verifier holding the private evidence can recompute each reference while the
public artifact exposes none of it.

The rollup is fail-closed and a success boolean never qualifies on its own. A
missing selector summary, a mismatched artifact digest or deployment, a stale or
naive observation, a shared readback credential reference, fewer than two
distinct non-ADP projects, an all-EKS workload selection, a missing
cross-account role, unconfirmed cleanup or any absent AC/SCN pair stays in
`blockers` and leaves `qualified` false. `--report-only` writes the same record
for inspection without clearing those blockers; the published artifact is an
audit trail, not acceptance.
