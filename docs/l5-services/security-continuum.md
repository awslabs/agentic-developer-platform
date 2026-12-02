# Security vulnerability remediation with AWS Continuum

Security offers an explicit `vulnerability_remediation` capability alongside
static `code_review` and `threat_model`. Existing saved capabilities keep their
meaning. The new capability uses the documented AWS Continuum API to scan one
pinned Product repository revision, collect vulnerability validation and proposed
patches, and hand a reviewed patch to ADP's existing validated developer Task.

A native scan or a delivered patch never marks a vulnerability fixed. ADP records
`verified_in_revision` only after the Task's independent completion receipt proves
a validated published commit and a separate complete Continuum scan of that exact
commit has no findings. Merge and deployment verification remain separate. The
original finding and provider evidence remain immutable; the remediation receipt
records the later verification.

## Choose when ADP starts remediation

In a Continuum result, select the fixes and click **Apply remediation with ADP**.
The selected findings go to one developer Task with their evidence and typed task
board. The existing remediation panel shows Task updates, validation and PR/MR
status. The Product's delivery setting chooses a PR/MR for review or automatic
merge after required CI checks; starting remediation does not change that setting.

The **Automatically apply remediation after new Continuum scans** checkbox saves
`continuum_auto_remediate` on the Product's Security configuration. It defaults to
false. The server prepares and admits one developer Task for an original scan's
eligible fixes without needing an open browser. Only scans admitted with the
preference enabled qualify. Existing results stay manual, and verification scans
cannot start another remediation cycle. The current board limit is 20 fixes; an
ambiguous or larger selection needs manual review instead of silent truncation.

Automatic initiation rechecks current ownership, repository enrollment, Task
policy, model policy and budget. Turning the preference or Security service off
stops pending starts, even if subsequently enabled again. Changing the delivery
or rescan preference requires manual review of a queued repair. Already accepted
Tasks retain their original intent. Blocked starts remain visible and do not
automatically create replacement Tasks. Lost responses reconcile the same
immutable Task request and idempotency key.

The existing configuration API/CLI accepts `{ "continuum_auto_remediate": true }`
with the current configuration ETag. Read initiation status with
`adp service result automatic-remediation --result-id RESULT --product PRODUCT --project PROJECT --json`
or `GET /v1/products/{product_id}/projects/{project_id}/services/security/results/{result_id}/automatic-remediation`.
These status reads never start a Task. The optional `continuum_auto_rescan` setting
remains independent; enabling automatic remediation does not add a scan.

## Provision and select the native source integration

Use the existing Product AWS connection and its verified account and Region.
Continuum supports `us-east-1` and `us-west-2`. The Product needs an existing private,
versioned SSE-S3 source bucket in that account and Region. Use the independent
[Continuum source root](../../modules/L5-services/infra/security-continuum/main.tf)
and [deployment script](../../modules/L5-services/scripts/deploy-security-continuum.py)
to provision a dedicated `/continuum/integrations/` service role, its limited source
and patch permissions, and the Product connection's Continuum permissions. The
script checks bucket readiness, target identity and the fixed resource plan before
applying. It then creates or reads back the exact native S3 integration.

The [operator source installer](product-source-setup.md) is the standard setup
path for initial and existing deployments. It creates the roles and connection
grants through Terraform using the active authorized operator role; users do not
create the source role by hand or need a separate local provisioning role.

The optional [prerequisite workflow](../../.github/workflows/l5-security-continuum.yml) uses
an existing protected deployment environment with a scoped
`ADP_L5_SOURCE_DEPLOY_ROLE_ARN` and private
`ADP_L5_SECURITY_CONTINUUM_CONFIG_JSON` environment secret. It has no fallback identity. That role must
already have permission to create the selected integration role and attach these
specific inline policies; normal worker authority does not grant IAM administration.
It also needs the documented integration create/read/list operations and permission
to pass only the selected native integration role to Continuum.

The private configuration has `schema_version: 1`, `environment`, `account_id`,
`region`, `state_bucket`, `role_arn`, and `selection`. Selection contains the same
`account_id` and `region`, plus `tenant_id`, `product_id`, `project_id`,
`source_connection_id`, `connection_role_name`, `source_bucket`, and a dedicated
`external_id` of at least 32 characters. Keep the configuration and receipts private.

