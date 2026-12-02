# emitter

Implementation is delivered by the corresponding Engineering Insights service or schema story.

`registry_adapter.py` is the scoped registry/context ingest library. `ProfileAPI`
reads the gateway's authorized `listChanges` and `getRevision` routes over HTTPS,
with caller-supplied current authorization headers. `RegistryAdapter` accepts an
explicit grant checker, approved catalog `readback(reference)` interface and a
durable emitter sink.
The grant checker must bind the authenticated publisher to the requested tenant,
Project and source, including nested qualified references. It is called before
readback and again immediately before each fact is admitted, including replay.
The sink's `admit(normalized_revision, fact)` must insert
atomically if absent and return the original fact when already present; its
`quarantine({tenant_id, project_id, source_event_id, reason})` retains reasoned
gaps. Do not substitute a process-local set or a non-atomic read-then-write.
Replays keep the original ingestion time, conflicting bytes cannot replace an
original fact, and mapping changes produce new normalized revisions. An expired
or missing historical revision is quarantined without current-value fallback.
The adapter never reads gateway tables or calls the current
Product endpoint to recreate an expired revision. Profile change IDs remain
the Product/Project record revisions; link versions, effective dates and exact
source references remain distinct. The mutable Profile progress/context overlay
is not emitted as an immutable snapshot.

`CatalogAPI.get_record(reference)` implements the reviewed catalog GET-by-ID
contract in [catalog-openapi.json](../../../docs/product-context/catalog-openapi.json).
Configure its HTTPS base as the catalog root, including `/api/v1/catalog` for a
public gateway or `/v1/catalog` for an HTTPS origin. It obtains current session
headers for each call and refuses redirects. Portfolio, Initiative and
Project-scoped Contribution paths are defined by that contract. The reader verifies tenant,
source, record ID and exact revision, plus Contribution Project and nested
qualified references. A newer current revision is not a historical replacement:
it raises `CatalogRevisionUnavailable("revision_unresolvable")`; missing and
expired records have reasoned failures as well. A normalizing reader can pass
these failures through to `RegistryAdapter.ingest_catalog`, which quarantines
them without admitting current content.

The catalog contract is reviewed, not awaiting another readiness approval.
The current-head `get_record` is unchanged and cannot supply original provenance.
For historical events, configure `CatalogAPI` with the authorized `product_id`
and pass the trusted catalog change ID to `readback(reference, change_id=...)`
or `RegistryAdapter.ingest_catalog(reference, publisher_id, change_id=...)`.
The client calls the mounted `/changes/{change_id}/revision` endpoint and verifies
the original event ID and exact subject reference. Without the Product or
change ID it quarantines an unresolved revision; it never substitutes a head.
Wiring a real producer of trusted change IDs into the emitter remains separate.
Until then, passing a bare record to admission quarantines it as unresolved.

The native registry mounts next to the unchanged L5 receiver under
`/engineering-insights/v1/projects/{project_id}/registry`. Authenticate with a
Gateway bearer token: `POST /products/{product_id}/ingest` accepts only an optional
`cursor`; `POST /products/{product_id}/catalog` selects an exact `reference` and
original `change_id`. Gateway `/auth/me` supplies the publisher and tenant, and
current Project/source checks precede source reads, writes and fact responses.
Repository references must match a current source binding. Native epic, story
and release references instead use the exact catalog change readback: Gateway
resolves the work item's provider ID and verifies its repository and owner
against current source authority. A work-item ID is not a repository ID.
`GET /products/{product_id}/facts/{source}/{mapping}/{revision}` returns a fact
only after its batch manifest commits. `GET /products/{product_id}/quarantine`
returns reason-only records to an authorized Project administrator.

If a source revision expires or cannot be resolved, ingest returns `409` with
`source_quarantined`; inspect the durable reason through the authorized quarantine
route, restore the immutable source revision, and replay from the unchanged
checkpoint. No partial page is published or acknowledged as a new cursor.

Profile page tokens are temporary scan state, not durable source revisions.
After a complete scan the checkpoint clears its token, so the next ingest starts
a fresh scan and discovers later changes while replaying existing facts safely.
An expired or invalid page token produces a reason-only durable quarantine and
`409 source_quarantined`, then conditionally clears the token. Retry from the
beginning; admitted facts and manifests remain intact, and no unread page is skipped.

