# Explicit owner execution delegation

Saving L5 configuration does not authorize a worker to use the selected AWS
connection. The configuration owner can explicitly grant a bounded execution
ceiling through the Product service API. This fills the missing parent grant
used by setup admission and by per-run child grants.

The path prefix is
`/v1/products/{product_id}/projects/{project_id}/services/{service_id}`.
Supported services are `security`, `devops`, `finops`, `transform` and
`well_architected`. The server derives each registered worker identity; callers
cannot choose a service principal, operations, sources or capabilities.

1. Read `GET /delegation-scope`. Review its exact Product, Project, connection
   version, capabilities, sources, visibility and binding generation. For an
   existing binding supply `binding_id`. Add `for_control=true` only when
   authorizing its next control generation. Initial setup uses generation one.
2. Send `POST /delegations` with the returned configuration `ETag` as
   `If-Match`, a fresh `Idempotency-Key`, and a JSON body containing the returned
   `scope_digest` and an explicit timezone-qualified `expires_at`. Repeat
   `binding_id` and `for_control` from the preview when supplied. The expiry
   must be more than one minute and no more than 24 hours in the future.
3. Retain the returned delegation ID and revision. Repeating the same request
   and key returns the same active grant. `GET /delegations` reads the owner's
   retained grants. Existing setup/run APIs resolve the active parent; the
   caller does not insert its ID into a queue or impersonate the worker.
4. To withdraw or replace consent, send `DELETE /delegations/{delegation_id}`
   with the quoted delegation revision in `If-Match`. Revocation retains the
   record and invalidates child grants. Review a fresh scope and use a new key
   for replacement consent. An expired or revoked grant is never resurrected.

Issuance requires the verified human configuration owner to remain an actual
member of the Product team and own the selected, currently verified personal
AWS connection. Platform administrator visibility does not substitute for
membership or connection ownership. Product, Project, relationship, source
rights, connection version and configuration ETag are rechecked. Source or
connection loss and Product/Project archive do not prevent a still-authorized
owner from reading and revoking the grant.

Only one live parent grant per owner and Product service is issued. A second
consent with a different key returns `delegation_already_active` with instructions
to read/reuse or revoke the existing grant. Scope changes return
`delegation_scope_changed`; changed reuse of a key returns
`idempotency_conflict`. Every creation and revocation leaves an identity audit
record with the disclosed scope and expiry.

This action does not enable a disabled configuration, enable a schedule, create
setup intent, dispatch work, create native resources or return credentials.
Every setup/run action still passes its normal admission checks. The broker
requires the exact durable operation, attempt, worker lease and current Product
authority before delivering a short-lived provider session. Native installation,
permissions and qualification remain separate prerequisites. Revocation cannot
undo a provider action that already completed or retroactively revoke an STS
session already issued; it denies subsequent admission and credential refresh.
