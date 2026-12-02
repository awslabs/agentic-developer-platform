# Populate DevOps release setup with ADP Agent

On a Product's DevOps **Setup** page, choose **Release readiness** or
**Release verification**, then select a repository and AWS environment from the
Product profile. Unique choices are prefilled and labelled **From Product
profile**. Multiple repositories or environments require a selection.

Expand **Set up with ADP Agent**, optionally describe the intended deployment,
and choose **Populate setup**. One ordinary Task handles one capability. Its
progress remains visible in the card header when collapsed; the activity list
shows authored Task updates. Send additional instructions or cancel from the
same card. Reopening the page reconnects to the retained Task.

The Task fills missing fields. Existing values and edits made while it runs are
preserved, including fields deliberately cleared. Review or edit the form and
choose **Save release setup**. Changing the selected repository or environment
while a Task runs prevents its result from filling the new selection. A failed
submission retries the original prepared request and idempotency key.

These are setup drafts. Saving one does not activate a release capability,
change investigation configuration, authorize AWS work, or create a budget.
Release readiness still requires qualification of the native comparison
contract. Release verification still requires its executor, qualified test
profile and deployment evidence producer. The UI reports these gaps and does
not offer an executable release trigger.

## API and Task contract

All draft routes are below
`/v1/products/{product_id}/projects/{project_id}/services/devops/setup-drafts`.
They require current human Product access and keep separate drafts per user and
capability.

| Operation | Purpose |
| --- | --- |
| `GET /{capability}` | Read profile choices, saved fields and retained Task status. |
| `PUT /{capability}` | Save typed values using `expected_revision` for concurrency control. |
| `POST /{capability}/prepare` | Collect bounded repository evidence and retain an immutable Task request. Requires `Idempotency-Key`. |
| `POST /v1/tasks` | Submit the returned request using its returned idempotency key and the caller's normal Task authorization. |
| `GET /v1/tasks/{task_id}` and `/events` | Read status and live progress under ordinary Task ownership. |
| Task input and cancellation routes | Update or stop that same Task. |

The selected repository and environment must remain accessible. Preparation
rechecks Product, binding and connection identities after provider reads.
Pipeline profile evidence is filtered to the selected repository and connection.
Repository files are read at an exact commit and checked against their Git blob
hash. The packet explicitly describes its limited coverage; it does not prove
what is deployed, resolve external configuration includes or inspect AWS state.

New requests use `agent-task-gpt-l5-service-setup`, the generic **Codex L5 Service
Setup** persona. It runs through the same native `@openai/codex-sdk` Task harness
as the Codex developer persona, with the
[L5 DevOps Agent skill](../../modules/agent-factory/task-agents/investigator/skills/l5-service-devops-agent/SKILL.md).
The admission snapshot pins the persona and skill digest. The skill contains
AWS-grounded guidance for each capability; the Task handles the selected one.
Discovery uses native typed `l5_setup.inspect` calls, with source and AWS access
mediated by the host. Prepared discovery requests use the qualified v4 chunked
model-input transport so repository and deployment evidence can accumulate
beyond one IPC frame. This preserves the complete history under the existing
logical-byte, provider-context and accounting limits; it grants no Task-board
tools or additional setup authority. It returns `setup-autofill.json` in the
ordinary JSON report artifact, using schema `l5.setup-autofill.v1`. Values and
source identifiers are typed and tied to the prepared context and capability.
Unknown values remain absent, with explanatory notes. The browser downloads the
artifact through the authenticated Task API and verifies its content digest.
Ordinary field population cannot save settings or create native jobs. Incident
setup additionally offers explicitly authorized configuration and testing; shell
access remains unavailable.

The capability procedures were rechecked against AWS documentation on 2026-11-23.
AWS now calls release readiness **Code Change Risk Analysis**. Its optional
automatic verification testing builds/tests changes in an AWS-managed review
environment. The existing ADP `release_verification` fields describe the separate
standalone **Release testing** capability, which AWS is retiring: the
[Release testing page](https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-release-testing.html)
says December 2, 2026, while the
[Region table](https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-supported-regions.html)
says December 1. The skill records this conflict and the documented migration
direction; it does not silently change the selected capability. Native activation
still requires the corresponding ADP implementation and verified AWS behavior.

## Sources for shared setup and capability cards

