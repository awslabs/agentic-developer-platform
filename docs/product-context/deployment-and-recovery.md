# Product Context grouped deployment

The [Product Context architecture](architecture.md) uses the existing Context
deployment units. [S12](https://github.com/aws-e/adp/issues/9801) owns compatible
release selection, migration ordering, installed qualification and recovery.

## Preparation: keep builds running and group promotion

`modules/agent-context/deployment-policy.json` holds **automatic full Context
deployment** while the Product Context stories are integrated. The deployment
selector reads this file from the trusted workflow revision, including the first
merge that installs the hold. Later unrelated image builds retain the hold.
GitHub Actions reports the selection as a successful decision to skip deployment;
it does not fail story builds. Gateway/frontend pipelines continue independently.

The image-build selector considers the entire push, including earlier commits in
a multi-commit push. It rebuilds Door for `adp-common` changes, ingestion for
pipeline or migration changes, and both for personal-context changes. Migration
image publication alone does not apply a database migration.

Existing guarded ingestion-only and DeepWiki-only promotions remain available:
they require exact candidate digests and expected current images. During the hold,
full manual/engine deployment requires a reviewed immutable source revision.
Existing target authorization and protected deployment environments still apply.
Providing a source revision does not itself prove compatibility of every image.

Pinned GitHub Knowledge sources keep the Product binding's exact commit, as
GitLab sources do. Deploy the Gateway bootstrap protocol before promoting the
ingestion image that advertises `revision_pins`. Older workers are refused for
pinned sources unless they already carry a native indexing plan for that exact
commit. Repository and installation checks still apply; a missing or different
commit never falls back to the default branch.

For a full dispatch while the hold is active, provide the reviewed source and
`release_receipt_sha256` (the SHA-256 of the exact private release JSON bytes).
The selected protected deployment environment supplies
`ADP_CONTEXT_RELEASE_RECEIPT_URI`, an S3 object URI inaccessible from public
documentation. Do not put the receipt, target configuration or image references
in workflow inputs. The preflight compares the fetched bytes with that digest,
checks the selected source and changed-path build closure, reads the exact
Context images from ECR and checks both migration heads before migrations or
writers run. The same verified Door and ingestion digest references are used
for the migration Job, Door deployment and ingestion workers. Skipping migrations
or overriding the ingestion image is forbidden in this path. Normal scoped
promotions remain separate; a grouped receipt cannot select them. Other
component source/digest entries in this preflight are release pins, **not**
proof of installed Gateway, task runtime, CLI or frontend versions. Installed
readback and acceptance remain required after deployment.

Before requesting a grouped dispatch, the authorized deployment owner must apply
and verify the reviewed `platform/automation-infra` role policies for the target.
The installed Context role needs `s3:GetObject` on the private
`product-context/release/` receipt prefix and `s3:GetObject` plus conditional,
AES256-encrypted `s3:PutObject` on `product-context/activation/`. This is **not**
the append-only `deployment-evidence/v1/` prefix; its write-once bucket policy
must remain unchanged. The installed Context role also needs its declared
`ssm:GetParameter` grant for `agent-context/ingestion-receiver-role-arn`. The
Gateway role needs only receipt-prefix read access, within its existing
permissions boundary. Verify the actual installed role policies and selected
target identity before dispatch; source Terraform alone is not installed access.

Under private, approved target configuration, place an immutable receipt JSON at
`ADP_CONTEXT_RELEASE_RECEIPT_URI` and pre-create a separate activation object at
`ADP_CONTEXT_ACTIVATION_LEDGER_URI` in the **same** private evidence bucket. Use
keys beneath `product-context/release/` and `product-context/activation/`
respectively; keep the latter URI fixed across the initial attempt and recovery.
Its initial JSON is `{"schema_version":1,"baseline_revision":"<approved 40-hex commit>","namespace":"agent-context","activations":[]}`.
Only an authorized owner seeds this object: the deployment role cannot create
or delete it, and its writes require the current S3 ETag and encryption header.
The role can conditionally replace the entire object, so this permission alone
does not make the ledger append-only or prevent an authorized role from resetting
it. Protect and audit this role and retain versioned private evidence. Confirm its bytes,
ETag and AES256 state with an authorized private readback before dispatch. A
missing object, stale ETag, partial write, third attempt or changed baseline
fails before migration, including when an earlier activation failed. Do not
publish target bucket names or ledger contents as public evidence.

The Context role verifies Door replicas and ingestion manifests after Context
migration, without touching the Gateway namespace. Only if that job succeeds,
the protected Gateway deployment role reads the same approved receipt from its
own `ADP_CONTEXT_RELEASE_RECEIPT_URI`, verifies the Gateway image and live
Gateway schema head, then applies the `adp-product-context-engines` ConfigMap.
The Gateway environment supplies `ADP_CONTEXT_AVAILABLE_ENGINES` with only
installed `search-v1`, `markdown-v1` and/or `scip-v1`. Structural declaration
requires a fresh digest-bound [runtime qualification receipt](../../modules/agent-context/docs/parser-isolation-acceptance.md#structural-engine-declaration)
and live isolation readback; a configuration flag alone is refused. The job rolls the main Gateway once, and uses a
UID-guarded container-only patch to add the reference to an installed optional
Chat listener or explicitly registered auxiliary Gateway writer. It does not
create an absent listener or change TLS, sidecars, or registration. The image
and declaration must match on every serving replica; a missing registered writer
fails closed. Normal Gateway deployments preserve this optional ConfigMap;
when absent, all engines remain disabled. Both protected environments
must bind the same receipt and target before attempting grouped activation.

The hold is repository configuration, not a new approval service or story file
allowlist. S12 releases it through a reviewed change to
`automatic_full_deployment: "enabled"` after the grouped release and its recovery
state are qualified. Do not use that switch to circumvent installed qualification.

## S12 final release and recovery obligations

Preparation of the hold does not close S12. Before its final rollout:

1. Record the exact source revision and immutable digest for every selected image,
   retained component and migration. Build any changed packaged dependency.
2. Verify compatible schema/readers/writers and apply required migrations before
   enabling writers. Existing newest-image fallbacks cannot serve as proof of a
   qualified grouped release.
3. Use the qualified S11 evaluator against the installed UI/Chat/CLI/MCP and worker
   paths, retaining genuine identity, revision, denial and cleanup evidence.
4. Rehearse destructive rollback/replay in isolated fixtures. Count all actual
   backend/worker activations, including live recovery, toward the maximum of two.
5. Preserve native source data and prior admitted evidence. Clean only owned
   evaluation fixtures under their established authorization; failed cleanup
   leaves acceptance incomplete.

The isolated recovery rehearsal compares immutable receipts before attempting
replay. A compatible recovery keeps both schema heads at the installed version;
an older image that requires a schema downgrade is not an authorized recovery.
It also compares source, prior-evidence, tombstone and encryption-state digests
before and after replay. This rehearsal is not a live rollback. W3 Chat creates
closeable owned sessions. Its browser records each server-issued ID immediately
in a private run/Product-bound sidecar, so a timeout or crash does not discard
ownership. Cleanup reloads these sidecars, checks Product scope, requests the
owner-scoped end route and waits for an `ended` readback. Pending or mismatched
sidecars and unsuccessful closes remain failed cleanup, not successful qualification.

No deployment, migration or AWS change is performed by these preparation tests.
Use the canonical [agent deployment guide](../adp-platform-deployment/deploy-with-agent.md)
for the applicable operational authorization and verification procedures.

## Recovering a queued Product source that never started

A queue delivery can fail before the worker creates its index run. The source
then remains queued, and a new native indexing request waits for it. The latest
completed run displayed on a source card may belong to an earlier attempt.

The contributor or Product owner can inspect the exact current attempt with
`GET /agent-context/assets/{asset_id}/indexing-recovery`. If
`can_cancel_unstarted` is true, explicitly cancel that attempt with
`POST /agent-context/assets/{asset_id}/cancel-unstarted`, supplying a stable UUID
`request_id`, the returned `attempt_id` as `expected_attempt_id`, and a `reason`
between 10 and 500 characters. These paths use the normal authenticated Gateway
API prefix. Keep the same request and arguments after an uncertain response.

The server locks the asset using the ingestion authority lock, rechecks Product
access and refuses if any index run exists for this attempt or it belongs to a
current native indexing operation. Native operations retain their own recovery
gates; this path only fences a legacy queue delivery. A successful
cancellation invalidates its callback grant and retains a signed audit receipt
alongside the previous source data. It does not replay a message, change costs,
claim worker cleanup, or cancel a started run. Inspect any old worker cleanup
separately. The source becomes failed and can then receive an explicit native
indexing request under the current configuration and admission gates.