The successful receipt supplies `continuum.integration_ref` (including its native
creation revision) and `continuum.source_bucket`. Select them under Product →
Security configuration, enable the capability, check the binding, and grant the
capability's normal execution delegation. Binding checks independently read the
selected integration. Configuration changes and stale readbacks block admission.

## Trigger, review, deliver and verify

ADP supplies source to Continuum through the Product's private S3 integration.
It reads the selected immutable commit through the existing GitHub App, captures
the source within the configured scan scope, and stages a `source.zip` with a
recorded file manifest and archive checksum. Continuum reads that snapshot from
S3. The scan does not follow subsequent GitHub pushes: its findings and proposed
repairs remain tied to the recorded commit.

Managed GitLab Product repositories also support assessment of an explicitly
pinned commit through the Product source API. Architecture documents select a
repository, path and commit. Capture uses the consenting owner's current native
GitLab access and verifies repository membership, commit and blob identities
before sealing the S3 snapshot. Repair of that existing scan can use a registered
Product GitLab automation connection and an enrolled Task repository policy. The
same developer Task receives the verified full snapshot, implements the fix, runs
its detached checks, and publishes a merge request. Automatic merge reuses ADP's
GitLab pipeline and native rule checks against the exact published head. The
Product bot publishes the MR; the selected automatic merge uses the consenting
owner's temporary native OAuth access inside Gateway. Protected-branch rules
remain unchanged, and the token is revoked when the operation exits. No second
reviewer Task or rescan is required. GitLab branch selection and size preflight
remain unavailable in the scan selector; use an explicitly pinned Product source.

GitLab Task bindings include the canonical `provider_instance` and the connection
identifier `gitlab:<instance-sha256>:<native-project-id>` from the existing Product
automation registration. The binding's repository, Product relationship and live
automation must still match. The source is a complete pinned snapshot, bounded to
1,000 regular files and 16 MiB. Tokens remain inside Gateway. The adapter refuses
links, submodules, changed source branches, incomplete snapshots and modification
of native CI configuration. An existing Task branch or uncertain publication is
left for reconciliation; it is never reset or silently adopted.

In Product → Security, choose the assessment, repository, branch, AWS account,
region, and **Run once** or **Daily schedule**. Code vulnerabilities use AWS
Continuum; code scanning uses the Security code-review capability. Threat modeling
uses a Product architecture document. Penetration testing is shown as coming soon
and cannot be selected. Connected Product sources and AWS accounts supply the
choices; access or workspace requirements appear before execution.

The Product must enable Code Review so configuration options include the
additional Continuum capability. For code vulnerabilities, the selected branch
is both the scan source and the repair PR destination. The picker suggests the
repository's default branch; saving makes that branch an explicit choice. ADP
resolves its latest commit when preparing each new scan and retains that commit
for the scan, findings and repair. The repair PR targets the same branch. Changing
the Product setting affects new scans; it cannot retarget a retained repair.

The setting is stored as `continuum_branch_selector`, a `repository_branch`
reference. Code scanning saves its independent selection in
`code_review_branch_selector`. Existing configurations without these settings
continue to use their saved immutable commits. Branch selection still requires the Product's execution
delegation and an enrolled Task repository policy for that branch, source scope
and checks for Continuum repairs. Selecting a branch does not expand repository
permissions.

To switch back to an explicitly pinned commit through the API, send the relevant
branch selector as `null` in a configuration edit or refresh, together with the
reviewed source selection. Omitting the selector preserves it. Clearing it saves
a new configuration revision and requires fresh execution consent; it does not
alter earlier runs or admit a scan.

Each scheduled occurrence captures the selected branch once. Retrying that
occurrence keeps its captured commit. Schedules run only while the saved
execution consent remains current. The run view shows stages and current updates;
the previous-run selector opens each run's retained inputs, findings and repair
progress. Advanced settings contain additional source choices, execution limits,
repair delivery and the optional Continuum verification rescan.

Trigger vulnerability remediation through the Product Security UI or the ordinary
`adp service run` command with `capability: vulnerability_remediation`. A retry of
the same prepared request retains its original commit even if the branch has
advanced. Pull-request base/head pairs are not accepted for this capability.
Each admitted run stages an isolated source
prefix and creates one native environment. AWS automatically starts its initial
scan, including when the scan frequency is `PT0H` (Manual only). ADP adopts that
single `SCHEDULED` scan and never calls `CreateCodeScan`, which would start another
billable scan. It explicitly sets and verifies `PT0H` to disable later recurrence.