The skill separates common repository/branch, AWS environment and Agent Space
context from capability-specific settings. Every proposed value needs Product,
repository or live AWS evidence. Documentation examples establish behavior, not
a Product's resource identities or alarm thresholds.

For incident response, the procedure follows the
[AWS webhook guide and signing examples](https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html)
and pinned AWS samples for
[direct CloudWatch alarm delivery](https://github.com/aws-samples/sample-aws-devops-agent-cloudwatch/tree/620602324f57118acf8e2c5690aaa3cc8f4324b9)
and [SNS delivery](https://github.com/aws-samples/sample-automated-incident-lifecycle-with-aws-devops-agent/tree/d0e0a1c8981ea26a8df57a89eb922bda1101bc56).
It explains matching alarms to deployed workloads, metric-math/composite coverage,
scaling alarms, secret handling, durable incident identity and actual result
collection. The samples' failure injection and delivery shortcuts are not ADP
setup steps. AWS's outgoing investigation events are distinct from incoming
CloudWatch alarms.

The incident card accepts typed `alarm_arns` and `investigation_guidance` from
the setup Task, retaining user edits. The owner selects alarms and saves routing
through the Product API. The shared receiver in the selected AWS account and
Region sends CloudWatch ALARM transitions through EventBridge and IAM-authenticated
ADP admission into the existing AWS investigation executor. It preserves current
owner permission, pause, maintenance, concurrency and Product investigation
allowance checks. Permission expires within 24 hours and is never renewed silently.

The Product binding `/alarms` API discovers workload alarms and can create a
tagged Lambda/ECS alarm from explicit metric settings. `/alarms/test` sends one
controlled state transition for an ADP-owned alarm; it does not inject a workload
failure. Both writes use retained idempotency keys and setup-operation receipts.
Interrupted test responses reconcile from CloudWatch history without sending a
second transition. Delivery identity is alarm ARN plus state timestamp, so an
EventBridge retry cannot create another investigation for that transition.

Discovery supports direct and bounded metric-math alarms for the selected Lambda
or ECS workload. Scaling-control alarms, composite alarms and dynamic/cross-account
metric expressions require additional evidence and are excluded. The receiver
must be installed in the selected account and Region; cross-account receiver
installation is a separate prerequisite. Failed transport deliveries retain a
failure-queue record. Admitted investigations use the existing live run and findings
views; a delivery acknowledgment alone is not native completion.

Automatic-review filters, review depth and optional verification testing belong
to the Code Change Risk Analysis card and still require their own adapters.

## Deployment and acceptance

Deploy the gateway/L5 package, frontend and Task worker from the same reviewed
source, using the standard platform upgrade procedure. The L5 migration
`l5_setup_autofill` adds `l5_service_setup_drafts`; it preserves existing native
configuration and run tables. The Task worker image includes the skill.

Enable `agent-task-gpt-l5-service-setup` in the deployment's `codex_task_personas`
setting. For an installed stack, the worker rollout helper can add the persona
after the exact reviewed worker revision is deployed, independently of unrelated
infrastructure changes:

```bash
python3 platform/scripts/rollout-worker-image.py \
  --account "$ADP_TARGET_ACCOUNT" --region "$AWS_REGION" \
  --environment "$ADP_ENV" --revision "$ADP_DEPLOYED_REVISION" \
  --enable-task-persona agent-task-gpt-l5-service-setup
```

Run from that deployed source checkout. The helper verifies the source image,
preserves existing personas, Jobs and pause settings, and records the selection
in the existing worker release receipt. Subsequent `--terraform-vars` reads retain
it and refuse a mismatch with the live worker. This changes no IAM policies and
does not apply an infrastructure plan.

An administrator must enroll it and explicitly select a compatible
Task model through the normal Task policy/model APIs. Existing policy limits,
model evidence and budget checks still apply. Installing code alone does not
establish live Task acceptance. The model must pass the v4 Responses tools
readiness probe (`task-codex-sdk-serial-tools-v4`); v3 proof does not qualify
the larger request contract. There is no fallback to Claude or a custom model loop. Existing
`agent-task-l5-setup` Tasks retain their original runtime identity and stopped
state; installing the new persona does not retry them.

For each test Product and capability, verify the selected repository/environment,
submit once, observe authored progress, verify the completed artifact, and save
and reread the editable values. Check that reopening the page reconnects, edits
survive completion, and investigation configuration remains unchanged. Record
live IDs and deployment evidence privately rather than in this repository.

## Configure and test an incident setup in the same Task

For an existing verified investigation workload, select **Configure and test
automatically** in the agent card, choose the authorization duration, and select
**Set up and test**. The Task discovers repository definitions and live AWS
resources, validates the selected alarm and reader, saves routing through the
normal Product backend, and follows one controlled alarm test through its native
report and registered findings. Existing settings remain editable. Concurrent
saved edits stop the prepared operation instead of being overwritten.

API clients add `inspection_limit` (8–64, default 32) and an `execution` object
with `mode: configure_and_test` and an explicit `expires_at` to the investigation
prepare request. Optional `execution.alarm_definition` supplies metric, threshold,
period_seconds and evaluation_periods when a new alarm is needed. No model-derived
threshold silently becomes permission to create an alarm. The existing daily
investigation allowance must have room; this operation never writes a budget.

Version 2 inspection supports pinned repository path search and verified reader
capabilities. Inspection proposals are validated under the current prepared
authority before any source or AWS read. Invalid proposals return
`setup_inspection_validation` with `valid=false`, `reads_performed=false` and
`changes_made=false`, allowing correction within the same Task. Rejected reads
add no discovery evidence. The supported operations remain `repository_tree`,
`repository_file`, `repository_search`, `deployment`, `alarms` and `reader`;
`investigation_target` identifies an evidence type, not another operation.
The separately admitted `l5_setup.execute` tool accepts typed plans
and advances retained backend operations. Native Codex calls `action=run` with
the typed document; the trusted host validates and advances the same journal,
streaming phase updates while it waits for AWS. A pending result continues with
the identical document; stopped or non-retryable native gates cannot restart it.
The final report is built from validated values and actual host receipts.
The tool transports a candidate JSON document to the prepared scope's validator.
Each `sources` entry must be one evidence ID string, such as
`{"resource_arn":"saved_workload"}`. Before a plan exists, invalid values return
a `setup_document_validation` receipt with `valid=false` and `changes_made=false`.
The same Task can correct that candidate. The backend still rejects wrong
context, unsupported fields and unevidenced values before configuration changes;
once a plan exists, a correction cannot replace it.
The prepared scope binds account,
workload, source revisions, current configuration and expiry. Retried or interrupted
operations preserve completed effects, and a controlled alarm transition is never
reissued to resolve an unknown response. A missing native workspace or unverified
workload remains a prerequisite for this automatic routing setup.

The card shows Discovering, Validating, Configuring, Testing and Ready, using the
same Task's activity events and retained execution status. A completed Task with
an unresolved setup error displays **Needs attention**. Its report includes
`setup-execution.json`, with the current stage and run/result references, as well
as the editable `setup-autofill.json`. A retry resumes the retained stage and
verification does not start another analysis agent.

Recovery retains the completed setup steps. Temporary alarm-history or collection delays are reconciled within the Task deadline. New instructions after the execution plan is fixed stop further steps and are acknowledged in the activity stream; they do not silently change an in-flight native operation.

If a Task fails while saving configuration, **Continue setup** checks its native
outcome before preparing a linked Task. This continuation is limited to a saved
plan that selected an existing alarm and whose configuration edit did not commit.
It requires the original Task to have stopped, its model usage to be settled,
its validation work to be closed (or never admitted by the frozen intrinsic
setup contract), and the configuration revision, source scope,
plan and absent edit receipt to match. Refusals, paused work, uncertain native
effects and changed ownership remain stops.

Repositories added to the Product after preparation can be recognized without
repeating discovery: all original source bindings and connections must still
match the complete saved digest, and the selected sources must belong to that
original set. Edited or removed sources fail this check. The continuation
records the current source digest; ordinary running Tasks retain strict source
checks.

The linked Task retains completed discovery, the original plan and native
operation keys. The failed Task and its unknown tool receipt remain available
for audit. The owner selects a fresh authorization duration; ordinary Task
admission and service budgets still apply. This action does not create a budget
or submit the alarm test during preparation.

API clients first read `GET /investigation/continuation` under the setup-drafts
prefix. Send its `prior_task_id`, `expected_revision` and `snapshot`, plus
`expires_at` and `reason`, to `POST /investigation/continue` with an
`Idempotency-Key`. Submit the returned prepared request through `POST /v1/tasks`
using its returned Task key. Retain both keys when a response is lost. A normal
prepare cannot discard an unfinished execution journal. Other interrupted
phases require their existing native reconciliation before continuation.
