# Incident response

Grounding: [AWS autonomous incident response](https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html),
checked 2026-11-22. The setup host uses the existing ADP investigation adapter.

## Prepare this Product

1. Use the selected AWS environment and optional repository/branch. Keep the existing Product's agent space;
   do not recommend creating another space for a new incident.
2. Read `incident_setup` and `investigation_target` evidence. Select the saved
   workload by default, or a discovered candidate matching the user's explicit
   instructions. Multiple candidates without a clear selection need a concise
   note; an account or Region alone does not identify the intended workload.
3. Copy `binding_id`, `workload_kind`, `resource_arn`, `telemetry_arn`,
   `reader_mode` and, for an existing reader, `role_arn` from **one candidate**.
   Cite that candidate's ID for every value. Do not combine one workload with
   another workload's logs, invent role ARNs or grant wider access.
4. ADP discovery pairs Product-tagged Lambda/ECS workloads and log groups using
   their matching Workload tag. A saved target has setup provenance but may have
   expired access observations. Neither constitutes current native readiness.
5. Return editable fields. The normal ADP resource-selection API checks edits;
   resource verification and activation then use the existing owner consent,
   binding and configuration revision checks. Task completion alone does not
   save live configuration, enable automation or start an investigation.

## Investigate the setup with the Task tool

When `inputs.l5_setup.discovery.version` is `1`, `l5_setup.inspect` is available.
The model chooses reads by returning `{"inspect":[query,...]}` (up to three
queries per response, eight reads per Task). The host performs each read,
publishes a progress update and retains its evidence. Subsequent decisions can
use that evidence. Final output remains the typed `setup-autofill.json` contract.

Queries:

```json
{"kind":"repository_tree","path":"","offset":0}
{"kind":"repository_file","path":"infra/main.tf","offset":0}
{"kind":"deployment","target_id":"saved_workload"}
{"kind":"alarms","target_id":"saved_workload"}
```

Use only an actual `investigation_target` evidence ID for `target_id`.
Repository reads use the immutable commit resolved for the selected branch.
Directory and file reads return `next_offset`; follow it for relevant remaining
content. A partial file is an excerpt, not a complete inspection.

Investigate what matters for this deployment:

- Browse relevant infrastructure definitions, application entrypoints and CI/CD
  workflows. Follow a workflow's module/script references when they determine
  workload names, deployment targets, telemetry or alarms. Use the available
  read budget deliberately instead of reading unrelated files.
- Check the live selected deployment. Lambda evidence includes function state
  and code digest; ECS includes service counts and task-definition/deployment
  references. Compare these with the code. Repository configuration alone does
  not establish that anything is deployed, and a code digest or task-definition
  ARN alone does not prove a Git commit is deployed.
- Check workload alarms. The adapter covers direct Lambda error, throttle,
  duration and concurrency alarms, or ECS CPU/memory alarms. It does not cover
  composite, metric-math or every application metric. Report an empty result as
  no alarms found within that coverage, not no monitoring anywhere.
- Reconcile disagreements. If the selected code describes a different service,
  do not silently substitute another Product or resource. Explain the mismatch
  and leave unsupported values absent. A denied read means access is missing;
  it does not mean the stack is absent. Do not repeat the same denied operation.
- Summarize what was inspected, what is deployed, the applicable alarms and the
  precise remaining setup actions. Retain real error codes and evidence IDs in
  the Task notes. The UI keeps existing user edits.

The tool performs reads only. Resource selection, verification, activation and
event routing retain their supported ADP API contracts and current owner gates.
Do not claim that an inspection configured a webhook, created an alarm or
enabled automatic investigation. These require actual setup receipts.

## Enable and test the documented behavior

AWS supports manual incidents, ticket integrations and webhooks. This ADP path
starts a manual incident, after which AWS autonomously gathers evidence and
investigates. Automatic alarm/ticket routing is a separate integration and must
not be described as enabled by this setup. Do not substitute periodic prevention
goals for incident event routing.

For the native investigation supply a concrete symptom/question and the saved
resource/log references. AWS's console additionally documents incident time,
starting point, priority and name; do not put unsupported console fields into
ADP's typed request. Review actual native status, evidence, findings and access
gaps in the same ADP run. A healthy workload or ruled-out hypothesis is a valid
result; it is not a confirmed vulnerability or an incident that was fixed.

The AWS timeline can show hypotheses, current focus, metrics, tasks, mitigation
proposals and downstream authentication failures. Native AWS agents perform
the investigation; no second ADP analysis agent is needed. The setup Task's
progress stream is distinct from the subsequent native investigation run.

AWS also documents steering via chat, resuming a completed investigation on a
new message, correlation outcomes Linked/Skipped/Proceed, feedback and mitigation
actions. Do not claim these are supported in ADP until their adapters are enabled
and tested. Users choose whether to apply a mitigation; authorization to test an
investigation does not authorize production changes or opening a Support case.