The environment uses the run's exact code prefix and an explicit empty context
prefix nested inside it. Before adoption and on every observation, ADP verifies
that the prefix contains only the sealed `source.zip` and hashes its current bytes.
It also verifies the unchanged environment's creation time, source, account,
integration and policy, and requires one matching initial scan within the run's
admission and deadline. Modified environments, foreign scans or ambiguous scan
history keep native identity uncertain. A proven run-owned job whose context or archive fails validation can
still be monitored, but its results are ineligible for collection and publication.
The run retains an explicit `continuum_result_eligibility` verdict tied to the
native identity and sealed manifest. A definite rejection remains rejected even
if the mutable source is later restored; unavailable reads remain retryable.

`SUCCEEDED` or `FAILED` scan status alone does not establish that paid native work
has finished. After persisting the native reference, a subsequent credential
session scoped to that environment reads complete finding and issue inventories.
ADP verifies finding scope, unique identities, issue ARNs and exact linked issue
membership. Pending validation or remediation keeps the run active; missing,
extra, ambiguous or unavailable inventory stays unresolved. The durable
`continuum_work_quiescence` proof retains only status and counts. Rejected sources
never authorize finding details, issue details or artifacts. Admission releases
the reserved allowance only after the original accepted attempt matches a native
job with settled follow-on work; actual cost remains unknown.

Read the normal run, result and finding views. The result retains provider issue
status, validation evidence, patch bodies and digest evidence. Native validation or
remediation still in progress keeps ADP monitoring the native job. Failed native issue processing
produces partial coverage.

Native patches may add regression tests or other regular files. ADP retains
those additions only when the diff explicitly creates a file from `/dev/null`
with addition-only hunks, within an already verified source namespace. The new
path must be absent from the captured tree and outside its excluded paths;
existing files, directory collisions, Git metadata and unsafe paths remain
rejected. Edits still require exact existing source paths. Collection and Task
repair preparation use the same checks and preserve the native patch bytes.

Review the proposed patches in the Product Security result, then choose **Repair
and open PR** (or **Repair and verify** when the rescan is selected). ADP uses the repository's saved repair settings: the existing GitHub
App connection, exact acceptance criteria, independent checks, and review
constraints. The owner enrolls these defaults on the existing Task repository
binding; they must match its already authorized acceptance checks. The repair
workflow does not install another GitHub App or grant repository permissions.
When a scan has multiple vulnerabilities, include other fixes from that result to
deliver them together in one Task and one validated change. Select at most one
proposal per issue.

In Product → Security settings, **Repair delivery** offers two choices:

- **Create a PR** (default): one repair Task reviews the proposal, applies the
  repair, runs independent repository checks and opens the PR.
- **Automatically merge**: one repair Task reviews the findings, applies and
  reviews the combined repair, runs repository validation and opens its PR. ADP
  completes that same Task's native merge operation after required CI passes.
  No second reviewer Task is created. Repository-required GitHub approvals still
  apply. A merge can trigger the repository's deployment workflows.

The existing administrator-owned Task repository policy must explicitly enroll
`remediation_auto_merge: true` before a repair starts. The Product preference does
not grant repository access. ADP rechecks current ownership, the unchanged Task
repository policy, the PR's exact head and target, and GitHub's current rules before
each merge attempt. Its installation needs contents and pull-request write plus
the rule/check observer's read permissions, including administration read. Missing
permissions stop the operation; ADP never expands App permissions automatically.
The repair Task receives no merge credential or merge tool.

Automatic delivery continues on the server after the browser closes, retaining
that repair's Task and merge-operation identity. The receipt exposes `ci` with the
exact PR head, state and reason codes. ADP rechecks current owner and Task
repository authority, the final PR head and target, required CI and GitHub's rules
immediately before its journaled merge. Failed CI leaves the PR open; correcting
CI and rechecking resumes the same delivery without starting another agent. An
uncertain merge is reconciled by reading that attempt, without repeating the
merge write.

With `auto_rescan: false`, the workflow performs no Continuum rescan and keeps
`fixed: false` after merge. The UI reports **Merged after CI; no rescan requested**;
the original AWS findings remain unchanged. The developer's review is part of
the same repair Task, not an independent security verification.

