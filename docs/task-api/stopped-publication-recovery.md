# Stopped publication recovery

A failed Task whose publication outcome is unknown remains failed. Its
`PUBLICATION#v1` and `change.create` receipts remain unknown, retain their
original contents, and never become replayable. An operator can record a separate
`PUBLICATION_RECOVERY#v1` audit under the narrowly reviewed historical contract
below. The classification is `stopped_without_visible_publication`.

This audit is evidence for a separately authorized native recovery path. The
linked-successor path admits a new repair Task. The publication-only path below
instead admits a distinct Product operation for the already validated candidate.
The audit provides no old Task execution authority, no publication result, no
completion receipt, and no permission to resume the old continuation. Immutable Git blobs,
trees or commits can already exist; recovery does not delete them or attribute
their creation to this Task.

## Required evidence

The maintenance reader verifies the exact failed Task, runtime attempt, released
grant and its protected digest; confirmed child exit and queue acknowledgement;
complete native operation, event and closed validation inventories; retained
publication manifest integrity; and confirmed model usage and budget settlement.
The only unresolved operations can be the original publication and its one
matching serial `change.create` call. Completion preparation or any other
unresolved operation blocks recovery.

The original publisher's own deadline and worker liveness must have expired.
The failed Task's longer overall deadline is not the publisher deadline. A
correlated completion callback must identify the exact publication digest,
request and gateway pod, with the literal historical `OperationRefusedError`.
The reader retrieves the actual immutable ECR image and independently verifies
the eleven reviewed source-file hashes, rather than trusting the operator's
checkout or a supplied success label.

The historical proof mode is `reviewed_historical_synchronous_contract`. The
reviewed implementation awaits publication requests serially and the reviewed
GitHub Git and pull-request endpoints document synchronous responses. The
historical logger did **not** retain the exact provider HTTP status. Its broad
exception fallback could classify an unexpected response as
`OperationRefusedError`; some read paths could classify rate limits that way.
Consequently the audit records `provider_http_status: null` and
`no_effect_proven: false`. The gateway's observed HTTP 202 acknowledges its own
background operation and is not a GitHub response. This mode is an explicit
bounded historical evidence basis, not a universal proof that no network or
provider effect occurred. Prospective receipts containing failure diagnostics,
unexpected statuses, pending publications, transport errors or timeouts are
ineligible for this historical contract.

The canonical provider observer requests a repository-scoped token with only
contents, pull-request and metadata **read** permissions. Every GET rechecks
current owner, Product, source connection and repository-policy authority. It
requires the immutable repository ID and exact name, the original base revision,
an explicit HTTP 404 for the old Task branch, and an empty, completely paginated
`state=all` search for that branch's pull requests. Closed, merged or ambiguous
pull requests block recovery. Redirects, JSON null, wrong repositories, changed
bases, malformed pagination, unavailable credentials and uncertain reads never
establish absence. Repository and branch observations are repeated after the
pull-request search.

## Maintenance procedure

Run `modules/gateway/scripts/reconcile-task-publication.py` in the deployed
Gateway environment with its normal database, budget ledger, AWS and GitHub App
configuration. Use an actual current human owner credential accepted by the
public authentication dependency. The command reads the canonical Product result
and latest linked repair journal; it does not construct an owner from labels.

Keep the request, owner token, preview and receipt private, outside the repository.
The request has exactly these fields:

- `account`, `region`, `requests_table`, `authority_table`, `validation_table`,
  `artifact_bucket`;
- `task_id`, `product_id`, `project_id`, `result_id`, `artifact_id`, `attempt_id`
  (`null` for the original repair), `reason`, `owner_token_file`;
- `log_group`, `gateway_request_id`, `worker_namespace`, `gateway_namespace`,
  `worker_image`, `gateway_image` (both images pinned by digest).

Preview using a new private output path:

```sh
python modules/gateway/scripts/reconcile-task-publication.py \
  --request /private/recovery-request.json \
  --output /private/recovery-preview.json
```

Review the returned plan and its exact `snapshot`. Apply using a new output path
and that snapshot:

```sh
python modules/gateway/scripts/reconcile-task-publication.py \
  --request /private/recovery-request.json \
  --output /private/recovery-receipt.json \
  --apply --expected-snapshot "$REVIEWED_RECOVERY_SNAPSHOT"
```

Preview and apply both independently reread historical evidence, accounting,
current authority and provider state. The snapshot contains normalized stable
provider state, while immutable callback times and the audit creation time retain
their separate meanings. A changed snapshot requires a new preview. Apply adds
only the separate audit, with conditional fences over the terminal Task, exact
grant, publication, matching model/tool, artifact and closed validation rows.
Complete inventories are read before and after verification; they are not
truncated to fit DynamoDB's transaction limit. Repeated apply verifies the existing
audit and current visibility without changing it.

## Native successor boundary

The ordinary Product linked-retry eligibility reader validates the retained audit
against current native evidence and independently reruns canonical visibility and
current authority checks. A caller that omits this trusted observer is denied.
The same eligibility reader runs when the native linked-successor journal is
created; a previously displayed eligible state cannot authorize that mutation.
The existing chain, idempotency and latest-attempt rules continue to apply.

