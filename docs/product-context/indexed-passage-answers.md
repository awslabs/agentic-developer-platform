# Answers from indexed passages

Product explain and Chat can cite current search excerpts even when the source
has no repository-analysis or guide publication. Existing publications continue
to contribute their own claims. This applies to registered repositories,
web pages and documents without depending on a hosting provider.

An `indexed_passage` claim quotes the retrieved excerpt and carries its exact
vector key, asset ID and ingestion attempt. Both revision fields name that
indexed attempt; they do not assert an upstream Git commit or that the remote
source has not changed since indexing. Coverage remains partial. Source filters
and answer size limits apply to these claims as they do to published evidence.

Search still completes native accounting and validates the current tenant,
Product, visibility and ingestion attempt before returning content. Passage
assembly locks the registry and validates any saved source connection through
`current_grant`, including its generation. The final assembly check repeats
these reads before releasing the answer.

To retain the exact retrieved text across Chat turns, the Gateway signs the
claim with its existing private Ed25519 key using a separate
`adp-indexed-passage/v1` signing domain, including tenant and Product. The proof
cannot authorize a Door request or a control operation. It does not grant access:
Chat and task reads verify the signature, citation ID, current Product membership,
registry state, source identity and current connection before releasing evidence.
No second embedding request or budget admission is needed for this verification.
Deletion, reindexing, connection revocation or replacement invalidates retained
passages. Signing-key rotation also invalidates old passage proofs; a fresh
knowledge query obtains proofs under the current key. Missing signing material
fails closed as unavailable.

No publication, additional ingestion attempt, billing settlement, IAM grant or
database migration is created by this read path. Search hits without bounded,
attempt-qualified keys remain searchable but cannot become passage citations.

Source lists continue to show one row per asset. Internally, search retains each
unique, authorized matched passage in retrieval order, so a relevant second
passage from the same source is available to explain and task preparation.
Every hit is checked against the current attempt and scope before retention;
answer item/token bounds still apply. This uses the existing search response
and adds no embedding call or budget admission.
