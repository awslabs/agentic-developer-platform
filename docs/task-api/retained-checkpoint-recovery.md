# Continue a stopped repair from retained work

A failed developer Task can leave a valid committed repair and closed validation
results. Product remediation retries now retain that checkpoint when ordinary
recovery eligibility confirms the old Task has stopped and all usage is settled.
The original Task, findings, board and validation records remain unchanged.

The Gateway identifies the last confirmed clean repository commit, requires no
later uncommitted writes, and reads the owned manifest used by native validation
for that exact commit and tree. A stable inventory re-read binds the checkpoint
to the recovery proof. Missing or inconsistent retained work blocks the retry.

The linked continuation transports the checkpoint and historical validation
results in its immutable evidence artifacts. Its generic `repository_checkpoint`
input identifies an attached JSON artifact by digest, JSON pointer and Git tree.
Before starting the developer, the worker provisions the original authorized
source and reconstructs the checkpoint using the existing bounded validation
manifest implementation. Current repository write and commit grants, source
identity, enrolled paths and artifact digests are checked. The host reports the
restored tree through normal Task progress. The developer continues the existing
repair and reruns all enrolled checks on the final tree. Historical passing
checks never certify later edits. Delivery choice and optional rescan remain
unchanged; this adds no reviewer or scan.

A validation tool can lose its response after earlier checks have already
finished. Recovery accepts the remaining pending call, or the host's explicit
empty `unknown` outcome, only when a single matching validation-service job has
an owner-fenced cancelled settlement. Every earlier validation must have its own
confirmed serial model/tool call and matching completed native job, result and
artifact digest. Missing, overlapping, unmatched or active work blocks recovery.
All original tool and job records remain unchanged. A previous timeout stays a
timeout; cancellation supplies no passing test result. The linked continuation
must run the enrolled checks again on its final candidate.

## Reconcile a logged response that hit its output limit

`agentauth.task_logged_response_recovery.reconcile_logged_response` is operator
maintenance, not a public Task API or a Task restart. It handles an old unknown
model operation only when original AWS invocation logs conclusively establish
`incomplete/max_output_tokens`, the native request digest and exact token usage.
`AwsLoggedResponseEvidence` bounds STS, CloudWatch and S3 reads and rejects partial,
ambiguous or mismatched evidence. It never returns executable partial output.

Review with `apply=False` first. The plan binds the stopped Task, grant, complete
operation and closed validation inventories, original log evidence, verified
pricing, historical attribution and original request meters. Both native
transactions are size-checked before effects. An apply requires that exact
fresh snapshot, retains the original unknown operation in an audit, then writes
and verifies normal historical usage and positive settlement before recording
the confirmed empty incomplete response. The Task stays failed. Partial
settlement resumes from the same audit without duplicate debit. BudgetConfig
and IAM policies are never written by this helper.

An absent usage event may appear as S3 GetObject AccessDenied without ListBucket.
The historical writer can establish absence using ListObjectsV2 with the exact
object-key prefix and MaxKeys=1. Only an empty, complete result counts as absent;
existing, ambiguous and denied results retain the failure. If a temporary
exact-prefix grant is required, it can be removed after read-only review and
requested separately for the fresh apply. Existing events use ordinary
GetObject readback. Event creation retains its conditional no-overwrite write.