The setting is stored as `continuum_delivery_mode` (`pull_request` or `auto_merge`).
Each repair retains its delivery choice. Changing the default cannot upgrade an
existing PR to automatic merge. Selecting Create a PR or disabling Security also
stops unattempted automatic merges.

In Product → Security settings, **Run a Continuum verification rescan after each
repair** is a saved checkbox, off by default. It adds one paid scan of the validated
PR revision using the saved, approved source scope for that repair. It uses the
normal Continuum scan-and-patch pipeline, not a dedicated validation API. Save the
setting before starting a repair. The setting is stored as
`continuum_auto_rescan` on the Product's Security configuration, separately from
its native integration selection. Existing repairs retain their original choice.

The workflow retains the selected patches, delivery mode, rescan choice and Task request before
submission. The result screen streams the Task API's periodic progress messages
and stages, with retained event history and reconnect support. Task completion
triggers a status read; only server-validated repository and publication evidence
can confirm checks passed and expose the actual PR link.

With rescan off and PR delivery selected, the repair ends at **Pull request ready;
security verification pending** (`pr_ready_unverified`, `fixed: false`). No source update, provider
readiness check or additional scan is requested. Original findings remain recorded.
With rescan on, after repository checks pass, ADP scans the exact published PR
commit using existing limits. New verification workflows leave the Product's
repository binding and Security source configuration unchanged. The scan's
authorization is bound to the retained repair, validated publication and approved
source scope. A previously started workflow retains its saved source-transition
behavior when resumed.
The screen shows provider readiness and scan progress separately from Task events.
New authenticated Task handoffs save a server continuation in the same transaction
as the Task binding. The gateway recovers it after a restart and advances the
selected optional scan and merge even after the page or CLI closes. GET status
returns the saved stage, current stop reason, next observation time and original
24-hour continuation deadline. The UI and CLI follow this status through reads;
they do not drive a server-owned workflow. **Refresh repair status** only reads
progress. Existing manual repairs remain manual until an explicit Task handoff.

Continuation retains the owner's identity and exact repair choices, never a login
token or administrator bypass. Every effect rechecks current Product/source
ownership, execution consent, native readiness, budget and the worker lease.
Repeated handoffs do not renew deadlines or restart stopped work. Unknown scan or
merge effects retain their original identities for reconciliation; a retry cannot
submit replacements. Expiry stops new effects and automatic observations without
declaring an unresolved provider operation successful or cancelled.

With automatic merge selected, ADP requires passing repository checks and CI,
for the same Task’s exact published revision. Selecting rescan adds a complete
clean Continuum scan of that revision. Failed or incomplete
selected scans, or remaining findings in them, stop the merge.
The UI displays waiting checks, merge-queue progress, merge failures and the observed
merge commit. **Merged after CI; no rescan requested** does not mark findings fixed.
A verified scan proves its scanned revision, not deployment or a later base-branch
revision.

Merge attempts are journaled before contacting GitHub. A timeout retains the same
attempt for read-only reconciliation; it never blindly submits another merge.
GitHub merge queues are supported. A removed queue entry stops for attention.
**Continue automatic merge** retries eligibility only when no write was attempted;
**Reconcile merge outcome** reads the existing attempt. Reconciliation still requires
current Product/source ownership, but does not require re-enabling automation.

Before the verification scan, ADP checks that the saved AWS readiness still
applies. If it has expired, the workflow performs one ordinary provider check
and shows its progress. The check preserves the selected account, role, Region,
native space, Continuum integration and existing threat model. It does not change
execution limits. Verification still requires current ownership, the original
Product binding and configuration, and ordinary execution consent. Existing
source pin guards remain in force, and unresolved native Continuum work stops
another scan until its outcome is reconciled.
Unresolved work from another Security capability also prevents retiring any
execution consent it shares with the completed scan.

The CLI uses the same saved settings and workflow:

```bash
adp service remediation start \
  --product example-product --project example-project \
  --result-id example-result --artifact-id example-patch
```

