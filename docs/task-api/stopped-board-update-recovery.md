# Historical board-update recovery

A stopped Task can retain an unknown `task_board.update` result even when its
requested batch could not commit. The historical worker failed closed after a
Gateway refusal, and its original tool receipt and Task failure remain intact.
An unknown result alone never permits recovery.

`modules/gateway/scripts/reconcile-task-board-update.py` handles one reviewed
historical contract: an unchanged board at the requested revision and a batch
containing a forbidden `blocked` to `validating` transition. The pinned historical
implementation validates the entire batch before writing anything. A committed
batch atomically advances the monotonic board revision and writes both its event
and report. A terminal Task version prevents any earlier in-flight transaction
from committing afterward.

The operator must provide the exact stopped Task, deployment tables and account,
historical workload and Gateway image digests, and a Gateway request observed in
the tool's execution window. CloudWatch identifies the original worker and the
Gateway implementation serving that window. ECR layers supply the independently
hashed source. The HTTP observation is **not an attributed receipt of the Task's
request** and does not establish the cause or absence of a write.

Preview verifies the original arguments, serial confirmed model response, tool
request hash and retained model input manifest. It requires confirmed stop and
queue acknowledgement, released execution capacity, settled model accounting,
closed completed validation jobs, and no publication. Complete consistent reads
must include every operation, native event and worker report. Events must be
contiguous through the terminal failure; every committed board revision must have
its corresponding report and agree with the current board. No report may match
the unknown batch. Preview rereads all inventories after image verification.

Apply requires `--apply` and the reviewed `--expected-snapshot`. It inserts one
separate audited closure under `BOARD_UPDATE_RECOVERY#…`; it never updates the
Task, unknown tool, failure, board, validation result, budget, or ownership grant.
The audit stores compact digests of full inventories, with a fixed size bound.
The transaction fences the selected model/tool, terminal Task/event, released
grant, and closed validation rows. It does not exceed DynamoDB's transaction
limit by adding a check for every historical operation. The native terminal state
and version fence prevents a late board transaction. Late model accounting also
increments the Task version, so it either conflicts with apply or invalidates the
retained basis afterward. Two complete reads and full-inventory digests check the
other evidence. Any later evidence change invalidates the read-side closure.
If evidence is missing or changes, obtain a fresh preview;
do not replace an existing audit or infer safety from an unknown result.

Use a private JSON request containing `account`, `region`, `requests_table`,
`authority_table`, `validation_table`, `task_id`, `reason`, `log_group`,
`gateway_request_id`, `worker_namespace`, `gateway_namespace`, `worker_image`,
and `gateway_image`. Use the ordinary deployment credentials and a new private
`--output` path for every preview or apply. Keep plans and native evidence out of
public documentation.

Only ordinary linked-successor eligibility consumes this audit. It still checks
current ownership, accounting, budget, deployment and admission requirements.
This procedure neither resumes the failed Task nor submits a successor. A new
Task and its independent checks must establish remediation success separately.
