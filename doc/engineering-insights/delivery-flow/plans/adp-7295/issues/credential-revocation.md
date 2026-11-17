## The problem in plain terms

Deleting a credential used by a Project Profile returns HTTP 500. The secret has already been scheduled for deletion, but the credential metadata remains because source-binding history references it. This makes the outcome misleading and leaves the caller unsure whether access was revoked.

**The fix in one line:** Make credential removal and retained Profile history compatible, with an accurate, retryable native API outcome.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295. Follow-up from completed #8887; its focused-POC acceptance is unchanged.
- **Delivery owner:** Gateway credential/Profile maintainer.
- **Completion boundary:** Merged implementation with integration evidence; the normal Gateway release owner handles rollout.
- **In scope:** Credential deletion when active or tombstoned Profile bindings reference the credential; partial-success retries and current-access revocation.
- **Out of scope:** Connector collection, analytics, new deletion frameworks and changing shared credentials during investigation.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; existing Gateway credential/Profile module, pending catalog mapping |
| Feature IDs | unmapped; credential-removal defect supporting the pipeline-history release |

## Impact analysis

- **Users and surfaces affected:** Credential owners using `DELETE /auth/credentials/{id}` after Profile binding creation.
- **Cost / quota bound:** Isolated integration fixtures; no live infrastructure required for implementation.

| Failure | Impact | Acceptance ID |
|---|---|---|
| Metadata deletion violates the source-binding foreign key after secret deletion is scheduled | HTTP 500 and ambiguous removal status | AC-01/02 |
| Incorrect cleanup crosses an ownership boundary | Another owner's credential or Profile history is damaged | AC-03 |

## Design

### Starting point and reuse

Observed on Gateway source `028005996478a831d9a7acd9bc0ba3e4c9135dea` during #8894, 2026-11-12. `src/auth/vault_service.py::delete_credential` schedules Secrets Manager deletion, then deletes the metadata row. PostgreSQL rejects this with `product_source_bindings_credential_id_fkey`. `src/products/verification_operations.py::tombstone_binding` intentionally preserves historical connection references. Paths are under `modules/gateway/`.

### Implementation contract

Use existing credential ownership checks, source-binding generation fences and native audit history. Decide the smallest explicit metadata-retention/revocation behavior before editing; do not raw-delete source history or disable its integrity constraints. Preserve AWS's recovery window. Repeated requests after secret deletion was already scheduled must have a deterministic result.

### Prerequisites and unresolved facts

The foreign-key failure and partial secret-deletion outcome are verified. The maintainer must choose the compatible native metadata lifecycle and document the API result; no new access prerequisite is known.

## Deployment

Implementation and isolated tests first; normal Gateway release afterward. Filing grants no new deployment or data-deletion approval. POC mitigation is already complete: credentials explicitly expired through PATCH, bindings unlinked, Product archived, and owned secrets scheduled for deletion. Expired metadata is retained for audit, with coordinator ownership and review on 2026-11-19.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: owner credential with active or tombstoned Profile history; When: the owner calls DELETE /auth/credentials/{id} | 204 with no body; no FK-driven 500; current source access denied; retained history remains valid | PostgreSQL-backed endpoint integration test | Before review / maintainer |
| AC-02 | Given: secret deletion succeeded and metadata persistence failed; When: the owner retries the same DELETE | Deterministic recovery without resurrecting access or force-deleting the secret | Injected partial failure and retry test | Before review / maintainer |
| AC-03 | Given: a credential owned by another user or tenant; When: the caller attempts DELETE | 404 not_found for foreign owner/tenant; target secret and history untouched | Endpoint authorization regression | Before review / maintainer |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: owner credential with active/tombstoned binding; When: native DELETE runs; Then: removal succeeds, access ends and history survives; Controls: isolated PostgreSQL rows, fake secret transport, transaction cleanup | automatic-integration | modules/gateway/tests/auth/test_vault_routes.py::test_delete_with_profile_history | planned |
| SCN-02 | AC-02 | Given: secret deletion scheduled and metadata write failed; When: owner retries DELETE; Then: recovery is deterministic without restored access; Controls: injected persistence failure, fixed credential and ownership, cleanup | automatic-integration | modules/gateway/tests/auth/test_vault_routes.py::test_delete_recovers_partial_success | planned |
| SCN-03 | AC-03 | Given: another owner/tenant credential; When: unauthorized DELETE runs; Then: native denial and no target/history mutation; Controls: separate actors, independent row snapshot and secret-call counter | automatic-integration | modules/gateway/tests/auth/test_vault_routes.py::test_delete_denies_foreign_owner | planned |

These selectors are planned additions to the existing vault suite; use PostgreSQL for the history constraints.

**Finding closure owner:** Gateway credential/Profile maintainer. **Completion report:** Map AC-01..03 to the tested revision and identify the release handoff. Do not reopen the focused connector campaign.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
