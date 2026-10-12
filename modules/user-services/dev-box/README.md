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

## Controller operation path

An enabled policy must set a positive maximum lease in minutes before new
admissions; idle stop is optional, but if set must be positive. A successful
setup or explicit start records a new lease. Owners may report host activity or
assistant activity through `POST /cloud-desktops/{desktop_id}/activity` with
`{"kind":"host"}` or `{"kind":"assistant","busy":true}`. Assistant activity
never overwrites the host's activity. A busy report defers idle shutdown for
up to 15 minutes unless the maximum lease expires first. Reporting
`{"kind":"assistant","busy":false}` records consolidation completion. The
periodic controller queues a durable stop on inactivity or lease expiry;
pending lifecycle work delays the decision, and an accepted fresh heartbeat
cancels a not-yet-started idle stop. After provider intent begins, a new
heartbeat is rejected rather than promising the host will remain running.
Expired busy work is recorded as a timeout event, or as interrupted when a
maximum lease takes precedence; neither is silently marked complete.

Admission requires positive `BG_DEV_BOX_MAX_DEPLOYMENT_LIVE_BOXES` and
`BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_BOXES` alongside the deployment ID and an
enabled organization policy. These are deployment-wide bounds across tenants;
an unset bound denies new setup/start/replacement. The gateway serializes
admissions using a transaction-scoped deployment lock on PostgreSQL, and
counts pending operations and unverified stops against running capacity.
Keep the same deployment bounds in the controller environment so delayed
provider actions are checked against current capacity. A verified stopped
machine frees running capacity, but an unverified stop does not.

Cost admission also requires positive deployment-wide
`BG_DEV_BOX_MAX_DEPLOYMENT_STORAGE_GB`,
`BG_DEV_BOX_MAX_DEPLOYMENT_RUNNING_HOURS` and
`BG_DEV_BOX_MAX_DEPLOYMENT_BUDGET_USD`, plus organization policy values for
`max_storage_gb`, `max_running_hours`, `budget_usd`, and the approved EC2
instance-hour, disk GB-hour and snapshot GB-hour rates. Pending compute reserves
a full maximum lease; all reserved or retained storage reserves **24 hours** at
the larger approved storage rate. Admission refuses work if observed costs plus
these conservative allowances exceed either limit. These are estimates, not a
real-time AWS billing hard cap. Provider inventory gaps and unpriced resources
remain unknown, never zero-cost evidence; changing approved rates begins a new
observation interval instead of repricing unobserved history.

Authenticated owner status at `GET /cloud-desktops/{desktop_id}` includes
`infrastructure_cost`, with known estimates separate from reconciled billing,
an unknown total when provider coverage has a gap, retained disk/snapshot
obligations, pending cleanup and a sanitized policy reason. It never returns
provider IDs or model spend in that field. `GET /cloud-desktops/policy` reports
whether the smallest approved template can currently be admitted and, if not,
the denial reason even before an owner has a box; a different template can
still be denied separately at setup. Both reads require live owner membership.

The gateway's owner API records admitted operations; it never calls EC2 from the
request. The module release archive includes `controller/`, whose polling entrypoint
reads those same gateway database records and reconciles them against the exact
approved release and Terraform outputs. A controller runtime must install the
matching gateway package, mount the verified release manifest and outputs, set
`BG_DEV_BOX_DEPLOYMENT_ID` to that manifest's deployment, and run
`python -m controller.worker --manifest <approved-manifest> --outputs <verified-outputs>`
from the extracted module directory. The runtime principal must be authorized to
assume the release's dedicated controller role; the worker checks the account and
assumed role, refreshes the session, and limits its polling to its deployment.
Do not enable admission until that runtime has been deployed and observed. The
foundation deployment alone publishes the module archive but does **not** start
this worker or establish guest identity or assistant-profile readiness. Later
lifecycle actions and operator-owned cloud qualification remain separate checks.

Until guest revocation is implemented, the controller refuses a stop when guest
authentication has been enabled. Start refuses to act until owned workspace-disk
verification is integrated. Both remain visible as unknown operations with an
explicit error class rather than silently changing or losing workspace state.

When the verified controller release supplies an encrypted workspace policy, setup
records a stable volume client token before creation and does not succeed until
both the machine and its owned, compatible disk are independently observed.
Stop leaves that disk attached. Start verifies the recorded disk, encryption,
zone, size and attachment before starting the recorded machine. Replacement
requires a stopped old machine and an explicit request; the controller observes
its owned disk detached before launching a new machine generation and attaching
the same disk. A lost attach/detach response stays unknown until observed. Old
instance and disk records remain available for attribution and later release.
Guest admission remains suspended until the identity-fence callback is supplied
by the separate guest-identity implementation; an active guest without that
callback cannot be stopped or replaced by this worker.

## Explicit release and retention

Release accepts only an authenticated owner's explicit
`POST /cloud-desktops/{desktop_id}/release` request with an `Idempotency-Key`
and JSON `{"workspace_retention":"retain"}` or
`{"workspace_retention":"delete"}`. This choice is stored on the operation and
cannot change on idempotent replay. The worker fences guest access, then
terminates only recorded, ownership-verified machine generations. It keeps the
box reserved and the operation unknown while a provider result is uncertain.
For `delete`, it removes only the recorded owned disk after machines are
verified terminated, and records independent volume disappearance before
marking release complete. For `retain`, the disk and any recorded snapshots
remain attributed; a retained disk still counts against the policy capacity
limit after release. Owner-scoped `GET /cloud-desktops/{desktop_id}/resources`
shows retention and deletion state during recovery and after release. Neither
a provider acknowledgement nor a controller restart is proof of deletion.

## Assistant EC2 scenario and CI

The existing CLI uplift assistant suite includes E51, a two-owner Dev Box
setup/stop/start/replacement/release journey. It remains blocked unless the
private run configuration includes `dev_box_lifecycle` with `approved: true`,
the exact `platform_account` as `account`, the exact `region`, an approved
`template` and `profile`, and an `approved_budget_usd` within the harness's
configured daily limit. Do not select it without operator-approved spend and a
verified running controller. On-instance intent and operation IDs are journaled;
after a crash, reconcile and release recorded resources rather than submitting
another setup. The API-only journey does **not** assert live provider/SSM proof,
so even a successful local journey remains BLOCKED in the suite until #7217's
operator-owned qualification checks independent provider inventory, identity
fencing, retained cost and cleanup for the deployed revision. No CI job
provisions a cloud fixture. Module CI runs the gateway-mounted controller,
fake EC2/SSM lifecycle tests and the offline assistant harness in addition to
the release/image checks.
