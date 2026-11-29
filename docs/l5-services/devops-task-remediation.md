# Incident remediation through Task API

ADP can hand a completed automatic AWS DevOps Agent investigation to one
`agent-task-gpt-developer` Task. The Task reads a typed incident board, repairs
confirmed findings, runs enrolled detached checks, and publishes one PR or MR.
Existing Task admission, artifacts, accounting, validation and publication own
that execution.

This follows AWS's
[automated incident remediation blog](https://aws.amazon.com/blogs/devops/automated-incident-remediation-with-aws-devops-agent-and-kiro-cli/)
and [sample](https://github.com/aws-samples/sample-devops-kiro-integration).
Task API replaces the Kiro/CodeBuild remediation runtime and its bridge. ADP uses
the Product's enrolled GitHub or GitLab repository instead of CodeCommit.

One difference is deliberate: the sample waits for **Mitigation Completed**.
ADP accepts confirmed investigation findings and supporting observations, adding
an AWS mitigation proposal when present. Investigation completion does not
guarantee mitigation. ADP neither invents a plan nor starts another native phase.
See the AWS [event reference](https://docs.aws.amazon.com/devopsagent/latest/userguide/integrating-devops-agent-into-event-driven-applications-using-amazon-eventbridge-devops-agent-events-detail-reference.html).

## Configuration

Use the normal Product service configuration API or CLI and its current ETag.
Keep the existing CloudWatch incident source, verified workload, owner consent
and service budget. Add `devops.remediation` to the complete configuration:

```json
{
  "enabled": true,
  "repository_alias": "incident-demo",
  "source_ref": {
    "tenant_id": "example-tenant",
    "project_id": "example-project",
    "source_connection_id": "example-connection",
    "record_type": "repository_commit",
    "record_id": "123",
    "record_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa"
  },
  "delivery_mode": "pull_request"
}
```

The alias must be enrolled in the current owner's Task policy for
`agent-task-gpt-developer`, with the same Product repository, immutable source
revision and remediation acceptance criteria mapped to detached checks. GitHub
also requires enrolled path restrictions. Incident content cannot select
credentials or arbitrary repositories.

For automatic merge, select `delivery_mode: "auto_merge"`, enroll
`remediation_auto_merge` in the Task repository policy, and supply `recovery`:

- `resource_ref`: the incident's exact verified workload reference.
- `alarm_arn`: the incident's CloudWatch alarm.
- `pipeline_jobs`: distinct deployment and recovery job names.
- `protected_files`: repository paths mapped to their reviewed SHA-256 hashes;
  include the pipeline definition and every deployment/recovery test script.
- `github_workflow`: the workflow filename for GitHub.

Protect `.gitlab-ci.yml`, or `.github/workflows/<github_workflow>` for GitHub.
ADP checks these files before merge and on the merge commit. The repair cannot
rewrite the enrolled pipeline or recovery test. External templates/dependencies
must also be immutable and covered by the owner's reviewed enrollment.

The push pipeline must deploy the exact target-branch commit and exercise the
original failing workload. Its recovery test must reject wrong deployed
revisions, missing traffic and failed requests. Required GitLab jobs cannot allow
failure. ADP observes this pipeline; it does not create deployment credentials
or start a second pipeline through Task API.

## Results

Select the automatic investigation in **Results** to see its Task timeline,
PR/MR, CI, merge, deployment and recovery. The CLI's `service result remediation`
command reads the same journal. Its API is
`GET /v1/products/{product_id}/projects/{project_id}/services/devops/results/{result_id}/devops-remediation`.
A status read never starts or retries work.

PR mode completes at **ready for review** after CI passes. Automatic mode uses
the existing exact-head merge adapter, then requires successful deployment and
recovery jobs for the merge commit plus the unchanged incident alarm in `OK`.
An investigation with no confirmed findings needs no remediation Task.

AWS conclusions retain their original resolution text. ADP recognizes both
`confirmed` and the native `ruled_in_as_cause` resolution as supported findings.
An unresolved hypothesis, a root-cause title without an explicit resolution, or
an unknown status does not authorize remediation.

Older results can be reindexed from their sealed report using
`POST /results/{result_id}/findings/reconcile` with `{"expected_revision": 1}`.
The version-2 index changes only verified derived fields; finding IDs, native
evidence, costs and triage remain intact. To continue an automatic handoff that
previously ended with `no_confirmed_findings`, the Product owner may include
`"resume_remediation": true`. This requeues that same untouched operation only
when its original configuration and current owner still authorize it and no
Task request has been prepared. Normal Task budget, admission, validation,
publication and merge gates still apply. Repeated requests observe the same
operation. This option never retries a failed Task or starts another AWS
investigation.

If a developer Task published a validated change but then failed because final
report corrections changed its completion ledger, the owner can preview
`POST /results/{result_id}/devops-remediation/reconcile` with
`{"task_id": "tsk_11111111-1111-4111-8111-111111111111", "apply": false}` and an
`Idempotency-Key`. Apply requires the same request with `apply: true` and the
returned `expected_snapshot`. ADP verifies the original completed observation,
retained model-authored report and artifact bytes, settled usage, closed worker
and validation execution, current source access and unchanged PR/MR. Only
confirmed report work and diagnostic reads after publication qualify. Uncertain
operations, later code changes and other Task failures remain blocked.

Acceptance continues the same Product operation through its ordinary CI,
merge and recovery checks within its original deadline. It does not retry the
Task, create another PR/MR or change the terminal failure. Results retain the
original Task timeline and explicitly explain the accepted reconciliation.

## Execution bounds

One Product operation belongs to each eligible investigation. It retains the
exact Task request and idempotency key before admission. Duplicate delivery or
lost acknowledgement reuses that request. Lost merge responses reconcile the
recorded attempt without another write. Observation ends after 24 hours.
Revoked ownership, changed repository authority, rejected budgets, invalid
validation or failed Tasks stop delivery. There is no automatic CI repair,
repository rescan or successor Task loop.

Disabling remediation prevents new admission and merge effects. An accepted Task
keeps its own lifecycle; its supported cancellation controls stop it. Manual
investigations and historical runs whose pinned configuration did not enable
remediation are not enrolled retroactively. This version pins a source revision:
a later incident after deployment needs a refreshed configuration and Task
repository enrollment for that revision.

## Live demonstration

The AWS sample uses Flask/React, EC2 and RDS. Current ADP workload discovery
supports Lambda/ECS; directly deploying the EC2 sample also requires EC2
discovery and diagnostic scope support. A one-shot Lambda failure does not
prove the sample's recovery flow.

Retain evidence for real traffic causing an alarm, automatic ADP admission,
AWS-confirmed findings, one Task and its detached checks, exact PR/MR head and CI,
merge commit, actual deployed revision, successful recovery traffic and the
original alarm returning to `OK`. Run comparable traffic before and after the
fix: simply stopping the load generator cannot establish recovery. Local tests
and an installed integration do not establish this live acceptance.
