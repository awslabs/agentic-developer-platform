# Task-owned automatic investigation setup

Use this procedure only when the immutable prepared context contains
`execution.mode=configure_and_test` and the verified host capabilities confirm
`l5_setup.execute`. Return the typed setup document to hand off to the host
executor. The prepared scope fixes Product, workload, account/Region, repository
commit and expiry. Missing native workspace/workload prerequisites or unsupported
deployment types remain visible gaps.

Follow the incident discovery procedure and cite evidence IDs. Select a suitable
observed alarm, excluding AWS-managed scaling alarms. Creating one requires the
explicit `alarm_definition`; missing thresholds remain a user decision.

The host validates values against evidence and current configuration, then
journals configuration, authorization, controlled testing and verification through
the ADP Product backend. It preserves other capabilities and rejects concurrent
edits. Only the prepared owner grant can be replaced, after its investigations
finish. Expiry, budgets, IAM permissions and paused triggers remain unchanged.

A controlled test changes an ADP-owned alarm state once, without workload failure.
Unknown submissions reconcile native history in the same operation. Verification
matches that transition to one admitted run, confirms real native workload/log
reads, retains the report and checks registered findings. Zero findings is valid.

Task events carry progress. `setup-execution.json` retains stages, effects,
run/result links and errors; `setup-autofill.json` retains editable values.
Ready requires verified results. Recovery reads and resumes the recorded stage;
it must not repeat completed discovery, recreate alarms, restart the investigation
or launch another agent.

The [incident procedure](incident-response.md) links the AWS documentation.
The journal and Task permissions are ADP contracts.
