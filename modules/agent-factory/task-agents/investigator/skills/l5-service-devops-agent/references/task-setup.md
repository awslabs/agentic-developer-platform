# Task-owned automatic investigation setup

Requires prepared `execution.mode=configure_and_test` and admitted
`l5_setup.execute`. Return the typed document to the host executor. Product,
workload, account/Region, commit and expiry are fixed. Missing prerequisites and
unsupported deployments remain gaps.

Follow incident discovery and cite evidence. Exclude AWS-managed scaling alarms.
Creation requires an explicit `alarm_definition`; never invent thresholds.

The host validates values against evidence and current configuration, then
journals configuration, authorization, controlled testing and verification through
the ADP Product backend. It preserves other capabilities and rejects concurrent
edits. Only the prepared owner grant can be replaced, after its investigations
finish. Expiry, budgets, IAM permissions and paused triggers remain unchanged.

A controlled test changes an ADP-owned alarm state once, without workload failure.
Unknown submissions reconcile native history in the same operation. Verification
matches that transition to one admitted run, confirms real native workload/log
reads, retains the report and checks registered findings. Zero findings is valid.

Task events carry progress; `setup-execution.json` retains stages, effects,
run/result links and errors. `setup-autofill.json` retains editable values.
Ready requires verified results. Recover the recorded stage without repeating
discovery, recreating alarms, restarting investigations or another agent.

The [incident procedure](incident-response.md) links the AWS documentation.
The journal and Task permissions are ADP contracts.
