# Historical board-update recovery

A stopped Task can retain an unknown `task_board.update` result even when its
requested batch could not commit. The historical worker failed closed after a
Gateway refusal, and its original tool receipt and Task failure remain intact.
An unknown result alone never permits recovery.

`modules/gateway/scripts/reconcile-task-board-update.py` handles reviewed
historical contracts: a forbidden `blocked` to `validating` transition, or a
malformed evidence SHA-256 string rejected by the request schema. Each requires
an unchanged board at the requested revision and its own pinned historical
implementation and observed HTTP status. The schema proof recognizes only the
historical 64-character lowercase hexadecimal digest rule; unrelated schema
errors cannot use it. Both implementations validate before writing anything. A committed
batch atomically advances the monotonic board revision and writes both its event
and report. A terminal Task version prevents any earlier in-flight transaction
from committing afterward.

The same audited maintenance command also handles a stopped `task_artifacts.read`
with a malformed SHA-256 string. This separate contract requires an attached
input artifact with an immutable digest recorded on the admitted board, an exact
model-bound read request, and the original Gateway implementation that rejects
the digest before reading content. A valid-length digest, foreign artifact,
arbitrary read failure, or missing provenance cannot use this recovery. Its
separate `ARTIFACT_READ_RECOVERY#…` audit preserves the unknown tool output and
all ordinary successor-admission gates.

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

Current workers receive a request-bound, correctable rejection for malformed
board commands and invalid evidence hashes or pointers detected before a write.
The agent can read the board and artifact inventory and submit a corrected new
tool call. Existing reports, corrupt stored data, transport failures, and errors
after a possible commit still retain an uncertain outcome.

Artifact reads now return a request-bound corrective error for a mismatched
digest or invalid selector on verified immutable bytes. The worker verifies that
receipt, retains it as an artifact, and lets the same agent correct its next
call. Access refusals, corrupt evidence, failed artifact uploads, and unknown
journal settlement remain failures.

A stopped Task that committed after restoring a retained checkpoint may fail
before exporting a fresh validation manifest. Recovery can preserve that commit
only from the owned admitted input manifest, a confirmed clean restored-tree
receipt, bounded confirmed file writes, and a confirmed clean commit. The derived
manifest records this provenance separately from the ancestor artifact; the host
checks its Git tree during restoration. Historical validation does not validate
the derived commit, which still requires fresh checks before publication.
