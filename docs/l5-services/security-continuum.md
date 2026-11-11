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
prefix and creates one native environment and manual scan. ADP explicitly sets
the native scan frequency to `PT0H` and verifies it on readback, so AWS's default
daily schedule cannot start additional scans outside the admitted run.

Read the normal run, result and finding views. The result retains provider issue
status, validation evidence, patch bodies and digest evidence. Native validation or
remediation still in progress keeps ADP collecting. Failed native issue processing
produces partial coverage.

For each proposed patch, review the diff, supply an enrolled repository alias and
its approved acceptance criteria, and start validated delivery. The UI and CLI use
the normal authenticated Task API with a retained idempotency key. Repository
permissions and detached acceptance checks must already be enrolled for the owner;
the handoff does not grant them.

The equivalent CLI commands are `adp service remediation prepare`, `start`, and
`verify`, with `--service security`, `--product`, `--project`, `--result-id`,
`--artifact-id`, and `--input`. Preparation/start input contains
`repository_alias` and `acceptance_criteria`. Verification input accepts `task_id`
and `candidate_result_id`; an empty object reads the retained receipt. The result
ID always identifies the original finding's result. The candidate is the later scan.

After the Task publishes its validated commit, save that commit as a Product source
revision and trigger a new Continuum run. Verify using its result ID. ADP checks the
same repository, account, Region, integration and exclusions, complete source
coverage, a distinct native scan, the exact validated commit and zero findings.
Native finding IDs change between scans, so absence of the original ID is never
used as proof of a fix.

## Recovery and bounds

- Uncertain native submission is reconciled by reads. Neither the worker nor the
  SDK automatically repeats `CreateCodeScan`. A created environment with no uniquely
  identifiable manual scan remains uncertain.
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
