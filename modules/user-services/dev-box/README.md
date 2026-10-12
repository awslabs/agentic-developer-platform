# Dev Box service contract (v1)

This module is the shared owner-host contract for #7368 and the provider,
identity, reconciliation and assistant-installation work that follows it. The
gateway owns the canonical database migration and authenticated admission at
`/cloud-desktops`; this module does **not** start an EC2 instance or ship a host
controller in this slice. Its independent deploy pipeline belongs to #7369.
The versioned example in `contract-v1.json` is a consumer fixture, not live
provider evidence.

## Decision: owner code and deletion

A Dev Box may execute the owner's tools only through a fenced machine identity
(#7371), not by inheriting gateway/controller AWS authority. The gateway stores
the owner-local user ID resolved from signed login and current membership, the
organization, and a server-configured deployment ID. No user-supplied owner or
deployment ID is trusted. An instance, volume, operation, event and usage record
carry the same scope and machine generation. The logical box remains after a
replacement; the instance generation changes, so an old device cannot act as
the replacement. A device reference is nullable until enrollment.

Deletion is asynchronous. An accepted `release` sets desired state to
`released`, leaves the observed state unchanged, and reserves the slot until
the provider reconciler has accounted for retained disks and finalized the
box as `released`. An unknown provider result is **not** success: an operation
in `pending` or `unknown` blocks another mutating operation. Provider retry and
unknown-outcome resolution belong to #7370. No admission response asserts
`ready`, `stopped` or `deleted`.

Disabling admission does not hide inventory or prevent an authenticated owner
from requesting stop or release. It denies setup and start; cleanup and
revocation remain possible while new allocation is paused.

For an operator-initiated rollback, run the gateway command
`python -m src.cloud_desktop.rollback --org-id <organization-id> --deployment-id <deployment-id> --policy-id <policy-id>`
from an authorized gateway runtime using its configured database connection. Replace
each placeholder with the exact approved policy identity;
`BG_DEV_BOX_DEPLOYMENT_ID` must match. The command locks that policy row and
disables admissions atomically. Repeating it is safe. It does not call Terraform,
destroy an instance, remove inventory, revoke an existing session, or delete a
retained workspace disk. Stop, release, owner reads and compatible provider
reconciliation remain available. The deployment manifest names a rollback
adapter, but the engine does not invoke that name automatically; an operator
must use the command until a reviewed controller and rollback integration exist.

## Admission and policy

The operator supplies `BG_DEV_BOX_DEPLOYMENT_ID` and an explicitly enabled
`dev_box_policies` row per organization and deployment; absence denies all
new setup and start operations. The approved `dev_box_template_versions` row
fixes the image/profile revision, instance size and disk size. The policy must allow that
size, disk and total live-box and running-box limits. Admission locks the policy
row, checks capacity and existing owner reservation, and writes the logical box,
pending operation and admission
event in one transaction. A non-released box consumes a slot, even if it has
not reached a provider. Until #7372 reconciles running capacity, every such
reservation conservatively consumes both limits. The database also enforces one
live owner reservation, one active operation per box and one digest per
owner/org/deployment/key.

`POST /cloud-desktops` accepts only `{ "template": "assistant", "profile":
"crew" }` plus a required `Idempotency-Key` header. Start, stop and release
are `POST /cloud-desktops/{id}/{action}` with the same header. Every mutation
returns HTTP 202 with `contract_version`, `desktop_id`, `operation_id` and the
operation's status. Read and poll routes return only the caller's scoped box.
Unknown or foreign identifiers return 404, rejected policy/quota/template
returns 403, and conflicting operations, keys or existing reservations return
409. Missing membership returns 403 before a reservation can be created.

Consumers must preserve the fixture's generation, template revision, status,
readiness/error class, resource retention and usage provenance. Cost records
represent infrastructure intervals and are separate from model accounting.
The gateway migration is the sole Dev Box schema authority; downstream stories
extend it rather than create competing schema heads. Before deploy, configure
approved private networking, IAM/image, size and budget through #7369 and obtain
operator approval. Actual two-owner cloud qualification remains #7217's work.
