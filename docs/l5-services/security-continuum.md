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

Review the proposed patches, supply an enrolled repository alias and its approved
acceptance criteria, and start validated delivery. When a scan has multiple
vulnerabilities, the UI can include other selected fixes from that same result in
one Task and one validated change. Select at most one proposal per issue. The UI and CLI use
the normal authenticated Task API with a retained idempotency key. Repository
permissions and detached acceptance checks must already be enrolled for the owner;
the handoff does not grant them.

The equivalent CLI commands are `adp service remediation prepare`, `start`, and
`verify`, with `--service security`, `--product`, `--project`, `--result-id`,
`--artifact-id`, and `--input`. Preparation/start input contains
`repository_alias` and `acceptance_criteria`. To deliver multiple patches together,
also provide `patch_artifact_ids`, a list of up to 20 distinct patch IDs from the
same result, including `--artifact-id`. The server retains this exact selection;
replaying it in a different order is safe, but replacing selected patches is refused.
`artifact_ids` is reserved for uploaded Task payload parts and is distinct from
the selected native patch IDs. The CLI and UI upload oversized patch sets as
digest-verified JSON parts, preserving each patch and its issue identity.
Verification input accepts `task_id`
and `candidate_result_id`; an empty object reads the retained receipt. The result
ID always identifies the original finding's result. The candidate is the later scan.

After the Task publishes its validated commit, save that commit as a Product source
revision and trigger a new Continuum run. Verify using its result ID. ADP checks the
same repository, account, Region, integration and exclusions, complete source
coverage, a distinct native scan, the exact validated commit and zero findings.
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
