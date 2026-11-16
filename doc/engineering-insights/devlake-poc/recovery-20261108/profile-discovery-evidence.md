## The problem in plain terms

Users need to select Jenkins jobs and Argo CD applications, discover them through the Go connector, and save them to a Profile.

**The fix in one line:** Complete Jenkins and Argo CD Profile onboarding using the existing connector and test infrastructure.

## Description

Native story [#9725](https://github.com/aws-e/adp/issues/9725), under [#8887](https://github.com/aws-e/adp/issues/8887). **Delivery owner:** requesting Codex coordinator. **Completion boundary:** merged implementation with the checks below passing. Operators retain live #8894/#9111/#9112 acceptance; #9437 remains open.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

**Scope revision, 2026-11-10:** The user requested simplification and completion. This replaces the November 9 fixture/control and eight-predicate campaign-integration implementation contract. AC-01/02/03 retain their identities with revised wording. The old branch is historical. Do not recreate its private response-control service, extra cleanup APIs/migration, pagination overrides or campaign harness in a successor story.

The original S01-AC-02, S10-AC-02/03/04, S11-AC-01/02/03/04 and S14-AC-02 remain POC acceptance obligations. This code contributes to them; it does not implement all their campaign integrations or earn a live pass. Missing evidence stays explicit under the original live acceptance owners.

## Impact analysis

Affects the existing Profile source picker, advanced source fields and internal provider reads. Incomplete or unsafe provider listings are unavailable; manually saved fields must survive refresh; revoked authority must prevent a pending read from being returned. Preserve tenant/project authorization, current credentials and default-off behavior. No new schema, service or cloud resource. Tests use isolated DB sessions, local Go and controlled external transports.

## Design

Reuse main with merged #9732/#9739/#9605. Reuse existing Gateway routes, Go adapters, source binding/operation models and `test-providers.sh`.

1. In `product_onboarding/source_discovery.py` and `products/source_routes.py`, list Jenkins jobs and Argo applications for an authorized credential via the existing `GET /v1/products/{product}/projects/{project}/sources`. Return existing typed resources and observation revisions. Bound results to the requested limit (1–100) and existing 1 MiB transport bound. Malformed, incomplete, oversized or changed-credential responses return empty resources with `coverage=unavailable`; unsupported resource cursors return 400. Existing admission denies disabled contexts before provider I/O.
2. In `products/routes.py` and `product_onboarding/routes.py`, extend existing manual provenance to `advanced.pipelines` and `advanced.deployments`, including explicit clears. Refresh reports conflicts instead of overwriting those fields. Preserve basic GitHub/Jira behavior and revision/idempotency rules.
3. In `internal/profile_discovery_authority.py`, snapshot selected work/credential and release database locks before Jenkins or generic-provider I/O. Reread operation, binding, credential and entitlement authority after the response; refuse stale or revoked work without returning its data. Retain the GitLab personal-identity check.
4. Reuse `tests/products/test_jenkins_profile.py` to run the production Go binary with Gateway callbacks. Select, verify, discover, apply enrichment, then independently GET the saved Profile. Assert native identity, provenance and executable attribution. Keep existing stopped-Go and campaign-consumer checks. Add focused regression cases in the existing enrichment, provider and authority suites.

Paths above are under `modules/gateway/`. Reuse schemas/auth; onboarding stays independent of collection/Insights setup.

## Deployment

This story adds no infrastructure deployment. Existing `devlake-provider-tests.yml` runs the Go/Gateway integration on affected PRs; the normal Gateway release consumes merged code. The single #8894 release still needs #9726's optional module, service identity, Gateway settings and tenant admission. Collection and IAM-only PostgreSQL/TLS stay separate. Existing operators retain rollout and cleanup authority. #9726 must not install the discarded control service or grant access to nonexistent cleanup routes.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given: admitted Jenkins/Argo credentials and isolated native APIs; When: the existing picker, binding verification, Go discovery and enrichment APIs run | Correct typed source identities reach the independently read saved Profile with source revisions; actual Go execution is attributable | Existing provider script and Gateway integration suite | Pre-merge, coordinator |
| AC-02 | Given: manual edits, revoked/stale authority, disabled context or incomplete provider results; When: refresh/discovery is attempted | Manual fields persist; rejected authority never returns data; disabled calls do not reach providers; incomplete listings never claim complete | Enrichment, provider and authority regression suites | Pre-merge, coordinator |
| AC-03 | Given: this revised scope and test results; When: the coordinator reviews the PR and handoffs | Small reviewed implementation, accurate AC evidence and removal of obsolete downstream requirements; no live acceptance claimed | PR review and recovery index | Before closure, coordinator |

### Scenario mapping

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: admitted source; When: select/discover/save; Then: native identity and revision are persisted; Controls: isolated DB, actual Go binary, local callbacks, fake external HTTP/secrets, process teardown | automatic-integration | modules/gateway/tests/products/test_jenkins_profile.py::test_argocd_picker_to_real_go_discovery_and_saved_profile | implemented |
| SCN-02 | AC-02 | Given: manually cleared advanced fields; When: source refresh runs; Then: the clear remains and conflict is reported; Controls: isolated DB and both save routes | automatic-integration | modules/gateway/tests/products/test_devlake_enrichment.py::test_manual_advanced_clear_survives_selected_source_refresh | implemented |
| SCN-03 | AC-02 | Given: pending native read; When: another session revokes authority; Then: data is refused; Controls: independent DB sessions and controlled provider read | automatic-integration | modules/gateway/tests/products/test_profile_discovery_authority.py::test_jenkins_page_rechecks_independent_revocation_after_native_read | implemented |
| SCN-04 | AC-02 | Given: bounded provider list; When: native data is malformed, truncated or credentials change; Then: no complete resources; Controls: HTTP transport double and fixed secret versions | automatic-integration | modules/gateway/tests/products/test_expanded_provider_gateway.py::test_unbound_jenkins_picker_reads_bounded_native_scope | implemented |
| SCN-05 | AC-03 | Given: tested PR; When: coordinator reviews diff and handoffs; Then: scope and evidence match; Controls: exact PR head and original live acceptance retained | manual | modules/agent-factory/rules/agents/issue-authoring.md@c4accfe274c6f332deb601f15e714917e44bc43d#developer-self-check-and-review-feedback | manual |

Run `DEVLAKE_PROFILE_PYTEST=/path/to/pytest modules/connectors/devlake/scripts/test-providers.sh`, the affected Gateway suites and public-doc checker. Report code and live results separately. Original live issues remain open.