Add `--include-patch another-patch` for each additional fix from the same result.
Normal `start` and `resume` watch for up to 3,600 seconds and advance the explicitly
requested repair through repository validation and PR publication, followed by one
verification scan only when selected and automatic merge only when selected. A PR ready without rescan returns `ok` with
`fixed: false`; it does not report a security-verified fix. Set
`--wait-seconds 0` to detach. Following a timeout or interruption, use
`adp service remediation resume` with the same Product, Project, result and patch
arguments. It recovers the retained Task and scan instead of starting new work.
Resume must occur while the saved execution authorization can still cover the
full scan deadline. An expired authorization stops with
`remediation_consent_expired`; resume does not extend it automatically. Already
admitted scans remain readable and resumable through their original receipts.
`merge` advances or reconciles the retained automatic merge with no caller-supplied
PR or commit. `context` reads the saved repair settings, `status` reads current progress, and
`wait --wait-seconds 300` watches progress without advancing or launching a scan.
All commands support `--json`; no request file is needed for the normal workflow.

Failed Tasks keep their original evidence and history. When native termination,
validation cleanup and accounting are confirmed, **Retry repair** creates a
linked attempt using the same findings, source revision, checks and delivery
settings. The Product view shows both attempts and follows the new Task's board.
Retry preparation does not launch another initial Continuum scan. The successor
uses ordinary Task admission, and the original optional verification-scan identity
and allowance remain unchanged.

The CLI exposes the same recovery:

```bash
adp service remediation attempts \
  --product example-product --project example-project \
  --result-id example-result --artifact-id example-patch

adp service remediation retry \
  --product example-product --project example-project \
  --result-id example-result --artifact-id example-patch \
  --expected-task-id tsk_00000000-0000-4000-8000-000000000000 \
  --idempotency-key example-repair-retry-0001
```

The response includes the new `attempt_id`. Use `--attempt-id` with `resume`,
`status`, `wait`, or the advanced stage commands to retain that exact attempt.
Omitting the selector continues to identify the original repair. If a retry
response is lost, repeat its exact predecessor, reason and idempotency key;
ADP returns the same successor. `resume` never creates a replacement for a
terminal Task.

Recovery stops if effects or accounting are uncertain, or if publication,
verification-scan or merge work already exists. Those operations must be
reconciled through their retained receipts. A stopped Task alone is insufficient
proof that a new attempt is safe; the UI and API report the outstanding native
condition.

A repair that needs additional source files uses the explicit `replan` operation.
It requires the same native termination and cleanup proof as retry. Enroll a
repository alias at the original scanned commit, with bounded path prefixes and
approved detached checks for every retained and additional acceptance criterion.
Then prepare an amendment file:

```json
{
  "expected_predecessor_task_id": "tsk_00000000-0000-4000-8000-000000000000",
  "reason": "Include the sender in the repair and verification scope.",
  "repository_alias": "expanded-repair",
  "supplemental_paths": ["src/sender.py"],
  "additional_acceptance_criteria": ["Sender and receiver regressions pass."],
  "additional_review_constraints": ["Preserve the original retry protocol."],
  "rescan_exclusions": ["docs"]
}
```

```bash
adp service remediation replan \
  --product example-product --project example-project \
  --result-id example-result --artifact-id example-patch \
  --input replan.json --idempotency-key example-repair-replan-0001
```

The CLI prepares the successor, uploads its evidence and board, and submits the
ordinary Task. The API `POST .../continuum-patches/{artifact_id}/replan` only
prepares it. Both preserve the root, all predecessor receipts, original finding
and patch bytes, source mapping, owner constraints, acceptance criteria and
delivery preferences. Additional constraints are separate from the original
finding context. The alias, current repository policy digest, union of required
files, verification exclusions and rationale are sealed in the new attempt.
Submission rejects a changed repository policy. Existing Task callers without
this optional digest precondition retain their normal admission behavior.

`rescan_exclusions` is the complete desired exclusion list. It must retain every
original manifest file and every supplemental file, and must not exclude any
part of the enrolled repair scope. A later full snapshot may include additional
files, but cannot verify the repair while omitting a required file. Verification
still uses the original single-scan identity and allowance. Ordinary retry after
a replan retains its expanded scope. Replanning again can add requirements, but
cannot remove earlier required files or acceptance checks. A replan cannot
replace publication, scan or merge work that already has effects or intent.

Deployments enable native cleanup verification by setting
`task_api_runtime_bindings.validation_table_name` in Gateway Terraform to the
installed validation service's DynamoDB table name. This adds only Task-partition
`GetItem` and `Query` access on that table and publishes the
`task-validation-table-name` SSM binding for the Gateway renderer. An empty
binding leaves linked retry unavailable. It does not enable Tasks, purchase scans,
or change their ownership and budget rules.

