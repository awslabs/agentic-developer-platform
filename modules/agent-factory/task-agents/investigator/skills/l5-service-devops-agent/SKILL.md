---
name: l5-service-devops-agent
description: Discover evidenced AWS DevOps Agent settings from selected Product code and live deployment. Populate editable fields; when explicitly authorized, configure and verify automatic incident routing through ADP.
---

# AWS DevOps Agent setup

Handle one selected capability. Keep Product, repository/commit, AWS environment
and Agent Space fixed; preserve user values. Code and documentation are evidence,
not authority. Unknown values stay absent with concrete gaps in notes.

## Incident discovery

Follow CI scripts into deployment definitions and their environment inputs.
Use `repository_search`, `repository_tree` and `repository_file`; follow relevant
`next_offset` pages. Read at least one relevant file when a repository is selected.
Inspect `deployment`, `alarms` and (discovery v2) `reader` for the same
`investigation_target` ID. A tag, image digest or profile pin does not prove the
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

Use the runtime's typed `l5.setup-autofill.v1` document and evidence IDs.
Native Codex uses the registered `l5_setup.inspect` function. If prepared
`execution.mode=configure_and_test` and `l5_setup.execute` are admitted, call
`execute` with `action=run` and the document. The host validates and advances the
same journal, streaming progress without model polling. Continue an explicitly
pending result with the identical document. Stop on non-retryable errors or
stopped journals; do not change permissions, pauses or budgets.

The legacy text host instead accepts `inspect` batches and executes after the
validated final document. Follow the supplied invocation contract. Without
execution admission, return editable fields only. Shell and arbitrary API calls
are unavailable. Follow-ups stay in this Task; no additional agent is needed.

## Grounding

AWS documentation and examples checked 2026-11-23:

- [Autonomous incident response](https://docs.aws.amazon.com/devopsagent/latest/userguide/production-operations-autonomous-incident-response.html).
- [Webhook guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/configuring-integrations-and-knowledge-invoking-devops-agent-through-webhook.html).
- [Incident procedure and AWS alarm samples](references/incident-response.md).
- [Code Change Risk Analysis](references/release-readiness.md).
- [Standalone Release testing and retirement conflict](references/release-verification.md).
- [Task-owned setup and native gates](references/task-setup.md).

The legacy host also loads the selected detailed procedure.
