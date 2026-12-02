# Native delivery lineage export (EI-S04)

**Status:** code-only producer and emitter callable; not evidence of a running emitter,
configured Evidence Lake access, or completed live acceptance. This is the native
delivery-history slice of [the lineage v1 contract](../../docs/engineering-insights/lineage-schema.md#3-entities-and-fields).
It does not collect external tracker history, usage, or reports.

## Source and authority

The Gateway owns the engine tables and serves `GET /service/v1/insights/export`.
This is a separate IAM-authenticated service route, not an agent-accessible
`/internal/v1/*` route: the internal-plane guard forbids direct access to
orchestration state. It does not grant operator approval or mutation authority.
A service identity needs `internal:insights:lineage-export`, a current Product/Project
delegation with `product:read` and the `adp.delivery` source grant. The distinct
`tenant-reconciliation` stream requires the separate
`internal:insights:lineage-reconcile` capability and cannot be accessed by a
Project delegation alone. A missing or revoked grant is denied, including if it
changes while a page is being prepared. The Product–Project relationship must
also remain active; its identity and revision bind the cursor and are checked
again before returning a page. There is no write verb on the route.

Specify `product_id` and `project_id` together for the Project stream, a `limit`
between 1 and 500 (default 50), and an optional opaque `cursor`. The response
includes `schema_version: lineage-source-v1`, `tenant_id`, `project_id`,
`source_stream`, `policy_revision`, `items`, `next_cursor`, `high_watermark` and
`complete`. The cursor binds the scope, page size, policy revision and frozen
source snapshot; snapshots expire after 15 minutes. Use the returned cursor
unchanged until `complete`. A missing service operation returns 403; a write verb
returns 405; invalid scope or limit returns 422; expired/incompatible cursor
returns 409; unavailable source returns 503. Only the Gateway reads engine
tables. It uses short-lived operational snapshot rows for stable pagination;
this endpoint offers no table-writing operation to a client.

The source retains flow and node context, decisions, executions, individual run
reports (including task-board snapshots and attempt receipts), PR bindings, and
recorded actions. Source events keep their original dates and source identities;
the emitter does not derive historical Product membership from today's binding
or reconstruct earlier attempts from a final task board. A PR binding is not
proof of merge, and a merge is not proof of deployment. Deployment and test-run
lineage require authoritative action details; when those details are absent,
the source fact remains but no typed deployment or test-run record is invented.
Availability of those details in retained live engine actions has not been
verified by the synthetic closed-story fixture.

Native `deployment_verification` actions use `detail.deployment_receipt`.
Only delivery-complete, non-documentation receipts with physical targets map
to successful Deployment records. The receipt's operation key supplies the
deployment ID; the action's source identity is retained. Native receipts do not
provide a friendly environment label, so `environment` contains a canonical
JSON array of their physical target identities (provider, account, region,
resource kind and resource ID), sorted and deduplicated without observation
metadata. No `test` or `prod` label is inferred. The deployed revision stays in
the retained source receipt; it is not promoted to a governed release ID.

## Admission and replay

The Insights `emit_page` callable is **default-off** and receives an HTTPS source
client and the existing Evidence Lake S3 admission client from its owner. It maps
applicable source facts to the checked-in v1 Story, Task, Commit/PR, Deployment
and Test Run schemas. Project records and immutable source facts live under
`lineage/v1/tenant=<tenant>/project=<project>/`; the tenant-only reconciliation
stream stores unresolved Project identity under
`lineage/v1/tenant=<tenant>/quarantine/unbound/` with
`unresolved_project_identity` as its reason. These are *illustrative key
patterns*, not provisioned resources. Product/Project membership must never be
inferred from a repository or an issue comment.

For each page, the emitter admits source facts, quarantines unbound facts,
admits typed records, writes an immutable day-partitioned manifest with source,
record and quarantine counts, then conditionally advances the durable cursor.
The manifest precedes cursor advancement. Replaying identical source bytes
does not duplicate records; different bytes at the same source revision
conflict. Corrections with new source revisions append. A source 409 on an
expired cursor restarts bounded reconciliation from a new snapshot, without
silently skipping the old range. The manifests and tenant-only quarantine
counts expose history gaps; neither a manifest nor an admitted source fact
certifies that every optional typed record was available.

## Verification and ownership

The offline fixture (`modules/insights/tests/test_lineage_export.py`) exercises
closed-story schema fields, two attempts, replay, quarantined unbound facts,
manifest readback and failure before cursor commitment. Gateway route fixtures
exercise scope and denied/write verbs. These are synthetic checks, not a source
or storage readback from an authorized deployment. `SCN-ARCH-01` remains the
independent scenario contract for `EI-S04-AC01`, `EI-S04-AC02`, `EI-S04-AC04`,
`EI-S04-AC05` and `EI-S04-AC09`; the original live `EI-S04-AC03` belongs to
the separately authorized W1/L1 evaluation. The runtime, image and IAM remain
#8375-owned; no emitter pod, gateway S3-write restriction or daily S3 manifest
has been verified in a target here. An authorized operator must verify those
and reproduce `project → flow → node → task → PR → deployment` from S3 alone
before reporting live acceptance. Do not use fictional scope IDs as access
credentials or rollout targets.
