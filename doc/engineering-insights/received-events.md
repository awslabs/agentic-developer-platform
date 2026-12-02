# Received events

Product → Insights → Events lists records that have reached Insights storage for
the selected Product and project. The Product profile supplies source connections
and access. The view supports every received record type; it does not require a
story link or a predefined list of connector providers.

Rows show source, event type, original event time, receipt time, status, record
revision and receipt identity. Filters select source, event type and a receipt
window of 24 hours, 7 days or 30 days. The first page checks for new receipts every
30 seconds. Earlier pages stay on their snapshot until the user refreshes. A
changed snapshot or access decision invalidates its signed cursor.

## Storage and data flow

Connectors use PostgreSQL for collection and normalization. S3 is the durable
Insights store. The Events reader runs in the existing optional Insights worker
and reads these existing storage forms:

| Stored evidence | Events shown |
| --- | --- |
| Committed admission-v2 uploads | All normalized record types, including repository history, ADP runs/actions/reviews, tests, coverage, security and deployment records |
| Immutable pipeline manifests and Parquet | Received pipeline records across retained source revisions |
| Committed registry facts | Product/project and catalog context records grounded in the selected Product |
| Product-scoped usage facts | ADP usage/cost lines, including adjustments |

The reader verifies admission state, declared hashes, record counts and scope.
Uncommitted uploads, report attachment bytes and quarantined records are not event
rows. Repeated receipts for the same source record revision are deduplicated.
Receipt time comes from S3 storage metadata; it is distinct from the provider's
event time, including for historical backfills. Raw prompts, logs, credentials and
payload bodies are not exposed in the list.

This adds no database, queue, IAM permissions or source collector. Opening Events
does not grant collection consent or start a collection job. The view reports
received data, not every event that exists upstream. An empty result is explicit
and does not claim that collection or source coverage is complete.

## Access and API

The authenticated Gateway endpoint is
`GET /engineering-insights/v2/projects/{project_id}/events`, with `product_id`,
`start`, `end`, and optional `source`, `event_type`, `limit` and `cursor`.
It uses the existing private worker origin and story-reader activation flag.
The worker authenticates the forwarded owner session and checks current source
access. The Gateway rechecks Product membership, source bindings and native
lineage/usage delegation before returning rows or filter metadata. Revoked,
unlinked and inaccessible sources cannot be read. Responses are not cached.

Historical received-event access does not require a fresh collection observation:
an expired provider verification is distinct from revoked access. The Story trace
selector likewise keeps accessible stale repositories visible, and its explicit
Read action runs native source verification before reading the story. Neither
operation creates collection or export grants.

Reads are bounded to a 30-day receipt window, 100 rows per page, 64 MiB of stored
input, 10,000 candidate rows, 1,000 object reads and a 25-second worker deadline.
Exceeding a bound returns an explicit error instead of a truncated success. This
receipt-based reader avoids a second event ingestion path; a larger retained
volume can later use an index built from the same receipts.
