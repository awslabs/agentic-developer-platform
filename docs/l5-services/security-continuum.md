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

The Product must select Code Review so configuration options include the additional
Continuum capability. Select a saved repository commit, then trigger vulnerability
remediation through the Product Security UI or the ordinary `adp service run`
command with `capability: vulnerability_remediation`. Pull-request base/head pairs
are not accepted for this capability. Each admitted run stages an isolated source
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
- **Automatically merge**: the same Task opens the validated PR, then ADP merges
  its exact published commit when GitHub's required checks and approvals pass.
  There is no additional AI reviewer Task. A repository requiring an independent
  approval still needs that approval; ADP cannot approve its own PR or bypass the
  requirement. A merge can trigger the repository's deployment workflows.

The existing administrator-owned Task repository policy must explicitly enroll
`remediation_auto_merge: true` before a repair starts. The Product preference does
not grant repository access. ADP rechecks current ownership, the unchanged Task
repository policy, the PR's exact head and target, and GitHub's current rules before
each merge attempt. Its installation needs contents and pull-request write plus
the rule/check observer's read permissions, including administration read. Missing
permissions stop the operation; ADP never expands App permissions automatically.
The repair Task receives no merge credential or merge tool.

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

With automatic merge selected, ADP proceeds after the selected validation: repository
checks alone when rescan is off, or a complete clean scan of the published revision
when rescan is on. Failed or incomplete scans, or remaining findings, stop the merge.
The UI displays waiting checks, merge-queue progress, merge failures and the observed
merge commit. **Merged; security verification pending** does not mark findings fixed.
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
