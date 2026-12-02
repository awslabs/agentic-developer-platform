# Recovering a stopped initial board read

A historical worker treated the Gateway's successful `board_read` HTTP 200 as
an error because its client expected 201. The confirmed model response retained
its actual usage, but the following `task_board.read` receipt had unknown output.
The ordinary successor gate correctly refuses unresolved output and accounting.

Two separate maintenance operations close those obligations. Neither operation
resumes the failed Task or replays its provider/tool calls.

`modules/gateway/scripts/reconcile-task-board-read.py` verifies the stopped Task,
released capacity, empty closed validation inventory, unchanged initial board,
and exact serial model/tool binding. It reads historical worker/Gateway image
identities from CloudWatch and checks reviewed source bytes in their immutable
ECR layers. The HTTP observation proves which implementation served that time
window; it is explicitly not an attributed receipt of the missing Task output.

Apply inserts a separate audited read-only closure. The original unknown TOOL
receipt stays unchanged and unusable as runtime history. Only ordinary linked
successor eligibility consumes this closure, alongside its other requirements.

`modules/gateway/scripts/reconcile-task-model-accounting.py` separately verifies
the [documented historical pricing contract](bedrock-service-tier-accounting.md)
and the [ordinary usage writer's allocation evidence](historical-task-usage-recovery.md).
It persists exact positive usage to SQL and the canonical S3 tracker event,
verifies both, and conditionally settles only the original retained request
meters. Project settlement shares the ordinary receipt key, so a racing tracker
cannot double debit it. The independent Task meter keeps its original deadline.
No budget configuration, allocation, meter initialization, or gate is changed.

Both commands default to read-only preview and require a private JSON request
file plus a new private output path. Apply requires `--apply` and the exact
reviewed `--expected-snapshot`. Use the existing deployment's ordinary AWS,
accounting SQL, Redis IAM/TLS, and tracker settings. The accounting preview uses
a read-only PostgreSQL transaction. Keep full plans private: they contain the
original receipt and operation ownership data.

Apply the read closure first, then obtain and review a fresh accounting preview.
An interrupted accounting apply resumes its retained audit; it never replaces
the original model receipt until usage and all positive settlements verify.
After both operations, use the normal recovery eligibility and linked-successor
API. Verify the tracker consumer and subsequent Task results independently;
publishing the canonical event alone does not prove tracker consumption or a
successful successor run.
