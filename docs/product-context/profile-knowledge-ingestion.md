# Knowledge from Product profile sources

The **Automatically ingest product profile sources** switch lives in Product →
Knowledge → Product Context Setup. It is **off by default**, including for existing
Products whose configuration predates this feature. Only a Product owner or
platform administrator can change it. Enabling it also requires current Product
team membership, so background work can recheck the approving member without
retaining administrator privileges. Administrators can always turn it off.

Saving it on includes eligible repository sources already attached through the
Product's projects. The existing ingestion scheduler discovers later additions.
GitHub and GitLab use their existing Product connections. Individual bindings can
be excluded in the source checklist. Turning the policy off stops its future
refreshes and discovery; it does not delete existing knowledge or cancel an
already admitted attempt. Independently registered assets retain their settings.

The Knowledge tab lists all saved profile bindings, including unsupported types.
Each row shows the provider, inclusion and indexing state, errors, last ingestion
activity, and **last successful ingestion**. A failed attempt never advances the
successful-ingestion timestamp. GitLab rows also show the successfully ingested
commit. These timestamps describe observed ingestion, not a guarantee that the
repository has remained unchanged since then. Unsupported profile source types
remain visible with an explanation; adding a service configuration does not start
an assessment.

## Native GitLab ingestion

Both managed Product GitLab homes and existing external GitLab associations are
supported. The registry stores the Product, project relationship, binding
generation, instance, immutable repository ID, connection revision and approving
member. Registration and every worker read recheck current membership and source
access. The existing managed OAuth exchange stays inside Gateway, including its
revocation on exit. External credentials stay inside Gateway too. No provider
token is sent to the queue or the indexing worker.

Each attempt resolves the default branch once to an immutable commit, or retains
an explicitly pinned commit. Repeated bootstrap calls retain that attempt's
revision. The worker receives a bounded archive through its existing per-attempt
Gateway capability and uses the existing product-scoped embedding pipeline.
Archive extraction rejects traversal, symlinks, duplicate paths, mixed roots,
`.git` metadata, oversized archives and excessive expansion. Limits are 64 MiB
compressed, 256 MiB expanded and 50,000 entries. Oversized repositories report
failure rather than silently indexing a subset.

GitHub's existing restriction on pinned bindings remains visible. This change
does not silently convert an assessment snapshot into a moving branch.

## State and rollout

The policy and exclusions are stored in immutable Product Context configuration
history; missing policy fields mean off. Automatically created assets carry a
server-owned marker in their existing source grant. Reconciliation uses the
ordinary registration/queue path and skips existing assets, including uncertain
or failed attempts. It never replays an unknown dispatch. The last successful
revision is stored with the asset only after a completed index run.

Release the updated Context ingestion worker **before** Gateway and frontend.
No Product is enabled by deployment. Use a dedicated connected GitLab Product to
verify import, search, a subsequent revision, failure freshness and revocation
before enabling automatic ingestion for ordinary Products. This feature needs no
new GitLab credential supplied by the Product user and performs no L5 assessment.
