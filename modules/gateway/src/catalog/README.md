# Portfolio catalog (I18)

This gateway module owns optional Portfolio records and dated, many-to-many
Product membership. Product creation and governed Project bindings stay in the
existing Profile registry. This implementation does not provide Initiatives,
Contributions, a catalog UI, nested Portfolios, or a financial allocation target.

## Operations and authority

The gateway origin serves `/v1/catalog/portfolios`; public clients use
`/api/v1/catalog/portfolios` because CloudFront removes the leading `/api` before
forwarding to the origin. The collection supports authorized list, create, get, and complete
record replacement (`PATCH`). `/{portfolio_id}/memberships` supports authorized
list and create; `/{portfolio_id}/memberships/{relationship_id}` supports dated
closure (`PATCH`). The membership list accepts `effective_at` and `decision_at`
timestamps for historical readback; `X-Catalog-View` identifies `current` or
`historical` responses. Lists have signed scope-bound cursors, never total counts.

Records use the catalog's direct `adp.catalog` source namespace; Product endpoints
must resolve as `adp.profile` records with a current governed Project binding and
matching revision. An org catalog editor can manage Portfolio records, but cannot
read or mutate a Product outside their current Product/Project permissions.
External source records are not writable through these routes. Edits require an
idempotency key and exact `If-Match` revision; invalid or inaccessible requests
do not create a receipt or change record.

Catalog **writes** require `BG_CATALOG_ENABLED=true` in the serving gateway
configuration; they are off by default. Existing authorized reads remain
available when writes are disabled. Do not enable writes before the approved
target's schema, resolver, source mapping, and client artifacts are confirmed
compatible. This flag is not a substitute for request-time authorization.

## Storage and recovery

Gateway migration `114_catalog_portfolios` adds immutable Portfolio and dated
membership versions, separate current pointers, revision-pinned change records,
and idempotency receipts. Closing a membership appends a correction with its
recorded and effective times. Reopening later uses a new relationship ID;
earlier versions are not edited. Disable new admissions before rolling back an
image; never down-migrate these tables to erase accepted history or receipts.

The in-process gateway tests exercise authorized CRUD, overlapping membership,
dated correction, scope denial, and rollback refusal without deploying a service.
`tests/e2e/product_onboarding/test_i18.py` contains the three local scenario
selectors. Those checks are pre-merge evidence, not protected-target rollout or
live BOLT acceptance; the verification owner handles the latter separately.
