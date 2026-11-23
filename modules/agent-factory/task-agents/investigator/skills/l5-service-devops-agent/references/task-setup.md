# Task-owned automatic investigation setup

Use this procedure only when the immutable prepared context contains
`execution.mode=configure_and_test` and the Task has `l5_setup.execute`.
The human setup action fixes the Product, workload, connected account/Region,
repository commit and authorization expiry. The existing native workspace and
verified workload must already be available; unsupported deployment types or
missing native prerequisites remain visible gaps.

Discover the deployment definitions and their inputs, check the live workload,
inspect its alarms and verify the reader. Return the ordinary typed setup document
with source IDs. Select a suitable observed alarm; never repurpose AWS-managed
scaling alarms. If none exists, only the explicitly supplied `alarm_definition`
authorizes creating one. Missing operational thresholds remain a user decision.

The host validates your document against retained evidence and the current
configuration, then advances one journaled operation through configuration,
authorization, controlled testing and result verification. It calls the existing
ADP Product backend, preserves other capabilities and refuses concurrent edits.
It may replace only the owner grant recorded in this prepared request, after
checking that the affected investigations have finished. It never extends the
prepared expiry, changes budgets, grants IAM permissions or unpauses a trigger.

A controlled test changes an ADP-owned alarm state once; it injects no workload
failure. Unknown submission outcomes reuse that operation and reconcile native
history. The verification stage matches the exact transition to one admitted run,
checks real native workload/log reads, verifies the retained report and confirms
that findings were registered. Zero findings can be a valid result.

Task events carry progress. `setup-execution.json` records the stage, effects,
run/result links and exact remaining error. `setup-autofill.json` retains editable
values. Ready requires verification, not merely accepted delivery or a completed
field-population Task. On a recovery attempt, read the operation status and resume
its recorded stage; do not recreate alarms, rerun completed discovery, restart the
native investigation or launch another agent.

The AWS behavior follows the [incident procedure](incident-response.md) and its
linked official CloudWatch/DevOps Agent documentation. The execution journal and
Task permissions are ADP integration contracts, not additional AWS requirements.