Configure `INSIGHTS_GATEWAY_URL` (Gateway HTTPS API root), `INSIGHTS_PROFILE_URL` (HTTPS
Gateway API root, for example `https://gateway.example`, without `/v1/products`)
and `INSIGHTS_CATALOG_URL` (HTTPS catalog root);
existing L5 evidence bucket, KMS key and AWS region settings are reused.
`S3Admission` uses S3 conditional create/compare and checkpoint ETags so a restart
can replay facts committed before its cursor without overwriting history.

The v2 publisher routes under `/engineering-insights/v2/projects/{project_id}`
create bounded upload sessions, accept JSONL bytes only at the returned
`PUT` destinations, finalize to a single immutable manifest, and expose scoped
admission receipts and reason-only quarantine. Each session declares object
sizes, record counts, SHA-256 digests, schema `admission-v2`, source and policy
revisions, and an idempotency key; the server chooses all object keys. Create
and finalize require current Project/source authorization and reject nested
foreign references. Native `adp.profile` and `adp.catalog` records and references
are not accepted through external uploads; use the source-verified registry
routes instead. First finalize returns 201; an authorized committed replay
returns 200 and the same receipt, even after a lost response or expiry. The
15-minute, 100-object, 64-MiB, 10,000-record maxima can only be lowered in the
`UploadSessions` constructor. New sessions default off; set
`INSIGHTS_ADMISSION_ENABLED=true` only in an approved runtime configuration.
Disabling admissions leaves committed receipts readable. `S3UsageSink` binds the
existing `UsageAdapter` to the same conditional evidence bucket for scoped
immutable usage records and a cursor that advances only after verified readback;
the tenant-reconciliation stream has its own separate prefix.

Finalization conditionally stores the complete verified manifest in the session's
admitted state before publishing its immutable manifest object. This same state
record arbitrates revocation, expiry and quarantine: a terminal rejection cannot
become admitted, and a committed admission cannot become rejected. A restart or
overlapping finalizer recovers the committed manifest and receipt from durable
state, repairs a missing manifest object and removes staging only after commit.

This is a code/controlled-integration handoff, not a deployed service: the
runtime Dockerfile now copies the mounted modules and schemas; the owning
runtime/IAM/deployment node must still qualify scoped S3 and KMS permissions
before enabling it. No fixture grants, local S3 simulation or green unit test
establish live access.

The registry/Gateway integration checks mount the real Profile and catalog
routes with SQLite source storage, fixture authentication, a mocked provider,
and the process-shared conditional object store. They cover the default
50-item Profile page size, terminal-page crash/restart, new revisions after scan
completion, actual expired/invalid cursor responses, and native-work ownership
and revocation. Install the Gateway's development dependencies and the Insights
requirements, then run from the repository root (the keys below are test-only):

```bash
AWS_EC2_METADATA_DISABLED=true \
BG_TOKEN_SECRET_KEY=test-secret-key-do-not-use-in-production \
JWT_SECRET_KEY=test-secret-key-do-not-use-in-production \
PYTHONPATH="$PWD/modules/gateway:$PWD" \
python -m pytest -q -c modules/gateway/pyproject.toml modules/insights/tests/gateway_registry_contracts.py
```

Run the client unit checks from the repository root:

```bash
python -m unittest discover -s modules/insights/tests -p 'test_catalog_client.py'
```

The local gateway checks in
`tests/e2e/product_onboarding/test_i21_catalog_client.py` exercise real Portfolio
routes and database state with fixture identity and an in-process HTTP transport.
They establish exact readback, changed-revision refusal and membership revocation,
not publisher authentication, durable admission or live verification.
With the gateway's locked development dependencies installed, run from the same
repository root:

```bash
PYTHONPATH="$PWD:$PWD/modules/gateway" AWS_EC2_METADATA_DISABLED=true python -m pytest -q -c modules/gateway/pyproject.toml tests/e2e/product_onboarding/test_i21_catalog_client.py
```