Advanced `prepare`, `start`, and `verify` retain optional `--input` support for
existing callers. A review input contains `repository_alias`, exact
`acceptance_criteria`, optional `review_constraints`, and optional
`patch_artifact_ids` (up to 20 IDs including the anchor `--artifact-id`).
Replaying an unchanged selection in a different order is safe; replacing selected
patches is refused. `delivery_mode` may select `pull_request` or `auto_merge` on a
new repair, subject to current repository enrollment; it cannot be changed on replay.
`artifact_ids` is reserved for uploaded Task payload parts.
The CLI and UI upload large patch sets as digest-verified JSON parts, preserving
each patch and its issue identity. An explicit `auto_rescan: true` opts an advanced
review into the same bounded verification workflow; `false` skips the scan. When
omitted on a new repair, the server inherits the saved Product choice (default
false). Omitting it on a replay preserves the retained choice; advanced `start --input`
remains detached unless `--wait-seconds` is supplied. Verification input accepts
`task_id`, `candidate_run_id`, or `candidate_result_id`; normal users do not copy
these identifiers. The result ID always identifies the original finding's result.

ADP verifies the same repository, account, Region and integration, and the original
exclusions or the explicit sealed replan exclusions,
complete source coverage, a distinct native scan, the exact validated commit and
zero findings before reporting **Fix verified by a complete scan**. A failed,
partial or unknown scan cannot close the remediation receipt or authorize a
replacement paid scan.
The Task's source and publication receipts must trace back to the original scanned
revision. ADP resolves the Product's connection UUID to its currently owned GitHub
installation and verifies the immutable repository identity. Local validation
commits and published GitHub commits can have different hashes; the retained
publication receipt binds them. Native finding IDs change between scans, so
absence of the original ID is never used as proof of a fix. Selecting fewer fixes
does not weaken the requirement for a completely clean verification scan.

## Correct a prepared repair before Task admission

The original human owner can revise one prepared repair's delivery preferences
and review constraints through the Product Security API, before its Task is
accepted. Read `GET .../results/{result_id}/continuum-patches/{artifact_id}/prepared-intent`
for the authoritative receipt and Task request hashes. POST the same path with a
new `Idempotency-Key` (16–128 letters, digits, underscores or hyphens) and exactly:

```json
{
  "expected_receipt_sha256": "<hash from GET>",
  "expected_task_request_sha256": "<hash from GET>",
  "reason": "Owner selected one repair Task and required CI without another scan.",
  "auto_rescan": false,
  "delivery_mode": "auto_merge",
  "review_constraints": ["Preserve the original scope and checks; review within this repair Task and require CI before its native merge."]
}
```

The server journals the correction under the same repair root, permanently
retires its original Task key, then activates revision 2. Original Task acceptance
and retirement compete on the same conditional DynamoDB item. If acceptance wins,
the correction is refused and the original Task remains available for ordinary
reconciliation. If retirement wins, delayed original submissions return
`409 idempotency_conflict` and cannot dispatch. Current Product ownership,
repository/source identity, enrolled detached checks and merge permission are
checked again before activation; no Task permission or scan authority is granted.

The full original receipt is archived unchanged internally. The response exposes
its hashes and guard proof, preserves source identity, findings, patch bytes and
acceptance criteria, and returns a new ordinary Task request/key. Upload the new
evidence and board through the existing artifact API and `/prepare` stages using
the frozen revised preferences and constraints; old artifact IDs are refused.
Submit only the final `reviewed` request through the ordinary Task API. This
correction endpoint itself starts no Task, scan or merge. With `auto_rescan:false`,
the same Task’s delivery can proceed through required CI and native merge, but the
repair remains `fixed:false` without complete scan verification.

After an uncertain response, retry the **same POST body and key**, including its
original expected hashes. Pending corrections block ordinary repair writes until
the durable guard is reconciled; transport failure never proves a Task absent.
An exact completed retry returns the retained revised receipt. Changed retries,
second corrections, scope-amended roots, linked successors and existing Task,
publication, scan or controller intent are refused. Read/status operations remain
available during recovery. This advanced API has no dedicated CLI command.

## Recovery and bounds

- New Continuum runs share the saved service configuration's concurrency limit.
  Admission serializes the check with the run/receipt/work commit, including
  requests from different configuration revisions. An unresolved native effect
  blocks another paid scan even after local cancellation, expiry or grant
  revocation. Reading or replaying the original run remains supported.
