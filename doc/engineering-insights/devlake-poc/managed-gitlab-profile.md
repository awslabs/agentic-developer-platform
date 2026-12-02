# Reuse the Product's managed GitLab home

Profile discovery can use the GitLab home that ADP already provisions for a
Product. Users select an existing repository without registering another
GitLab credential. The Profile source list exposes `managed_gitlab`, keyed by
Product ID, when the home is ready and the current user is a Product member.

## Request path

1. The existing Profile sources API resolves the Product home and lists its
   directly owned repositories. The existing binding API accepts
   `connection_ref: {"kind": "managed_gitlab", "id": "<product-id>"}` with
   `provider: gitlab`, `kind: repository`, the home group ID as `namespace`, and
   the selected GitLab repository ID as `native_id`.
2. Binding verification checks the repository's native ID, owning group and
   full path. The binding references the existing home, not a vault entry.
3. An ordinary `adapter: devlake` Profile discovery calls the existing Go
   connector. Its extracted GitLab provider requests pages through Gateway's
   existing provider-page callback.
4. Gateway authorizes the persisted operation, current human, Product/Project
   relationship and current home membership. It uses the existing native CLI
   OAuth exchange to obtain a temporary user credential, performs the bounded
   GitLab GET and revokes the credential. Tokens stay inside Gateway and are
   never stored in SQL, the vault, the Go service or Profile evidence.
5. Gateway rechecks authority after the read. The existing source-enrichment
   endpoint saves the selected repository reference into the Profile, retaining
   the Product connection ID and GitLab repository ID.

A changed membership, archived/retired Product, detached Project, stale home,
changed provider identity or disabled connector rejects the read. A membership
change during the provider request discards the result. Provider requests are
restricted to the managed home; the caller cannot supply a different endpoint.

## Deployment and scope

The change is in Gateway and uses migration `195_managed_gitlab_sources` to add
an optional foreign key to `product_gitlab_homes`. Existing credential and
GitHub installation bindings remain valid. PostgreSQL requires exactly one
connection kind and restricts home references to GitLab repositories.

Use the existing Gateway deployment and optional connector module. No new
infrastructure, GitLab installation, signing key or manual connection setup is
required. `FEATURE_GITLAB_ENABLED`, `FEATURE_DEVLAKE_CONNECTORS_ENABLED` and the
existing tenant connector admission must all permit use. The existing native
OAuth endpoint must be deployed on managed GitLab. Disabling the optional
connector leaves the ordinary native GitLab home available.

This change supplies human-initiated Profile discovery and enrichment. It does
not turn human OAuth into an unattended collection delegation; managed-home
collection-grant requests explicitly return `unsupported_collection_source`.

The migration refuses a schema rollback while managed bindings exist, preserving
selection history. Code rollback and disabling the feature do not remove data.

## Verification

The provider test runner includes `test_managed_gitlab_source.py` when
`DEVLAKE_PROFILE_PYTEST` is supplied. It uses the production Go executable and
Gateway routes, with controlled GitLab OAuth and API transport. Tests cover
source discovery without vault credentials, binding verification and retries,
saved Profile readback, foreign-home and tenant rejection, feature disablement,
and revocation during a real Go request. PostgreSQL migration tests cover old
binding preservation, invalid connection combinations and safe rollback.

A separate live check exercised the production read helper using an assertion
minted by the existing ADP Gateway. Native OAuth exchange, repository read and
revocation passed, and the repository identity matched an independent native
CLI read. This does not constitute deployment of the new Gateway code; full
deployed Profile acceptance remains a deployment check.
