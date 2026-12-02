# Incident response

Sources: [AWS autonomous incident response][incident], [webhooks and executable
examples][webhook], [CloudWatch alarm events][alarm-events], and pinned AWS
[direct-alarm][direct-sample]/[SNS][sns-sample] samples. Checked 2026-11-23.

## Prepare the selected Product

Keep the existing Product's agent space. Use its selected environment and optional
repository/branch. Read `incident_setup` and `investigation_target` evidence.
Prefer the saved workload or a candidate matching the user's instructions;
clarify multiple unexplained candidates instead of selecting by list order.

Return `binding_id`, `workload_kind`, `resource_arn`, `telemetry_arn`, `reader_mode`
and existing `role_arn` from one complete candidate; cite its ID for every field.
Discovery pairs Product-tagged Lambda/ECS resources and logs by Workload tag.
Keep these identities together. Tags and saved setup still require live
verification; activation retains consent, binding and revision checks.

## Read code and live deployment

The host supplies the inspection JSON schema and read limit. Use a real
`investigation_target` ID for deployment, alarms and reader queries. Repository
reads are pinned to the selected commit. With version 2, search paths for the
deployment component before traversing a large tree; narrow `path` to its module.
Follow `next_offset` for relevant content; excerpts are incomplete.

Follow CI scripts into Terraform/CloudFormation/CDK definitions and their
environment inputs to resolve this workload, telemetry and alarms. A README or
deployment journal alone does not establish the match. Compare the resolved
identities with live deployment reads. A Lambda digest or ECS task-definition
ARN alone does not prove the selected commit is deployed. Explain discrepancies
without substituting resources. A denial is missing evidence, not absence.

Return `working_notes` alongside inspection batches to retain resolved variable
values, file/commit evidence IDs and remaining questions across evidence windows.
Notes are your working interpretation; repository observations remain authoritative.

## Identify appropriate alarms

Match code-defined signals to the live account, Region, workload, namespace and
dimensions. Names alone are insufficient. Explain each alarm's operational
symptom; retain its ARN, metric/expression, threshold/evaluation, missing-data
behavior and delivery actions. Distinguish observations from inferred relevance.

The reader paginates [DescribeAlarms][describe-alarms] for metric and metric-math
alarms whose metrics all match this Lambda/ECS workload. Composite and AWS-managed
target-tracking alarms are excluded. Report empty, denied or incomplete coverage
precisely; never invent an alarm ARN.

[Target-tracking alarms][target-tracking] control scaling: a low-utilization
ALARM can be normal scale-in. Check metric, comparison and scaling-policy
relationship; never create/edit/delete AWS-managed tracking alarms. Prefer
evidenced application-impact signals (errors, latency, failures). Reuse suitable
alarms. Creating one requires explicit authorization and supported thresholds;
sample thresholds are not Product defaults.

## Capability settings and activation

Return `alarm_arns` from one complete `workload_alarms` item for the selected
workload; cite it in `sources.alarm_arns`. An empty list means no suitable alarm.
Optional `investigation_guidance` cites code or workload evidence. Automatic
enablement, maintenance windows and run limits remain ADP policy. The verified
host contract determines whether values populate a form or advance
[Task-owned setup](task-setup.md).

For version 2, inspect the selected `reader` before final values. Write guidance
using its verified APIs and exact scopes. `lambda:GetFunction` and
`logs:FilterLogEvents` do not imply broad log discovery or
`GetFunctionConfiguration`. Report denials; do not invent roles or broaden IAM.

AWS supports tickets, webhooks and manual incidents. Its samples use alarm →
Lambda → webhook or alarm → SNS → Lambda → webhook. CloudWatch also emits
EventBridge state changes; direct HTTP alarm actions are undocumented. Preserve
existing alarm actions. The [delivery reference](incident-delivery.md) covers
transport/signing. Webhook context uses title/description, priority and incident
reference, not arbitrary `data`. Keep secrets out of setup JSON. HTTP 200 means
queued. Never reproduce sample fault injection against a real workload.

## Observe actual results

ADP's EventBridge relay sends selected ALARM transitions through current consent
to the same executor as manual incidents. Supply the symptom and saved
workload/logs. Periodic prevention goals do not replace routing; console fields
require adapter support. Keep setup progress distinct from AWS progress.

The [AWS EventBridge integration][devops-events] emits outgoing lifecycle events;
incoming alarms need separate wiring. Collect the actual completion report and
retain its findings, hypotheses, mitigation proposals and access failures in the
same run. Healthy/ruled-out, Linked/Skipped and missing summaries remain explicit;
they are not fixes. No second analysis agent is required. Chat steering, resumption
and mitigation need tested adapters. Investigation does not authorize production
mitigation or an AWS Support case.

[incident]: https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html
[webhook]: https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html
[describe-alarms]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/APIReference/API_DescribeAlarms.html
[alarm-events]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-and-eventbridge.html
[target-tracking]: https://docs.aws.amazon.com/autoscaling/application/userguide/target-tracking-scaling-policy-overview.html
[devops-events]: https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-integrating-devops-agent-into-event-driven-applications-using-amazon-eventbridge-index.html
[direct-sample]: https://github.com/aws-samples/sample-aws-devops-agent-cloudwatch/tree/620602324f57118acf8e2c5690aaa3cc8f4324b9
[sns-sample]: https://github.com/aws-samples/sample-automated-incident-lifecycle-with-aws-devops-agent/tree/d0e0a1c8981ea26a8df57a89eb922bda1101bc56
