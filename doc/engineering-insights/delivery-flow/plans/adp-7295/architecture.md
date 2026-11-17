# First-release implementation approach

Scope confirmed on 2026-11-16; detailed backlog publication authorized and recorded on 2026-11-17.
Code baseline: `768d7adc6203c6e9228448114c12a72d3b73d0c4`.

The outcome is a working **Refresh → collected pipelines → Product Insights**
path for managed GitLab and Jenkins. A user should not need to launch a container,
type a grant identifier or run a publication script after pressing Refresh.

## Reuse and changes

1. Product Profile remains the connection registry. Extend the existing grant,
   delegation and broker path to recognize the managed GitLab connection already
   used for discovery. Keep the credential in its native owner; authorize the
   exact Product, Project, home, repository, binding generation and current human
   membership. Jenkins keeps its existing registered credential path.
2. Keep the existing two-source collection request and job records. Add the
   smallest automatic pickup path for admitted jobs in the registered cell.
   Pickup cannot accept a caller-supplied database, role, source URL or tenant.
   Reuse existing claim/renew/finish leases and fences. Idle pickup does no source
   collection; only a human-admitted refresh creates work.
3. Keep actual upstream DevLake extractors/converters and native provenance.
   Both providers' supported pipeline records become `CICDPipeline` data. Export
   from committed, sealed cell batches under current authority. Do not read
   Gateway/engine operational tables as an analytical dataset.
4. Add one pipeline publication path in the Insights module: immutable input
   references → pipeline Parquet → manifest and conditional visible pointer.
   Reuse the immutable-write, conditional-update and recovery techniques from
   `results_publisher.py`. Its business-context `facts` and actual-charge
   requirements are specific to that existing view: pipeline history must not
   manufacture cost facts to satisfy them. Keep the existing business view intact.
5. Add a bounded Insights-owned DuckDB reader and narrow Gateway adapter. Query
   only server-resolved, authorized manifest objects with fixed SQL and bounded
   workers. Authorization is current at request admission and response release;
   a published snapshot or cached cursor is not continuing access authority.
6. Add pipeline history and Refresh within the existing Product Insights page.
   Labels show source and selected scope; technical grant/cell identifiers stay
   out of the normal user flow. Retain the existing connection-setup experience.

The collector remains Go. Pipeline publication/query code belongs in
`modules/insights/`; Gateway owns its native auth and Product routes, and the
frontend owns presentation. Use the existing optional infrastructure roots and
owning deployment entry points. Add only the runtime wiring these capabilities
need; avoid a new orchestration system, general ingestion framework or wholesale
move of working POC files. Python query workers are bounded and isolated from
Gateway request execution rather than running arbitrary analytical SQL there.

## Proposed pipeline contract

The implementation will add a canonical versioned schema under
`modules/insights/schemas/`. API paths and fields in this section are proposed
deliverables, not existing interfaces.

`GET /engineering-insights/v1/projects/{project_id}/pipelines` requires
`product_id`, a UTC start/end window no longer than 30 days, `limit` (default 25,
maximum 100), and an optional opaque cursor. Cursor scope includes the actor,
Product, Project, selected sources, window and immutable dataset version; a
changed window or foreign cursor is rejected. Sort by start time descending and
then stable provider/connection/scope/native identity. Missing start time sorts
last and is never silently assigned the collection time.

Successful response keys:

- `schema_version`, `product_id`, `project_id`, `dataset_version`, `as_of`;
- `window`: `start`, `end`;
- `coverage`: `status`, `reasons`, `sources`;
- `items`, `next_cursor`.

Each item carries `provider`, `source_name`, `native_id`, `url`,
`started_at`, `finished_at`, `duration_seconds`, `status`, `result`,
`original_status`, `original_result`, and an opaque `source_ref`. Nullable
source fields remain explicit nulls; preserve DevLake normalization and original
values. Native links must match the authorized provider host; do not render
arbitrary URLs supplied by unrelated records.

Use 401 for an absent session, indistinguishable 404 for inaccessible or missing
scope, 422 for invalid query input, 409 for an invalidated snapshot/cursor or
incomplete publication, and 503 for a disabled or unavailable pipeline service.
An empty, valid completed window returns 200 with an empty list and the qualified
coverage state. Browser empty, unavailable and failed states must be distinct.

Refresh reuses the existing human-only collection endpoint, idempotency key and
Profile revision check. A narrow preparation/read adapter supplies authorized
source choices and current grant state to the frontend. Existing grants may be
reused only while current; expired or absent collection consent requires an
explicit user grant action through the existing grant API. Refresh cannot
silently widen scope, renew a revoked grant or create scheduled collection.

## Bounded completion and honest coverage

Retain exactly two providers, at most five pages per source (including detail
reads), the existing 30-minute job deadline and one active job per cell. Provider
request limits, row/byte limits and unknown fields must fail visibly.

The current collector fails when a page budget prevents complete traversal.
Preserve that behavior: do not publish a partially sealed batch, advance its
checkpoint, or convert a failed refresh into success. Keep the last good dataset
visible if still authorized and show its age plus the failed refresh reason.
An admitted window can legitimately contain zero records; proving that is
different from failing to read the source. No full-provider population claims
may be inferred from the selected window.

Deduplicate by tenant/Project/cell/provider/connection/scope/native identity and
source revision. Replay of the same sealed input preserves record counts and
does not replace a newer publication. Mutable pipeline status is versioned;
latest state selection uses source revision/generation, not arrival order.
Cancellation, grant revocation or a changed binding denies further collection
and publication. History can remain retained without remaining readable.

## Delivery and verification ownership

All seven stories have a concrete code or live completion boundary in their
bodies. S3 supplies automatic pickup and the collection-stage verification
command; S4/S5 extend that command for publication/query; S7 supplies final
browser/source reconciliation. Evaluation issues only run those implemented
checks and report defects to the owning story. No evaluation invents a new
harness or reopens the old 48-hour POC campaign.

Native login, fresh source grants, Jenkins fixture availability and exact
development deployment configuration are live prerequisites owned by the
Product owner and delivery operator. They are recorded separately from code
readiness. No unavailable fixture may be replaced with a mock and reported as
live acceptance. IAM changes remain coordinator-owned; retained resources must
be imported and freshly planned before any apply.

Gateway and Insights main-branch merges can launch their existing deployment
workflows. The agreed per-wave readiness gates cover those effects. Use the
automatic release evidence and avoid separate per-story manual rollouts.
The default-off connector/collection flags and module admission remain effective
at pickup, execution, publication and read; independently disabling the optional
runtime does not require removing native GitHub/GitLab integration.

## Relationship to the wider Insights views

The merged [view catalogue](../../../views-and-metrics.md) and
[source capture catalogue](../../../data-capture-catalog.md#41-reuse-the-existing-adp-lineage-structure)
define later analytics and the existing ADP lineage reuse boundary. This release
retains scoped, versioned source references behind each pipeline row. DevLake
owns normalization; ADP lineage connects source evidence to work and outcomes.
Full DORA deployment/incident joins, requirements coverage and cost allocation
remain later bounded releases and are not extra acceptance for these stories.
