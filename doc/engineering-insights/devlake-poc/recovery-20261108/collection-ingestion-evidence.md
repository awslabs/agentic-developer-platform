## The problem in plain terms

The POC has working connector code but cannot yet demonstrate the remaining acceptance behavior. One oversized repair has repeatedly stalled.

**The fix in one line:** Make backfill, normalized incremental collection and durable ingestion measurable through the existing campaign.

## Description

Native issue: [9727](https://github.com/aws-e/adp/issues/9727). Bounded successor work for #9437 under [POC epic #8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer, with the requesting Codex coordinator owning integration and consolidated review findings. Completion means **merged implementation**. The existing operations owner runs live #8894; #9111/#9112 retain live acceptance.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Original acceptance ownership stays with S01–S13. This slice contributes: S03-AC-01, S03-AC-02, S03-AC-03, S04-AC-01, S04-AC-02, S04-AC-03. The recovery index maps every outstanding predicate once; no original ID is retired.

## Impact analysis

Existing connectors, campaign consumers and evidence boundaries change only as needed for this outcome. Missing evidence remains `not-run` or failed. Code tests use isolated transports; no cloud or provider mutation. Use the accepted flow budget; do not reset spend/attempts or request a new run for each small finding. No new framework, service, store, per-criterion workflow or dashboard.

## Design

Starting point: [#9439](https://github.com/aws-e/adp/pull/9439) at `70c47b059c1c3d357cfb810c24df7a83292cc67b` is unmerged; [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Paths introduced by #9439 become available only after the foundation merge; do not assume they exist on current main.

Reuse #9605 upstream raw/tool/domain normalization and existing governed collection/export/ingestion paths. Compare native provider events, sealed batches and independently read admitted evidence. Test incremental replay, missing batches and rejected scope, then restart from the actual persisted cursor/checkpoint. Provider and source/definition/requirement identities must remain distinct. Do not introduce a parallel data model or custom event store.

**Existing provider supplement integration:** This slice also owns `S14-AC-03` from the already accepted S14 scope. The combined foundation currently refuses S14 pass outcomes; restoring its producer/oracle/consumer integration belongs here. Expose the existing real DevLake converters and cross-tool normalized query through campaign observations. Check original native values/raw lineage, cell isolation and unknown ambiguous joins; do not substitute source metadata or introduce a new data model. Reuse merged #9449/#9605; do not reimplement providers or reset that passed node. This is code integration followed by the existing live qualification obligation.

**Owned files / existing entry points** (related fixes allowed when needed for the stated behavior):

- `modules/insights/poc/devlake/native_source.py`
- `modules/insights/poc/devlake/cmd/collector-worker/internal/collection/export.go`
- `modules/insights/poc/devlake/cmd/collector-worker/internal/collection/incremental_checkpoint.go`
- `modules/insights/tests/devlake_poc/test_s03.py`
- `modules/insights/tests/devlake_poc/test_s04.py`
- `.github/workflows/devlake-poc-native-source.yml`
- `modules/insights/poc/devlake/criterion_inventory.py`
- `modules/insights/poc/devlake/verify_campaign.py`
- `modules/insights/poc/devlake/source_reader.py`

Reuse the existing receipt shape, `_pilot_pins`, scenario references, protected source workflows, artifact reader and `verify_campaign` pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Fixed clocks/identities and external transport doubles may prove code behavior; they never earn a live result. Write a meaningful positive path before extending its negative matrix. A refused input, inventory row or helper unit test alone is not completed behavior.

Prerequisites: [#9726](https://github.com/aws-e/adp/issues/9726) must merge before implementation; it supplies the preceding shared consumer revision. All acceptance owners and successors are listed in the recovery index. Source/definition bindings, registered target, protected connection and finalizer readiness remain coordinator-owned, unverified prerequisites for **live launch**, not code implementation.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Drive the S03/S04 entry points through controlled transports, including replay after an acknowledgement loss, and verify the observed rows/batches through both consumers. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | A duplicate/replayed batch, foreign scope, missing batch or changed normalization payload must not satisfy the corresponding acceptance predicate. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | Merged six-criterion integration, retaining live qualification as a separate phase. No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected existing tests under `modules/insights/tests/devlake_poc` and the listed scenario suites, plus required `DevLake POC / verify` and provider/Gateway checks when affected. The developer resolves all current-scope findings in the same PR. Handoff reports code pass/fail and live `not-run` separately. Use `Refs #9437`, never auto-close the umbrella or original live issues from a code merge.
