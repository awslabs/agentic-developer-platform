# Historical Task usage accounting

`HistoricalTaskUsageWriter` supports the audited recovery of a confirmed first
OpenAI Responses model operation whose exact usage was retained but not settled.
It is an internal adapter for the recovery orchestrator, not an API or permission
to retry a Task. The orchestrator must bind the original Task, grant, operation,
corrected pricing decision and complete original Redis inventory in its audit.

The adapter previews, writes and verifies the ordinary `UsageService` SQL receipt
and a usage-only event through `ChatLoggingService.write_usage_recovery`. It does
not change budget configuration, identity records, Redis, model records, Task
state or provider state. A prepared metering attempt must use its native receipt
recovery; this legacy adapter refuses to substitute for that protocol.

Historical attribution is explicitly labelled as reconstruction. The canonical
owner, sole primary team membership, team, department and tenant membership must
all predate Task admission and have no later recorded mutation. This relies on
the normal identity mutation paths updating `updated_at`; it does not assert an
original context snapshot exists. The plan retains the selected source fields,
their hash, and the exact immutable `ProjectRun`. Every original reservation
identity and accounting period must match. Missing, ambiguous or changed evidence
stops recovery. Preview and write reread the evidence, without modifying it.

The accounting date comes from the original model claim. Task admission, claim
and completion must fall on the same UTC date; ambiguous cross-day operations
are refused. Since the original monotonic latency was not retained, the event
labels latency as the difference between the second-resolution claim and
completion timestamps. Destination account, graph and persona metadata that was
not captured is not inferred from current settings.

SQL is written first using its existing receipt lock and native metering gates.
The tracker event preserves Product/Project/run attribution and tenant reservation
keys. The separate Task allowance has its own namespace and remains the recovery
orchestrator's responsibility; it is not inserted into tenant tracker scope
keys. S3 uses the normal conditional write, then an exact bounded readback.
Partial completion can be retried without another debit or provider call.
Conflicting SQL or S3 receipts stop recovery and are never overwritten.

`verify` raises unless the exact SQL usage row, settlement receipt and S3 event
are present. It reports tracker consumption as `not_observed`: publishing the
event is not evidence that the Lambda consumed it. Runtime acceptance must check
that separately. Use the normal configured accounting session factory; no
alternate database credentials or administrative write path is required.

For a stopped text Task whose original AWS Messages response was rejected by
ADP's response parser, `modules/gateway/scripts/reconcile-task-logged-messages.py`
supports exact native-log reconciliation. It accepts a complete signed-metadata
text response or an explicit empty `refusal` with zero output tokens. Input
usage still requires a verified price. The original account, region, provider
request, request digest, grant, time window and token counts must all match.
Preview precedes apply with the exact snapshot; the original Task stays stopped.
An absent detached-validation inventory is accepted only for the frozen text
contract with no tools, or the L5 setup persona with matching grants restricted
to `l5_setup.inspect` and `l5_setup.execute`. Neither exposes that executor. The
operation inventory must contain only model operations, and the accounting
transaction guards the validation marker's continued absence. Other tool grants
still require the native validation close receipt.

A provider refusal is a known outcome, not permission to resend the request.
Live Tasks retain its usage and stop with a provider-refusal message. Accounting
recovery preserves that stop reason, and retry eligibility refuses a Task with
such an operation even after settlement. It does not change model selection,
provider policy or budget configuration.
