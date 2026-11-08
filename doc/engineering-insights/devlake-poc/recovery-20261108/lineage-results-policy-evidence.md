## The problem in plain terms

The POC has working connector code but cannot yet demonstrate the remaining acceptance behavior. One oversized repair has repeatedly stalled.

**The fix in one line:** Make the nine existing lineage/results/current-policy scenarios establish their original assertions in campaign evidence.

## Description

Native issue: [9728](https://github.com/aws-e/adp/issues/9728). Bounded successor work for #9437 under [POC epic #8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer, with the requesting Codex coordinator owning integration and consolidated review findings. Completion means **merged implementation**. The existing operations owner runs live #8894; #9111/#9112 retain live acceptance.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Original acceptance ownership stays with S01–S13. This slice contributes: S05-AC-01, S05-AC-02, S05-AC-03, S06-AC-01, S06-AC-02, S06-AC-03, S13-AC-01, S13-AC-02, S13-AC-03. The recovery index maps every outstanding predicate once; no original ID is retired.

## Impact analysis

Existing connectors, campaign consumers and evidence boundaries change only as needed for this outcome. Missing evidence remains `not-run` or failed. Code tests use isolated transports; no cloud or provider mutation. Use the accepted flow budget; do not reset spend/attempts or request a new run for each small finding. No new framework, service, store, per-criterion workflow or dashboard.

## Design

Starting point: [#9439](https://github.com/aws-e/adp/pull/9439) at `70c47b059c1c3d357cfb810c24df7a83292cc67b` is unmerged; [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Paths introduced by #9439 become available only after the foundation merge; do not assume they exist on current main.

Reuse existing evidence-chain and result API/CLI projection paths. Observe source -> normalized record -> admitted evidence -> selected requirement revision -> projected result, including attempts/gaps. Re-read current source policy for API/CLI reads and revocation; prior ingestion authorization is not current read authorization. Keep tenant/project/cell boundaries and publication policy. Prefer shared observation snapshots for related assertions; no new dashboard or SSO scope.

**Existing provider supplement integration:** This slice also owns `S14-AC-05` from the already accepted S14 scope. The combined foundation currently refuses S14 pass outcomes; restoring its producer/oracle/consumer integration belongs here. Connect complete/missing/stale seven-provider evidence and current revision checks through both pilot and closure consumers. Reuse the existing protected provider proof and source reader; a bare pass claim or old binding cannot qualify. Reuse merged #9449/#9605; do not reimplement providers or reset that passed node. This is code integration followed by the existing live qualification obligation.

**Owned files / existing entry points** (related fixes allowed when needed for the stated behavior):

- `modules/insights/poc/devlake/evidence_chain.py`
- `modules/insights/poc/devlake/native_source.py`
- `modules/insights/tests/devlake_poc/test_s05.py`
- `modules/insights/tests/devlake_poc/test_s06.py`
- `modules/insights/tests/devlake_poc/test_s13.py`
- `modules/gateway/src/insights_results/routes.py`
- `.github/workflows/devlake-poc-native-source.yml`
- `modules/insights/poc/devlake/criterion_inventory.py`
- `modules/insights/poc/devlake/verify_campaign.py`
- `modules/insights/poc/devlake/source_reader.py`

Reuse the existing receipt shape, `_pilot_pins`, scenario references, protected source workflows, artifact reader and `verify_campaign` pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Fixed clocks/identities and external transport doubles may prove code behavior; they never earn a live result. Write a meaningful positive path before extending its negative matrix. A refused input, inventory row or helper unit test alone is not completed behavior.

Prerequisites: [#9727](https://github.com/aws-e/adp/issues/9727) must merge before implementation; it supplies the preceding shared consumer revision. All acceptance owners and successors are listed in the recovery index. Source/definition bindings, registered target, protected connection and finalizer readiness remain coordinator-owned, unverified prerequisites for **live launch**, not code implementation.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Drive existing S05/S06/S13 entry points, produce source-bound results and independently compare API/CLI projection and current policy through both consumers. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | Wrong requirement revision, missing chain link, foreign result, stale grant or revoked source must fail the relevant scenario rather than be hidden in aggregate counts. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | Merged nine-criterion integration with independent expected outcomes; live remains unaccepted. No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected existing tests under `modules/insights/tests/devlake_poc` and the listed scenario suites, plus required `DevLake POC / verify` and provider/Gateway checks when affected. The developer resolves all current-scope findings in the same PR. Handoff reports code pass/fail and live `not-run` separately. Use `Refs #9437`, never auto-close the umbrella or original live issues from a code merge.
