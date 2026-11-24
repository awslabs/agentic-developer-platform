# AWS incident delivery implementation

Read this when implementing the ADP alarm-delivery adapter. The setup Task uses
the admitted host tools for owner-prepared configuration and testing; it does
not call AWS directly. Sources and examples checked 2026-11-23.

## Configure authenticated alarm delivery

AWS documents built-in ticket integrations and generic webhooks. Its official
[CloudWatch sample][direct-sample] uses a CloudWatch alarm action to invoke a
Lambda that signs and posts to the existing Agent Space webhook. Its
[incident-lifecycle sample][sns-sample] uses alarm → SNS → Lambda → webhook.
[CloudWatch also emits alarm state changes to EventBridge][alarm-events]; an
adapter may select exact alarms there without replacing existing alarm actions.
These transports have different event envelopes; validate the chosen envelope
and authenticated source. Do not invent a direct CloudWatch HTTP webhook action.

Reuse the selected Agent Space and delivery connection. The [webhook guide][webhook]
allows one generic HMAC webhook and one generic API-key webhook per space.
Capture a generated secret into the supported credential store at creation;
return only its reference. AWS does not return the secret again, including in
CloudFormation/CDK/Terraform outputs. Rotation retains the URL but invalidates
the old secret, so do not rotate an existing shared webhook just to populate a
form. Console instructions alone do not establish an ADP setup API: verify the
specific API model and response before implementing creation or rotation.

The documented incident payload is:

```json
{
  "eventType": "incident",
  "incidentId": "stable-incident-reference",
  "action": "created",
  "priority": "HIGH",
  "title": "Selected workload error alarm",
  "description": "Observed symptom, alarm/resource identities, incident time and investigation guidance"
}
```

`action` supports `created`, `updated`, `closed`, `resolved`; priority supports
`CRITICAL`, `HIGH`, `MEDIUM`, `LOW`, `MINIMAL`. The guide says only title,
description, priority and the incident reference reach the investigation agent;
`data` is accepted but its contents are not included in investigation context.
Put relevant alarm dimensions, actual incident time, resource identities and
user guidance into title/description. Keep signing time separate from incident time.

For HMAC, the guide's executable examples sign the exact UTF-8
`timestamp + ":" + payload` bytes with HMAC-SHA256 and Base64-encode the digest.
Send the same serialized payload with `x-amzn-event-timestamp` and
`x-amzn-event-signature`. API-key webhooks instead use `Authorization: Bearer`.
ADP's own signed incident-ingress format is a different contract: never reuse
its signature or request body against an AWS webhook endpoint.

Only the selected incident signals should admit work. ADP applies saved owner
authorization, maintenance windows and run limits. Persist event/incident
identity before delivery so retries keep the same identity; a later incident
must not be swallowed by a permanent per-alarm key. AWS deduplicates messages
and may correlate incidents as Linked/Skipped. Preserve those outcomes.
The samples' wall-clock-generated IDs, process-local deduplication and HTTP error
handling are demonstration choices, not durable ADP delivery guarantees.

Setup and acceptance must use the supported ADP API, shared by UI and CLI. Read
back the selected alarms, delivery rule/action and capability configuration.
Retain a real event receipt, native investigation identity and collected result.
An HTTP 200 from the AWS webhook means accepted/queued, not investigation success.
Test the delivery with an authorized isolated signal; do not reproduce the
samples' deliberately broken permissions or stress workloads in a real Product.

## Collect the actual result

AWS's [EventBridge integration][devops-events] describes **outgoing** investigation
and mitigation lifecycle events with source `aws.aidevops`. It does not by itself
connect incoming CloudWatch alarms. For a completed event, retrieve
`investigation_summary_md` using the event's Agent Space and execution IDs,
paginate `ListJournalRecords`, and select the matching `summary_record_id`.
Completion can omit that ID; an event is not the report. Route results to the
original Product and run, including Linked/Skipped outcomes, without starting a
second analysis agent.

[webhook]: https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html
[alarm-events]: https://docs.aws.amazon.com/AmazonCloudWatch/latest/monitoring/cloudwatch-and-eventbridge.html
[devops-events]: https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-integrating-devops-agent-into-event-driven-applications-using-amazon-eventbridge-index.html
[direct-sample]: https://github.com/aws-samples/sample-aws-devops-agent-cloudwatch/tree/620602324f57118acf8e2c5690aaa3cc8f4324b9
[sns-sample]: https://github.com/aws-samples/sample-automated-incident-lifecycle-with-aws-devops-agent/tree/d0e0a1c8981ea26a8df57a89eb922bda1101bc56
