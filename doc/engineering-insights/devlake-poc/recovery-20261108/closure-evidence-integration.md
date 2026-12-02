## The problem in plain terms

The POC has working connector code but cannot yet demonstrate the remaining acceptance behavior. One oversized repair has repeatedly stalled.

**The fix in one line:** Make recommendations and full cleanup consumable without inventing a passing pilot or cleanup verdict.

## Description

Native issue: [9730](https://github.com/aws-e/adp/issues/9730). Bounded successor work for #9437 under [POC epic #8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer, with the requesting Codex coordinator owning integration and consolidated review findings. Completion means **merged implementation**. The existing operations owner runs live #8894; #9111/#9112 retain live acceptance.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Original acceptance ownership stays with S01–S13. This slice contributes: S08-AC-01, S08-AC-02, S08-AC-03. The recovery index maps every outstanding predicate once; no original ID is retired.

## Impact analysis

Existing connectors, campaign consumers and evidence boundaries change only as needed for this outcome. Missing evidence remains `not-run` or failed. Code tests use isolated transports; no cloud or provider mutation. Use the accepted flow budget; do not reset spend/attempts or request a new run for each small finding. No new framework, service, store, per-criterion workflow or dashboard.

## Design

The foundation PR [#9732](https://github.com/aws-e/adp/pull/9732) supplies the campaign paths inherited from #9439; provider implementation [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Use the final foundation merge as the implementation base.

Reuse existing protected finalizer, ownership ledger, retention/cost observers and native completion SERVICE operation. Implement full owned inventory, authoritative absence, copied/held artifacts and retained cost checks, plus recommendation/review predicates from S08. Cleanup remains reachable on failure/expiry and after worker loss. Test one owned resource remaining, replaced ownership and acknowledgement loss. Native issue completion follows accepted closure and revision-matched targets, with ambiguous external writes retained as unknown. Do not add another service, store, callback loop or human gate.

**Native completion compatibility:** Refresh the accepted native predicate inventory to include S14 and EC-11, preserving all 44 original criteria and authority checks. Replace `devlake_completion.read_machine_verdict`'s hardcoded count of 25 with validation against the exact accepted contract and its required evidence.

The old release node has execution history and needs a successor for the amended runtime contract. `LoopProposal._completion_targets` and `devlake_completion_routes.accepted_completion_targets` must resolve release/pilot targets from the current accepted plan and relationships instead of insisting on `w02-pilot/release-and-qualify`. Preserve exact issue/repository/body revision, node kind, closure authority and same-flow dependencies. Controlled tests must cover accepted legacy and successor plans through proposal validation and native completion, rejecting arbitrary, stale/superseded or wrong-revision targets. The coordinator applies graph/source amendments after code settles and preserves retired history. No new recovery mechanism.

**Existing provider supplement integration:** This slice also owns `S14-AC-04` from the already accepted S14 scope. The combined foundation currently refuses S14 pass outcomes; restoring its producer/oracle/consumer integration belongs here. Connect the existing disposable-tool and GitLab/SaaS qualification/ownership lifecycle to full cleanup evidence, including interrupted creation, owned absence, approved retention and unrelated-resource preservation. Unavailable sources stay explicit. Reuse merged #9449/#9605; do not reimplement providers or reset that passed node. This is code integration followed by the existing live qualification obligation.

**Owned files / existing entry points** (related fixes allowed when needed for the stated behavior):

- `modules/insights/poc/devlake/shared_state_source.py`
- `modules/insights/poc/devlake/optional_resource_cleanup.py`
- `modules/insights/poc/devlake/registry_preservation_source.py`
- `modules/insights/poc/devlake/complete_campaign.py`
- `modules/gateway/src/orchestration/devlake_completion.py`
- `modules/gateway/src/orchestration/devlake_completion_routes.py`
- `modules/gateway/src/orchestration/proposal.py`
- `modules/gateway/tests/orchestration/test_devlake_completion.py`
- `modules/gateway/tests/orchestration/test_devlake_completion_routes.py`
- `modules/gateway/tests/orchestration/test_repository_evaluation.py`
- `.github/workflows/insights-poc-finalize.yml`
- `modules/insights/tests/devlake_poc/test_closure_campaign.py`
- `modules/insights/tests/devlake_poc/test_s08.py`
- `modules/insights/poc/devlake/criterion_inventory.py`
- `modules/insights/poc/devlake/verify_campaign.py`
- `modules/insights/poc/devlake/source_reader.py`

Reuse existing receipts, `_pilot_pins`, scenario references, protected workflows, artifact reader and pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Prove a positive path and a plausible wrong result through the same entry points; helpers or refusal-only tests are insufficient. Isolated transport fixtures never earn live acceptance.

Prerequisite: [#9729](https://github.com/aws-e/adp/issues/9729) supplies the preceding shared consumers. The recovery index records acceptance owners. Registered target, protected connection, source/definition bindings and finalizer readiness remain coordinator-owned live prerequisites, not code blockers.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Run the actual cleanup/closure entry points against controlled provider transports, restore interrupted state, independently read absence/approved retention and consume all 44 original and five S14 criteria through the refreshed accepted native contract and release-successor target binding. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | A leftover resource, unapproved retention, unaccounted copy/cost, foreign ownership or missing recommendation leaves closure incomplete; failed pilot still reaches its owned cleanup. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | Merged closure integration. Final POC closure still requires the actual timed campaign, recommendations, cleanup and #9112 acceptance. No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected DevLake scenario/source/consumer tests and required POC, provider and Gateway checks. Resolve current-scope findings in the same PR; report code results and live `not-run` separately. Use `Refs #9437`; a code merge must not close the umbrella or live issues.
