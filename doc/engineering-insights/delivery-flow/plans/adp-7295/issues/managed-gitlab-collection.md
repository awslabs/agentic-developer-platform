## The problem in plain terms

A Product already connected to ADP's managed GitLab can discover repositories, but cannot collect their pipeline history without supplying another credential.

**The fix in one line:** Collect the selected managed GitLab repository through its existing native connection and explicit collection consent.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner, working with the Gateway connection maintainer.
- **Completion boundary:** Merged implementation with endpoint/broker integration evidence; W1 runtime story owns deployed collection and W1 evaluation owns independent acceptance.
- **Scope:** Managed GitLab grant → job → delegation/context → bounded source read. Retain existing GitHub/Jira and vault-backed provider behavior.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; planning owner records existing module paths below without minting catalog IDs |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Source authorization must remain scoped to current membership, the managed home, selected repository and binding generation. Shared-vault, installation and newer Product credential paths must retain their checks. Existing limits remain two distinct providers, cutoff ≤30 days, ≤5 pages/source, one active job/cell.

## Design

**Starting point:** At `768d7adc6203c6e9228448114c12a72d3b73d0c4`, `src/products/connector_grants.py` explicitly rejects managed GitLab. `collection_jobs.py` derives connection identity from installation/credential only; context authorization has the same assumption. `src/gitlab/managed_source.py` already resolves and validates the native home and reads with native OAuth. All these paths are under `modules/gateway/`.

**Planned files:** those files plus `src/internal/connector_context_routes.py`, `connector_source_broker.py`, `connector_work_authority.py`, `src/products/source_routes.py` and relevant Product tests. Reuse the current delegation model; add the smallest explicit native connection discriminator/migration only if needed. Never fabricate a vault credential or installation ID.

Keep existing POST collection-grants/jobs request shapes and idempotency/Profile revision headers. Derive source references server-side from the managed Product home and native repository identity. Bind any delegation to the exact Product, Project, source generation, consumer, operation and expiry. In the broker re-resolve current native membership/home and restrict reads to selected pipeline endpoints; OAuth secrets remain in the native broker. Recheck scope after provider I/O and before returning data. A grant or retained descriptor cannot substitute for current authority.

Use current 404 ownership denial, 409 stale/conflict and 422 unsupported-source conventions. Revocation, unlink, changed home/generation and lease expiry deny further source use. Preserve native identity end-to-end in the worker's source reference. No general credential delegation redesign.

**Prerequisites:** code references verified 2026-11-16. Native login, freshly verified binding and explicit live source grant are operator/owner prerequisites for W1 live acceptance, not for isolated implementation.

## Deployment

Gateway main merges trigger `.github/workflows/gateway-deploy.yml`; the W1 readiness checkpoint covers this effect. Use normal migration ordering and preserve existing consumers. No native data or shared credentials are changed during tests. Handoff the merged revision and exact integration checks to the W1 runtime owner. Record a precise error/owner/action if live authority is unavailable.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: a member, verified native home repository and Jenkins source; When: grant, job admission and broker read execute | Existing source identity survives all boundaries; no duplicate credential; bounded GitLab pipeline reads succeed | Endpoint→context→provider-stub integration transcript and source-reference assertions | Pre-merge / delivery owner |
| AC-02 | Given: admitted source context; When: scope/home changes or membership, binding or grant is revoked before/during a page read | Denied with no foreign payload; no successful completion or checkpoint after invalidation | Independent scope-negative assertions and provider call counts | Pre-merge / delivery owner |
| AC-03 | Given: a persisted request; When: the same key is retried unchanged, then with a different source/window | Same operation on retry; changed payload conflicts; old generation/lease cannot resume | Endpoint persistence and replay tests | Pre-merge / delivery owner |
| AC-04 | Given: existing GitHub/Jira and vault-backed fixtures; When: admission runs, including malformed native IDs and missing consent | Existing supported behavior remains; malformed native IDs and missing consent reject | Existing collection/grant/broker suite plus new regressions | Pre-merge / delivery owner |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: two owned sources; When: grant/job/context/read executes; Then: identities match the fixture oracle; Controls: fixed UTC clock and isolated database | automatic-integration | modules/gateway/tests/products/test_collection_jobs.py::test_managed_native_collection | planned |
| SCN-02 | AC-02 | Given: colliding native IDs in separate scopes; When: authority changes during read; Then: foreign/retired data never returns; Controls: barrier at provider response, independent expected denial | automatic-integration | modules/gateway/tests/products/test_collection_broker.py::test_native_authority_changes_during_read | planned |
| SCN-03 | AC-03, AC-04 | Given: persisted operations and legacy fixtures; When: retry/mutation executes; Then: same ID or specified conflict and legacy behavior preserved; Controls: fixed keys, clock, rollback cleanup | automatic-integration | modules/gateway/tests/products/test_connector_grants.py::test_native_replay_and_legacy_compatibility | planned |

Run the owning Gateway pytest suites at the implemented revision; include PostgreSQL integration where delegation constraints differ from SQLite. Fixtures and new selectors are deliverables. Mocks establish these contract checks, not live collection.

**Finding closure owner:** Engineering Insights delivery owner. Report each AC with revision and pass/fail/blocked/not-run; W1 live acceptance remains a separate named handoff.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
