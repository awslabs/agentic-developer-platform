# Amend a grouped release activation limit

Grouped Context releases default to two activations, including failed and
recovery attempts. An operator with an explicit owner decision can extend one
campaign through `modules/agent-context/scripts/product-context-release.py`.
The extension does not dispatch a deployment, change IAM, waive release checks,
or establish live acceptance.

The existing private evidence bucket and its IAM controls authenticate who can
publish approval records and accept amendments. The JSON records the owner's
actual decision; an actor name or issue link is not independent authentication.
Do not fabricate authority from a release request. Retain the original decision
in the access-controlled operator record.

## Prepare the scoped approval

Read the existing ledger and retain its original bytes and S3 metadata. Prepare
an approval document using schema `product-context-activation-amendment/v1`:

| Field | Required value |
|---|---|
| `schema_version` | `product-context-activation-amendment/v1` |
| `amendment_id` | Unique operator decision identifier, letters/digits/underscore/hyphen |
| `ledger_uri` | Exact existing private S3 ledger URI |
| `baseline_revision`, `namespace` | Exact ledger values |
| `original_ledger_sha256` | Canonical digest of the complete original version 1 ledger |
| `activations_used` | Exact original entry count, zero through two |
| `prior_limit` | `2` |
| `additional_attempts` | Positive integer explicitly approved by the owner |
| `owner_approval` | Object with nonempty `actor`, private decision `reference`, and timezone-qualified ISO `approved_at` |

Canonical digests use the helper's `document_digest`: SHA-256 over UTF-8 JSON
with sorted keys, separators `(',', ':')`, ASCII escaping and no nonfinite
numbers. This differs from hashing pretty-printed file bytes.

Publish the approval as a distinct object in the ledger's private bucket using
the existing operator authority. Use a unique key, encryption and a conditional
create (`--if-none-match '*'`); retain the response and independently read it
back. Never overwrite an approval to change an accepted limit. Keep target
identities, approval documents, previews and acceptance receipts private.

## Preview and accept

Set the variables below from that verified private record. Preview is read-only:

```bash
python3 modules/agent-context/scripts/product-context-release.py \
  --amend-ledger-uri "$LEDGER_URI" \
  --approval-uri "$APPROVAL_URI" \
  --approval-sha256 "$APPROVAL_SHA256"
```

Check the original count, prior/new limits, approval digest and ledger ETag.
Accept that exact preview by adding `--accept-preview-sha256 "$PREVIEW_SHA256"`
to the same command. Acceptance conditionally updates the ledger to version 2,
preserving every activation and adding the approval URI/digest and preview
digest. Save the acceptance receipt and independently read back the ledger.

Every subsequent reservation reads and validates the approval against the
ledger URI, baseline, namespace and original history. Missing or changed
approval, stale previews, duplicate run reservations and an exhausted limit
fail closed. Unamended ledgers retain the default of two.

A repeated acceptance of the same preview returns `already_accepted` without a
write, even after later reservations. A conditional-write conflict or ambiguous
response requires readback and reconciliation; it never triggers an automatic
deployment or retry. Do not reset the ledger to obtain another extension.

Reconcile the story's stable acceptance criteria with the owner-approved limit
before activation. Keep the original requirement revision and decision in the
audit history. All image, migration, permission, budget, isolation, evaluation
and cleanup gates still apply. Legacy release scripts reject amended ledger
versions they do not understand; use the reviewed source supporting the
selected contract for subsequent recovery.


## A later owner-approved extension

Keep the current ledger and every earlier approval intact. A later extension
uses `product-context-activation-amendment/v2` with the same fields above and
one additional field, `previous_ledger`, containing the complete current ledger.
Set `original_ledger_sha256` to that ledger's canonical digest,
`activations_used` to its complete entry count, and `prior_limit` to its currently
verified limit. `additional_attempts` must come from a new explicit owner
decision. Its amendment identifier and decision reference must differ from every
earlier approval, and its decision time must not predate existing authority.
Do not manufacture an approval record while that decision is pending.

Publish a new immutable approval object and use the same preview/accept commands.
The preview now reports `product-context-activation-preview/v2`. Acceptance
writes ledger version 3 and preserves all activation entries; the new approval
retains the exact previous ledger, including its original approval reference.
Every subsequent reservation validates the whole approval chain. A changed or
missing earlier approval, altered history, stale current ledger, reused decision,
or incorrect prior limit prevents the extension. Verification is bounded to
16 amendments; no missing or oversized chain falls back to a default allowance.

A duplicate acceptance of the latest approved preview is read-only. An older
preview cannot replace a later amendment. The amendment only changes the
campaign's attempt allowance; deployments still require their original native
admission, accounting and release evidence.


## Final Gateway replica verification

A Kubernetes rollout can report success before its old pods disappear from the
Deployment selector. After the existing rollout wait, engine declaration waits
up to 120 seconds for the complete pod inventory to contain exactly the desired
replicas with no terminating pods. It rechecks the selected images, readiness,
Deployment generation and engine values; it does not omit old pods or restart
workloads again while waiting. Image, readiness and authorization failures still
fail immediately. Individual read commands have a 60-second execution bound.
A persistent inventory mismatch remains a failed declaration.

If a final observation fails after writes completed, retain the failed workflow
and its exact ledger reservation. Read back the complete installed release and
all registered writers before deciding on recovery. A read-only reconciliation
is not a successful workflow run or acceptance of the installed journeys; those
outcomes require their own evidence. Never blindly rerun a grouped activation.
