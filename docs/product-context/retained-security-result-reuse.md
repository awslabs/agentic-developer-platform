# Reuse a retained Security result

A completed Security result may remain readable after its original execution
delegation expires or its binding advances. Reusing the published Context copy
then requires explicit consent from the original Product owner. This consent
permits only reading the exact existing copy and associating it with a later,
owned task in the same Product and Project. It cannot execute an assessment,
renew a delegation, admit a publication, or access provider credentials.

Under `/v1/products/{product_id}/projects/{project_id}/services/security/results/{result_id}`:

1. `GET /context-reuse-scope` returns the current immutable selection, its digest,
   and an ETag. Review the result, source, publication and receipt pins.
2. `POST /context-reuse-authorizations` requires that ETag in `If-Match`, a fresh
   `Idempotency-Key`, and `{scope_digest, expires_at, reason}`. Expiry must be
   between one minute and 24 hours. Record the actual owner's reason and any
   delegated operator authority. A repeated identical request returns its receipt;
   a changed request or a second active grant is refused.
3. `GET /context-reuse-authorizations` reads the retained audit receipts.
   `DELETE /context-reuse-authorizations/{authorization_id}`, with the receipt's
   revision ETag, revokes consent. Revoked or expired consent cannot be revived.

Existing consumer and task-use endpoints continue to enforce current owner,
Product, Project and source visibility. Original execution-grant revocation,
source-retention revocation, changed result or publication, binding changes,
expiry and consent revocation all invalidate reuse. Signed consumer callbacks
bind the particular authorization so replacement consent cannot revive an old
assertion. Without valid consent the existing execution-authority checks remain
in force.

Durable Task artifact reads use an internal package identity, not a fabricated
owner login. It is restricted to the original preparing owner, Product, package
digest, expiry and service contributions actually cited in the frozen package.
Each signed consumer callback rechecks that package and current result consent.
This identity can only read; it cannot create or revoke consent, publish results
or record a new task-use association. Those operations retain their authenticated
owner requirements.

Security findings are selectable as separate excerpts when the full published
summary exceeds the existing task-package limit. Each excerpt preserves its
original finding, validation metadata and publication citation, and states the
finding's index and the total count. Package omissions remain explicit; receiving
one excerpt does not mean all findings were included. Original result bytes,
publication hashes and resource limits are unchanged.

Consent and revocation use the Product operation journal and audit log. Neither
changes the original run, result, publication, execution grants or binding.
This capability alone is not live task-consumption evidence for epic #8149.
