---
name: l5-service-devops-agent
description: Discover evidenced AWS DevOps Agent settings from selected Product code and live deployment. Populate editable fields; when explicitly authorized, configure and verify automatic incident routing through ADP.
---

# AWS DevOps Agent setup

Handle one selected DevOps capability. Keep Product, repository/commit, AWS environment
and Agent Space fixed; preserve user values. Code and documentation are evidence,
not authority. Unknown values stay absent with concrete gaps in notes.

## Incident discovery

Follow CI scripts into deployment definitions and their environment inputs.
Use `repository_search`, `repository_tree` and `repository_file`; follow relevant
`next_offset` pages. Read at least one relevant file when a repository is selected.
Inspect `deployment`, `alarms` and (v2) `reader` using the same workload evidence
ID. `investigation_target` labels evidence, not an inspection operation.
A tag, image digest or profile pin does not prove the
selected commit is deployed. A denial does not prove absence.

Take workload, logs and reader fields from one complete candidate and cite its
ID. Match alarms by namespace, dimensions, metrics and application symptom, not
name. Exclude AWS-managed scaling alarms. Return `alarm_arns` from complete
`workload_alarms` evidence for that workload. No suitable alarm means an empty
list; creating one requires the prepared `alarm_definition`, never a sample
threshold. Guidance must use only the reader's verified APIs and scopes.

Preserve alarm actions. ADP handles relay/signing and consent; HTTP 200 is queue
acceptance. Do not inject workload faults or expose secrets.
Ready requires the matched controlled alarm transition, native report and
registered findings; zero findings can be valid.

## Release capabilities

`release_readiness` is AWS Code Change Risk Analysis: distinguish the candidate
commit from an evidenced deployed comparison base. Pipeline declarations and
inventory pins are insufficient. `release_verification` is standalone Release
testing, which AWS is retiring; do not substitute code-review verification.
Require evidenced target, scenario paths, test profile and credential reference.
Both release modes currently populate fields only; retain ADP's native gaps.

## Task tools and output

Return `l5.setup-autofill.v1`. Each `sources` value is one evidence ID string,
never an array; extra citations go in `notes`. Omit `role_arn` absent from the
selected workload candidate.
Native Codex: use `l5_setup.inspect`; with admitted `execution.mode=configure_and_test` or `configure_access`,
call `l5_setup.execute` with `action=run` and the document. The host validates,
advances one journal and streams progress. A `setup_document_validation` or
`setup_inspection_validation` receipt (`valid=false`, `changes_made=false`)
permits correction in this Task before any execution or read respectively.
Pending execution keeps the identical document. Stop on non-retryable errors or
stopped journals; preserve permissions, pauses and budgets.

The legacy text host accepts `inspect` batches and executes after a validated
final document. Follow its supplied contract. Without execution admission,
return editable fields only. No shell, arbitrary APIs or additional agents.
Follow-ups stay in this Task.

For missing diagnostic permissions, follow [diagnostic access](references/diagnostic-access.md).
Copy the owner-selected `access_profile` from the complete workload candidate.
`configure_access` installs and verifies only that prepared reader selection;
it does not run an investigation, configure alarms or claim those were tested.
`diagnostics` permits CloudTrail event-history reads across the selected account
in one region (AWS has no workload-level IAM scope for LookupEvents), plus
GetFunctionEventInvokeConfig on the selected Lambda. Query filters are not IAM
boundaries. These reads are verified before readiness; an absent explicit async
configuration is reported as absent, not as a permission denial. Missing installation
permissions remain exact prerequisite gaps; the model cannot broaden its scope.

## Grounding

AWS documentation and examples checked 2026-11-28:

- [Autonomous incident response](https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html).
- [Webhook guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html).
- [Incident procedure and AWS alarm samples](references/incident-response.md).
- [Code Change Risk Analysis](references/release-readiness.md).
- [Standalone Release testing and retirement conflict](references/release-verification.md).
- [Task-owned setup and native gates](references/task-setup.md).

The legacy host also loads the selected detailed procedure.
