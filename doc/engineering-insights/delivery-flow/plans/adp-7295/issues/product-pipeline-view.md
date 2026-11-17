## The problem in plain terms

Product Insights explains delivery metrics but gives users no actual pipeline history or working way to refresh it.

**The fix in one line:** Show collected GitLab/Jenkins pipelines and an explicit refresh action inside Product Insights.

## Description

- **Parent / reports to:** https://github.com/aws-e/adp/issues/7295
- **Delivery owner:** Engineering Insights delivery owner, with Product frontend maintainer.
- **Completion boundary:** Merged implementation with browser integration evidence; [#10162](https://github.com/aws-e/adp/issues/10162) owns final deployed browser/source acceptance.
- **Depends on:** W2 accepted pipeline API and its published response schema.
- **Scope:** One pipeline-history view, source/window selection and on-demand refresh. Existing unavailable DORA/ROI definitions and business evidence retain their behavior.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Existing registered ADP Platform Project of ADP Platform; native binding in private plan facts |
| Parent epic | https://github.com/aws-e/adp/issues/7295 |
| Module IDs | unmapped; existing Gateway Product frontend and Insights contract |
| Feature IDs | unmapped; pipeline-history release subset of #7295 |

## Impact analysis

Scope changes must clear rows, pagination and in-flight refresh status. Never show missing evidence as zero performance or a successful collection. Keep accessibility, loading/error/retry and current Product navigation. Do not add another dashboard login or connection configuration system.

## Design

**Reuse:** `modules/gateway/frontend/src/pages/products/ProductInsights.tsx`, `src/services/engineeringInsights.ts`, existing Product source/grant/job client patterns and tests at 768d7adc6203c6e9228448114c12a72d3b73d0c4.

**Planned files:** those UI/service files, relevant `services/products.ts` helpers if required, `src/__tests__/pages/products/ProductInsights.test.tsx`, `src/__tests__/services/engineeringInsights.test.ts` and a focused browser scenario (proposed). No backend schema invention.

In the existing Product/Project Insights workspace add a Pipeline history panel showing source, native link, start/finish time, available duration, normalized status/result and original values. Show selected UTC window, last successful refresh, coverage and any latest refresh failure. Native URLs must be valid authorized source links. Render null values as unavailable; keep complete empty data distinct from failure.

Refresh resolves visible configured source choices via the W2 preparation API, uses explicit existing collection consent, then POSTs the existing collection job with idempotency key/Profile revision. Keep technical grant/cell/operation IDs out of the user form. Poll the existing job endpoint with abort/cancellation and its actual deadline; terminal failure states show a concrete retryable message. Poll publication only after job completion, without misreporting collection success as publication success. Reuse a key for retry of the same logical request and generate a new key only for a new request.

Require exactly the accepted GitLab/Jenkins pair and bounded window. Expired/missing consent presents the existing explicit authorization action; revocation cannot be silently renewed. Disable unavailable refresh with a reason and link to existing Product Profile setup. Key client caches by authenticated actor and Product/Project; discard responses from prior scope after navigation.

**Prerequisites:** W2 real response/schema and refresh handoff. Final live browser/source check is owned by [#10162](https://github.com/aws-e/adp/issues/10162); tests must not manufacture fields absent from the server schema.

## Deployment

Frontend main merges deploy through the existing Gateway/frontend workflow under W3 readiness. Keep the optional backend default-off behavior visible. Release owner validates the compatible frontend/API revisions and can hide/disable the new panel through existing feature configuration on rollback. No source data modification beyond explicitly requested bounded collection.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: authorized Product and schema-derived pipeline rows; When: the user opens history, selects a window and paginates | Fields/order match API schema; nulls, native links, freshness and coverage are accurate | Component/service tests derived from schema, browser case | Pre-merge / UI owner |
| AC-02 | Given: current consent and a lost admission response; When: the user clicks Refresh then retries that request | One logical job; visible progress through collection/publication; no manual launch or publication step | Browser network and job-state assertions | Integration / UI owner |
| AC-03 | Given: pending fetch/poll in one Product/Project; When: the user changes scope or loses access | Prior rows/status never appear in new scope; cancelled/stale response ignored | Delayed-response browser case and cache assertions | Pre-merge / UI owner |
| AC-04 | Given: disabled, empty, stale, failed or missing-consent state; When: the user opens the panel or attempts refresh | Distinct truthful messages/actions; no false metric values or silent new grant | State matrix and consent request assertions | Pre-merge / UI owner |
| AC-05 | Given: existing reports and business evidence; When: the user opens them after the pipeline UI change | Existing functionality and unavailable metric definitions unchanged | Existing ProductInsights/service regressions | Pre-merge / UI owner |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01, AC-02 | Given: schema-derived rows/current grants; When: browse/refresh/retry; Then: exact values and one logical request; Controls: fixed clock, stable request key and publication transition fixture | automatic-integration | src/__tests__/pages/products/ProductInsights.test.tsx::pipeline_browse_refresh_retry | planned |
| SCN-02 | AC-03 | Given: delayed response in Project A; When: navigate to B/revoke; Then: A data absent; Controls: explicit network barrier and separate scoped identities | automatic-e2e | modules/gateway/frontend/tests/e2e/product-insights-pipelines.spec.ts::scope_change_during_pending_response | planned |
| SCN-03 | AC-04, AC-05 | Given: named unavailable/legacy states; When: panel/reports open; Then: correct actions and no synthetic metrics; Controls: fixtures generated from backend schema | automatic-integration | src/__tests__/pages/products/ProductInsights.test.tsx::pipeline_states_and_existing_views | planned |

Use the frontend's owning Vitest/Playwright commands with exact new selectors recorded in the PR. Unit/mocked browser passes do not close the final live browser check. Finding closure remains with the UI/delivery owner.

Authoring revision: scope/AC IDs retained; mappings clarified. All planned selectors remain unimplemented. Delivery owner resolves existing module/feature catalog references before ready status; never invent IDs.

Frontend `src/` test references resolve under `modules/gateway/frontend/`; the pipeline browser file is proposed.