- Each admission retains its positive USD `max_cost` allowance and policy
  reference. Denial diagnostics sum the allowances still tied to active or
  uncertain runs. These are estimates, not measured AWS charges, a provider cap,
  or an aggregate service budget. This configuration has no aggregate budget
  amount or period; revocation and expiry do not erase prior allowances.
- Uncertain native submission is reconciled by reads. Neither the worker nor the
  SDK repeats `CreateEnvironment`, and neither calls `CreateCodeScan`. A created
  environment with no uniquely identifiable initial scan remains uncertain.
- Native identity/status tracking is independent from result eligibility. An
  environment using a different context prefix, including AWS's default
  `context/`, can be tracked only after ordinary reads prove its exact run-owned
  identity, original attempt, unique initial scan and nonrecurring policy. Its
  source remains rejected. Once native follow-on work is also settled, native success records ADP `failed` with provider
  `completed`, a source-validation reason and no result, findings or publication.
  This does not prove source scope, a clean scan, a vulnerability fix or cancellation.
- Continuum has no documented scan-cancellation API. ADP does not delete an
  environment or its findings to manufacture cancellation.
- Large patches use the existing Task artifact API: at most four parts of 256 KiB,
  each pinned by digest and checked against the Task's bound artifact metadata.
  Larger patches retain `delivery_limit_exceeded`, remain downloadable for review,
  and cannot start an unsupported Task through this handoff.
- Task admission or publication is not completion. Self-reported tests, report-only
  Tasks, changed artifacts, partial scans and different revisions cannot close the
  remediation receipt.
- Automated tests establish contract behavior, not native acceptance. Installing
  prerequisites, deploying code and qualifying a real Product run are separate
  outcomes. Keep the capability disabled until its source role, native integration,
  delegated execution and successful result/finding publication have been verified.

AWS reference: [Continuum for code vulnerabilities general availability](https://aws.amazon.com/blogs/aws/aws-continuum-for-code-vulnerabilities-is-now-generally-available/).
Initial scan behavior: [Triggering a scan](https://docs.aws.amazon.com/continuum/latest/userguide/cv-triggering-scan.html).

A scope replan may seal up to 512 exact repository-prefix exclusions across the configuration, snapshot, admission and manifest contracts. This permits a narrow union of original and supplemental files in a large repository without expanding the scan to unrelated source. Existing file-count, content-byte and archive-byte bounds still apply.


### Correct failed repository CI on an existing PR/MR

A completed repair whose current PR/MR revision has failed required CI can use
**Repair CI with ADP** on the results page. ADP admits at most one linked CI
repair with the same developer persona. It restores the repaired source tree,
keeps every finding and acceptance check, and requires fresh detached validation.
The previous Task remains completed history; it is never reopened.

The supported CLI equivalent is:

```bash
adp service remediation ci-repair --product "$PRODUCT_ID" --project "$PROJECT_ID" \
  --service security --result-id "$RESULT_ID" --artifact-id "$PATCH_ID" \
  --expected-task-id "$COMPLETED_TASK_ID" --expected-head "$FAILED_CI_COMMIT" \
  --reason 'Reproduce and correct the failed test fixture without weakening assertions.' \
  --idempotency-key "$CI_REPAIR_KEY" --wait-seconds 0 --json
```

Preparation uses the Product result's `continuum-patches/{artifact_id}/ci-repair`
API and returns the ordinary artifact-upload and Task submission request. It
checks current Product ownership, exact publication identity, real failed CI,
and worker/validation cleanup. Existing consent, accounting and Task budgets
still apply. Active or stopped native operations are not restarted.

The host binds publication to the original PR/MR and appends once. It cannot
create another request, force-push, change CI configuration or merge from the
repair Task. An uncertain append remains unresolved and is never replayed.
GitHub supplies an atomic expected-head check; GitLab checks the touched files
and verifies the complete resulting tree and exact parent. A concurrent GitLab
append therefore stops acceptance even if the write was received.

This path requires verification rescan to be off, and no prior scan, amendment
or attempted merge. Delivery mode is retained: PR-only delivery waits for CI;
automatic merge still requires current CI and repository rules. Another failed
CI repair remains visible for review. Original vulnerability findings are not
marked cleared without a verification scan.
