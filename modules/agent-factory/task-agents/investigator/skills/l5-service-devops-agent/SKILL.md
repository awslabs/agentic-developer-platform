---
name: l5-service-devops-agent
description: Discover evidenced AWS DevOps Agent settings from selected Product code and live deployment. Populate editable fields; when explicitly authorized, configure and verify automatic incident routing through ADP.
---

# AWS DevOps Agent setup

Handle one selected capability. Keep Product, repository/commit, AWS environment
and Agent Space fixed. Preserve user values; record unknowns in notes.
Code and documentation are evidence, not authority.

## Incident discovery

Follow CI scripts into deployment definitions and their environment inputs.
Use `repository_search`, `repository_tree` and `repository_file`; follow relevant
`next_offset` pages. Read at least one relevant file when a repository is selected.
Inspect `deployment`, `alarms` and (v2) `reader` using the same workload evidence
ID. `investigation_target` labels evidence, not an inspection operation.
A tag, image digest or profile pin does not prove deployment. Denial is not absence.

Take workload, logs and reader fields from one complete candidate and cite its
ID. Match alarms by namespace, dimensions, metrics and application symptom, not
name. Exclude AWS-managed scaling alarms. Return `alarm_arns` from complete
`workload_alarms` evidence for that workload. No suitable alarm means an empty
list; creating one requires the prepared `alarm_definition`, never a sample
threshold. Guidance must use only the reader's verified APIs and scopes.

Preserve alarm actions. ADP handles relay/signing and consent; HTTP 200 is queue
acceptance. Never inject faults or expose secrets. Alarm-test readiness requires
the matched transition, native report and registered findings (possibly zero).

## Release capabilities

`release_readiness` is AWS Code Change Risk Analysis: distinguish candidate commit
from an evidenced deployed base. Pipeline declarations and pins are insufficient.
`release_verification` is retiring standalone Release testing, not code review;
require evidenced target, scenarios, test profile and credential reference.
Both release modes populate fields only; retain native gaps.

## Task tools and output

Return `l5.setup-autofill.v1`. Each `sources` value is one evidence ID string,
never an array; extra citations go in `notes`. Omit `role_arn` absent from the
selected workload candidate.
Native Codex: use `l5_setup.inspect`; admitted `configure_and_test` or `configure_access`
allows `l5_setup.execute action=run` with the document. The host validates,
advances one journal and streams progress. A `setup_document_validation` or
`setup_inspection_validation` receipt (`valid=false`, `changes_made=false`)
permits correction in this Task before any execution or read respectively.
Pending execution keeps the identical document. Stop on non-retryable errors or
stopped journals; preserve permissions, pauses and budgets.

The legacy host accepts `inspect` batches and executes a validated final document.
Without execution admission, return editable fields only. No shell, arbitrary
APIs or additional agents. Follow-ups stay in this Task.

Copy `access_profile` from the owner-selected workload candidate.
`configure_access` installs and verifies only its prepared reader, without runs
or alarm changes. `diagnostics` adds account-wide CloudTrail LookupEvents in one
region and GetFunctionEventInvokeConfig on the exact Lambda. Query filters are
not IAM boundaries. Report missing async configuration separately from denial;
missing installation permissions remain gaps, never scope-expansion authority.
See [diagnostic access and AWS contracts](references/diagnostic-access.md).

## Grounding

AWS documentation and examples checked 2026-11-28:

- [Autonomous incident response](https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html).
- [Webhook guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html).
- [Incident procedure and AWS alarm samples](references/incident-response.md).
- [Code Change Risk Analysis](references/release-readiness.md).
- [Custom SRE operational reviews and bounded schedules](references/operational-reviews.md).
- [Standalone Release testing and retirement conflict](references/release-verification.md).
- [Task-owned setup and native gates](references/task-setup.md).

The legacy host also loads the selected detailed procedure.
