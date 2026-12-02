## The problem in plain terms

Product users cannot query collected pipeline history through their existing Product permissions.

**The fix in one line:** Serve one bounded pipeline-history API with current source authorization and a usable refresh handoff.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner, integrating the thin Gateway adapter.
- **Completion boundary:** Merged, deployed and live-verified API; W2 evaluation accepts the dataset/API together.
- **Depends on:** [#10159](https://github.com/aws-e/adp/issues/10159), including its versioned manifest/schema.
- **Scope:** Insights-owned reader, Gateway authorization/response adapter and refresh preparation; no arbitrary analytical query service or new connection setup.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; Insights and existing Gateway Product boundary, pending catalog mapping |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Changing Product/Project, source rights, window or snapshot must not leak cached rows. Preserve existing business-context responses. Bound query work to manifest-listed objects, ≤100 rows/page and ≤1 MiB response; fixed SQL, bounded time/memory and isolated workers. No Gateway/engine analytical table scans.

## Design

**Reuse:** `modules/gateway/src/insights_results/routes.py` supplies existing current Product/source authorization and final release patterns; `modules/insights/results.py` implements the existing business view. Preserve them. Reference baseline 768d7adc6203c6e9228448114c12a72d3b73d0c4.

**Planned files:** proposed `modules/insights/pipelines/reader.py` and its optional service entry point; a narrow route sibling under `modules/gateway/src/insights_results/`; the owning main/router registration; pipeline API/reader tests; dataset verification stage. Package query execution in the optional Insights runtime, outside Gateway request workers.

Proposed GET `/engineering-insights/v1/projects/{project_id}/pipelines`: required `product_id`, UTC `start`/`end` (≤30 days), `limit` 1–100/default25, optional opaque cursor. Response fields: `schema_version,product_id,project_id,dataset_version,as_of,window,coverage,items,next_cursor`. Window has `start,end`; coverage has `status,reasons,sources`. Each item has `provider,source_name,native_id,url,started_at,finished_at,duration_seconds,status,result,original_status,original_result,source_ref`. Derive types/nullability from the publication schema; retain null for unavailable source values.

Resolve authorized source/evidence policies before storage reads and recheck at response release. Collection lease expiry alone is not authority to delete historical data; current source/evidence access governs published reads. Pin cursor to actor, Product/Project, sources, window and dataset. Sort by start descending, missing start last, then stable source identity. Reject raw SQL/paths/URLs/extensions. Cancel query work on deadline; validate byte/memory bounds in the real reader.

Use 401 unauthenticated, indistinguishable 404 missing/inaccessible scope, 422 malformed query, 409 invalidated/incomplete snapshot/cursor and 503 disabled/unavailable service. A valid empty dataset returns 200/empty items with explicit coverage. Current authorized previous data may remain visible with failed-refresh status; never call incomplete collection complete.

Add a small proposed `pipeline-sources` preparation/read route under the same scope returning visible selected source labels/binding references, Profile revision, eligible cell/consumer and current usable grants. It must not mint/extend consent. The frontend uses existing explicit grant creation and collection-job POST/GET endpoints. Document preparation fields in the shared schema; no raw infrastructure IDs are needed in the UI.

**Prerequisites:** W2 published schema/data and protected runtime access. Native source access is verified at W2 readiness; final live checks use actual deployed responses.

## Deployment

Gateway and Insights changes use their owning merge-triggered pipelines under W2 readiness. Deploy compatible publisher/schema/reader before exposing the route. Keep old business-context API unchanged. Delivery owner collects real endpoint evidence, rolls back only the new optional path when needed and hands the versioned response contract to the UI owner.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: authorized member and fixed window with known GitLab/Jenkins rows; When: the member reads every API page | Exact independent expected rows/order/nullable fields; no duplicates or loss; matching Product/Project/dataset | Live API transcript plus fixture/source oracle | Integration and live / delivery owner |
| AC-02 | Given: scoped data and a response-release barrier; When: a foreign cursor is used or access is revoked after object read | Indistinguishable denial; no source rows or cached response released | Authorization barrier tests and two-Project live denial | Integration and live / delivery owner |
| AC-03 | Given: malformed/oversized queries and deadline fixtures; When: the real API/reader receives SQL/path, invalid window/cursor or timeout inputs | Defined input/error status; bounded worker resource use; no arbitrary fetch/extension | Real reader/API limits tests | Pre-merge / delivery owner |
| AC-04 | Given: current, expired or revoked grant fixtures; When: source preparation and refresh execute with a duplicate key | Visible authorized choices only; explicit consent required when absent; existing admission/replay semantics retained | Endpoint handoff tests | Pre-merge / delivery owner |
| AC-05 | Given: disabled, absent, empty or failed-refresh state; When: pipeline history and the existing business view are read | Distinct unavailable/empty/last-good states; no false coverage; old view unchanged | Status/response assertions and existing result suite | Integration and live / delivery owner |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: immutable known rows; When: paginated API reads run; Then: independent ordered set matches; Controls: fixed UTC window, schema revision and separate source oracle | automatic-integration | modules/gateway/tests/insights/test_pipeline_route.py::test_paged_pipeline_history | planned |
| SCN-02 | AC-02, AC-03 | Given: separate actors/projects; When: stale/foreign/malicious query or mid-read revocation occurs; Then: no leaked rows/unbounded fetch; Controls: release barrier, worker deadline and access log | automatic-integration | modules/gateway/tests/insights/test_pipeline_route.py::test_scope_and_query_bounds | planned |
| SCN-03 | AC-04, AC-05 | Given: exact grant and dataset states; When: preparation/refresh/read runs; Then: explicit state/consent and legacy compatibility; Controls: fixed clock and isolated records | automatic-integration | modules/gateway/tests/insights/test_pipeline_route.py::test_refresh_and_availability_states | planned |
| SCN-04 | AC-01, AC-02, AC-05 | Given: deployed API and scoped actors; When: pages, revocation and availability checks run; Then: exact rows or specified denial/state; Controls: fixed window, independent oracle | automatic-e2e | modules/insights/scripts/verify_pipeline_release.py::verify_dataset_api | planned |

**Execution:** The delivery owner completes the dataset-stage command with endpoint/denial/schema checks. SCN-04 covers live proof; isolated tests do not satisfy it.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.
