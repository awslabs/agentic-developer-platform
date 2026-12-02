# Code-risk verification and operational reviews

The Product DevOps setup supports two additional bounded workflows alongside
its existing investigation capability. Their AWS contracts are distinct:

| Capability | Native AWS execution | ADP responsibilities |
|---|---|---|
| Code change risk analysis | Review a GitLab merge request; optionally build and test it in AWS's verification environment | Verify repository ownership, exact base/candidate commits, target-branch review policy, native repository association and budget; retain the native report and findings |
| Operational reviews | Run a custom SRE agent from an Asset and a dated TIME_BASED Trigger | Verify workload selection and read-only policy, admit one scheduled invocation, collect its report and verify the original schedule's retirement state |

These are grounded in AWS's [code-change review guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/code-change-risk-analysis-reviewing-code-changes.html),
[GitLab connection guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-gitlab.html),
and [custom SRE agents example](https://aws.amazon.com/blogs/mt/build-bespoke-operational-workflows-with-aws-devops-agent-custom-sre-agents/).
Code-review verification is separate from the retiring standalone Release Testing
capability. Operational reviews use custom agents, not the older prevention Goal API.

## Repository setup and reviews

The managed GitLab connector prepares a separate project-scoped provider bot
through `PUT /v1/products/{product_id}/gitlab/devops-code-review`. ADP's developer
bot remains separate. The native token stays in Secrets Manager; public API and
SQL records contain only intent and safe identity metadata. AWS owns token
self-rotation after registration. Expiry of ADP's original token prevents another
export and does not revoke the provider's rotated token.

For managed GitLab installations served under `/gitlab`, install and verify the
[optional root endpoint](../../../modules/source-control/gitlab/integration-endpoint/README.md)
before connecting the repository. The owner-facing binding API is
`.../services/devops/bindings/{binding_id}/code-review/gitlab`. It journals native
registration and association before each write. Its `/reconcile` route reads the
retained operation without replaying writes or re-exporting a token.

Select the MR candidate through the Product repository profile, inspect the MR,
and save the exact base/candidate selection. The target branch's
`.aws-code-review.yaml` determines review depth. Automatic native review triggers
remain disabled for this bounded path. Use the ordinary run API with
`capability=release_readiness` and the typed `code_review` options. A successful
native task status alone does not prove which tests ran or which revision passed;
the retained provider report must establish that evidence.

## Scheduled operational reviews

The Operational reviews card uses the existing verified workload. Its binding API
is `.../services/devops/bindings/{binding_id}/operational-reviews`. Create a named
read-only policy, then schedule one run with an explicit UTC time and allowance.
Only selected ECS/Lambda diagnostic reads are admitted. Each schedule is dated
and cannot recur indefinitely outside ADP admission. The existing worker broker
checks current owner consent and scope during background collection.

The selected UTC time anchors AWS's [flexible scheduling window of up to
30 minutes](https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_CronSchedule.html).
An active trigger without a linked task during that window is still waiting for
provider delivery. ADP keeps observing the same schedule and clears superseded
readback errors after a successful observation. If linkage remains unavailable
after the window, ADP reports that uncertainty and continues only within the
original deadline and poll allowance. It does not cancel or replay native work
because linkage is late. AWS also permits only [one invocation of a custom agent
at a time](https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-executing-custom-agents.html);
the documentation does not establish how overlapping scheduled firings are handled.

Configure all selected capabilities before granting access and starting runs:
changing a configuration revision invalidates the old consent scope. Custom
review collection follows the exact Trigger action and its same-ID
[Goal.lastTaskId](https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_Goal.html)
to the native Task and execution. The collector checks the admitted Agent Space
ARN, rechecks this link when collecting the result, and retains both native
records in the report. It does not rely on undocumented Task metadata keys,
titles or approximate timestamps.

An already-fired dated schedule can remain `Active` in AWS even though its
fixed calendar date has passed. AWS may reject an attempt to set it `Inactive`
because the old expression cannot schedule another occurrence. ADP records
`schedule_exhausted` separately when the exact original schedule's full flexible
delivery window has elapsed and its exact terminal task and execution are verified. A task
that finishes earlier remains collecting until that retirement proof is available.
The report records the window end and its 30-minute bound alongside the original UTC
anchor minute. The report
retains AWS's actual status and the matching trigger, Goal and task evidence;
it does not describe the trigger as paused or rule out delayed delivery retries.
Future, recurring, modified or unlinked schedules do not qualify. See the
[custom-agent schedule guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-executing-custom-agents.html)
and [Scheduler timing and syntax](https://docs.aws.amazon.com/scheduler/latest/UserGuide/schedule-types.html).

A temporary credential-broker timeout postpones observation within the original
deadline and poll allowance; it does not authorize a native call or mean that
consent was revoked. An owner can use the existing run reconciliation API for a
review stopped by an older worker, provided its original consent, configuration,
native identities and allocation still match. This queues only observation of
that run; it never creates another trigger or task or renews consent.

An expired review whose observation stopped can remain in history as `blocked`
or `observation_expired`. A separately authorized new schedule on the same review
can proceed only after a fresh read-only preflight verifies every such prior
invocation: its original deadline elapsed, all original SQL work settled, and
its exact retained Task/execution is terminal with a matching paused or exhausted
dated Trigger. An inactive Trigger with a running Task does not qualify. Missing
identities, changed scope, unknown outcomes and incomplete or excessive inventories
still block admission. The preflight uses the new schedule's current owner
authority, never reopens the old grant, and performs no native update or report
collection. ADP retains the proof on the new admission; all prior run states,
errors, deadlines, grants and results remain unchanged. The original budget
exposure is retained. Current consent, configuration and binding are checked again
after provider reads and before the single new native submission.

Both workflows retain ordinary ADP run history, Results and Findings. Offline
tests validate the integration boundaries. Installation and passing CI do not
establish live provider qualification; retain a real accepted run, native report,
registered findings and cleanup evidence for each capability before declaring a
deployment qualified. Budgets remain scoped to the Product's native DevOps
service; these workflows do not create organization-wide caps.
