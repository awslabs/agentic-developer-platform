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

Starting point: [#9439](https://github.com/aws-e/adp/pull/9439) at `70c47b059c1c3d357cfb810c24df7a83292cc67b` is unmerged; [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Paths introduced by #9439 become available only after the foundation merge; do not assume they exist on current main.

Reuse existing protected finalizer, ownership ledger, retention/cost observers and native completion SERVICE operation. Implement full owned inventory, authoritative absence, copied/held artifacts and retained cost checks, plus recommendation/review predicates from S08. Cleanup remains reachable on failure/expiry and after worker loss. Test one owned resource remaining, replaced ownership and acknowledgement loss. Native issue completion follows accepted closure and revision-matched targets, with ambiguous external writes retained as unknown. Do not add another service, store, callback loop or human gate.

**Native completion compatibility:** The accepted v8 closure evaluation predates the S14/EC-11 supplements. Its `devlake_completion.read_machine_verdict` also hardcodes 25 native predicates. Support the coordinator's refreshed accepted pilot/closure contract with the existing five S14 criteria and EC-11, while preserving the original 44 and all provenance/authority checks. Do not leave a magic 25-predicate count that rejects the amended contract after a passing live campaign. Validate the exact accepted predicate inventory and required evidence, and exercise the refreshed contract through native readback/completion with controlled transports. The coordinator applies the runtime amendment only after code settles.

**Accepted release successor compatibility:** The existing release node has prior execution history, so the coordinator must give its amended runtime contract a successor address. `LoopProposal._completion_targets` and `devlake_completion_routes.accepted_completion_targets` currently insist on the literal `w02-pilot/release-and-qualify` address. Resolve the two completion targets from the current accepted plan and its release/pilot relationships so the reviewed successor can replace that address. Preserve exact issue/repository/body revision, node kind, closure authority and same-flow dependency checks; an arbitrary target or stale/superseded target must still fail. Exercise both accepted legacy and accepted successor plans through proposal validation and native completion, plus a wrong target/revision denial. This is a bounded compatibility change in the existing service, not a new recovery mechanism. The coordinator owns graph/source amendment and preserves retired execution history.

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

Reuse the existing receipt shape, `_pilot_pins`, scenario references, protected source workflows, artifact reader and `verify_campaign` pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Fixed clocks/identities and external transport doubles may prove code behavior; they never earn a live result. Write a meaningful positive path before extending its negative matrix. A refused input, inventory row or helper unit test alone is not completed behavior.

Prerequisites: [#9729](https://github.com/aws-e/adp/issues/9729) must merge before implementation; it supplies the preceding shared consumer revision. All acceptance owners and successors are listed in the recovery index. Source/definition bindings, registered target, protected connection and finalizer readiness remain coordinator-owned, unverified prerequisites for **live launch**, not code implementation.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Run the actual cleanup/closure entry points against controlled provider transports, restore interrupted state, independently read absence/approved retention and consume all 44 original and five S14 criteria through the refreshed accepted native contract and release-successor target binding. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | A leftover resource, unapproved retention, unaccounted copy/cost, foreign ownership or missing recommendation leaves closure incomplete; failed pilot still reaches its owned cleanup. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | Merged closure integration. Final POC closure still requires the actual timed campaign, recommendations, cleanup and #9112 acceptance. No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected existing tests under `modules/insights/tests/devlake_poc` and the listed scenario suites, plus required `DevLake POC / verify` and provider/Gateway checks when affected. The developer resolves all current-scope findings in the same PR. Handoff reports code pass/fail and live `not-run` separately. Use `Refs #9437`, never auto-close the umbrella or original live issues from a code merge.
