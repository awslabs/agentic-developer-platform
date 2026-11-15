# Stopped publication and a linked successor

A failed Task whose publication outcome is unknown remains failed. Its
`PUBLICATION#v1` and `change.create` receipts remain unknown, retain their
original contents, and never become replayable. An operator can record a separate
`PUBLICATION_RECOVERY#v1` audit under the narrowly reviewed historical contract
below. The classification is `stopped_without_visible_publication`.

This audit permits only eligibility for a distinct native linked successor. It
provides no old Task execution authority, no publication result, no completion
receipt, and no permission to resume the old continuation. Immutable Git blobs,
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

The new Task is subsequently submitted through ordinary Task admission. It has a
distinct ID and branch, reconstructs the retained proposal and scope, reruns
validation, and uses normal publication, completion and rescan paths. The old
candidate and its historical checks are not adopted as a successful new run.
The audit itself never starts a Task, publishes a branch or PR, triggers a scan,
merges a change, or claims that a finding was resolved.