In this path, the new Task is subsequently submitted through ordinary Task admission. It has a
distinct ID and branch, reconstructs the retained proposal and scope, reruns
validation, and uses normal publication, completion and rescan paths. The old
candidate and its historical checks are not adopted as a successful new run.
The audit itself never starts a Task, publishes a branch or PR, triggers a scan,
merges a change, or claims that a finding was resolved.

## Publication-only Product operation

When the original repair completed its configured validation but stopped during
publication, its current human Product owner can select **Continue publication**
on the selected Continuum repair. The Product API accepts an empty JSON object
at the selected patch's `publication-continue` endpoint, with the existing
`attempt_id` when applicable. It accepts no caller-supplied success proof,
candidate replacement or validation result. This path creates no repair Task
and executes no model or validation job.

Admission requires an exact completed supported audit, the latest selected
repair, no rescan or merge effect intent, and an eligible stopped continuation.
An operator or security stop cannot be rearmed through this path. The service
independently verifies the retained manifest's bytes and ownership, the original
source and path scope, the frozen acceptance-to-check mapping, complete native
inventories and canonical turn/model records. Each latest configured check must
have passed for that exact candidate tree and source, with its original
cryptographically verified artifact and matching closed native validation job.
Input amendments, missing checks or changed evidence refuse admission.

The new `publishRetainedTaskChange` Product operation stores that private plan
and uses a deterministic operation ID bound to tenant and original Task. It
also receives a new bounded server continuation for the saved verification and
delivery choices. The old continuation remains blocked and is retained in the
repair's history. The old Task remains failed; its publication and tool receipts
remain unknown and unchanged. A repeated request returns the same operation
without extending its deadline or creating another send.

Before publication, the worker rechecks current owner, Product configuration,
source connection, repository policy and worker lease, rereads the retained plan,
and repeats canonical absence observation of the original Task branch and all
of its pull requests. It rereads the plan again before durably claiming the new
operation. The claim commits before provider mutation. Every provider request
rechecks current authority and the bounded lease. The new branch is
`adp-publication-<operation UUID>`; a preexisting branch or pull request under
that phase identity is refused, never adopted. The commit retains original Task
lineage and records the separate publication operation ID.

Successful publication and fresh provider observation produce a separate
`task-retained-publication-completion/v1` receipt, bound to the admitted plan,
original validation evidence and exact provider head. The original Task does
not acquire a Task completion receipt. Product observation revalidates the
retained evidence and phase receipt before exposing the published candidate to
the normal verification scan and merge gates. Automatic merge still requires
the saved delivery choice, current owner authority, requested security
verification and the repository's current checks and rules.

A claimed phase with an uncertain result becomes `unknown` and never republishes,
including after a worker interruption or lost reply. Safe prospective diagnostics
retain the failure stage, category and available HTTP status separately from the
immutable old receipts. They do not claim absence of provider effects. Public
status exposes the operation state and evidence counts, not the private manifest
or publication plan. Neither the historical audit nor a phase completion alone
claims that security findings were resolved; that requires the native
verification result.

## Prospective ref-creation refusal

An original Task can also stop with a durable typed `ref_create` / `refused` /
HTTP 403 diagnostic. This has a separate publication-only contract:
`task-stopped-ref-refusal-publication-v1`, stored at
`PUBLICATION_RECOVERY#ref-create-403-v1`. Select it explicitly with
`--contract ref-create-403` on the maintenance command above; the default remains
historical. The request fields and preview/review/apply procedure are unchanged.

The prospective reader requires the exact bounded GitHub integration-refusal
reason, request ID and accepted-permissions hint, and a correlated
`ProviderRequestError` callback. It verifies thirteen reviewed source hashes
from the immutable original Gateway image, including the diagnostic collectors.
The diagnostic is retained verbatim in the proof and transactionally fenced in
the original publication row. Pending publications, other errors, uncertain
transport outcomes, active publishers and changed native inventories remain
ineligible. New source implementations require a separately reviewed evidence
basis; operators cannot supply replacement source hashes.

Its classification is `ref_creation_refused`, with `provider_http_status: 403`,
`prior_git_objects: may_exist`, `no_effect_proven: false` and
`replay_permitted: false`. GitHub's accepted-permissions header describes endpoint
requirements; it does not identify the actual token permissions or establish
why that token was refused. The historical validator still rejects prospective
diagnostics. Generic linked-successor Task recovery does not consume this new
audit. Only the existing retained-publication Product operation can consume it,
with all current owner, source, accounting, retained validation and visibility
checks intact. No repair Task or validation job is repeated.

Before the first branch creation, both ordinary Task publication and retained
Product publication authenticate the complete source and candidate Git trees.
The `.github/workflows` subtree must be unchanged, and changes cannot replace
its ancestor paths. The prepared commit must match the validated tree, source
parent and exact publication message. Source, branch and all-state pull-request
absence are checked again before sending. When an unchanged workflow subtree
exists, a repository-scoped workflow-write token is used for that single exact
ref POST; it is never installed in a shared client or used for Git-object or
pull-request writes. A repository without workflows uses the ordinary contents
permission. Refusal or an uncertain response is never automatically retried.
