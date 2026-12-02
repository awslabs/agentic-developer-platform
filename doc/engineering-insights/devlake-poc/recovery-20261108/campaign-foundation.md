## The problem in plain terms

The POC has working connector code but cannot yet demonstrate the remaining acceptance behavior. One oversized repair has repeatedly stalled.

**The fix in one line:** Land the reusable code already in PR #9439 with an honest, executable incomplete-readiness result; this is a foundation merge, not campaign qualification.

## Description

Native issue: [9723](https://github.com/aws-e/adp/issues/9723). Bounded successor work for #9437 under [POC epic #8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer, with the requesting Codex coordinator owning integration and consolidated review findings. Completion means **merged implementation**. The existing operations owner runs live #8894; #9111/#9112 retain live acceptance.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Original acceptance ownership stays with S01–S13. This slice contributes: Existing eight implemented pilot integrations; no new criterion pass. The recovery index maps every outstanding predicate once; no original ID is retired.

## Impact analysis

Existing connectors, campaign consumers and evidence boundaries change only as needed for this outcome. Missing evidence remains `not-run` or failed. Code tests use isolated transports; no cloud or provider mutation. Use the accepted flow budget; do not reset spend/attempts or request a new run for each small finding. No new framework, service, store, per-criterion workflow or dashboard.

## Design

Starting point: [#9439](https://github.com/aws-e/adp/pull/9439) at `70c47b059c1c3d357cfb810c24df7a83292cc67b` is unmerged; [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Paths introduced by #9439 become available only after the foundation merge; do not assume they exist on current main.

Reuse PR #9439 commits on branch `agent/issue-9723`, in [replacement draft #9732](https://github.com/aws-e/adp/pull/9732) bound to this issue, and integrate current main/#9605. Native PR ownership permits adoption only for the same issue, so do not attempt to transfer #9439's binding to #9723. Preserve the commit history and prior review findings; do not rebuild the code or another framework. Review the existing protected authority, sealed checkpoint restoration, native completion operation and eight implemented criterion paths. Retain failure/expiry cleanup independently of a successful pilot. The coordinator found 22 conflicting files against current main on November 8; reconcile both the retained source/authority evidence and #9605 provider behavior rather than taking one side wholesale. Missing producers must still prevent launch before effects or the timed soak. Keep all 44 criterion identities and explicit missing links. Remove claims that this merge completes #9437 or earns live acceptance. Previously reported missing producer coverage is owned by the successor issues in the recovery index; all other correctness findings on retained code remain in scope. Review the existing diff in functional groups; avoid adding source integrations, unrelated platform changes or new abstractions here. Resolve conflicts with #9605 without reverting provider behavior.

**Owned files / existing entry points** (related fixes allowed when needed for the stated behavior):

- `modules/insights/poc/devlake/resume_campaign.py`
- `modules/insights/poc/devlake/checkpoint_store.py`
- `modules/insights/poc/devlake/criterion_inventory.py`
- `modules/insights/poc/devlake/verify_campaign.py`
- `.github/workflows/devlake-poc-qualify.yml`
- `.github/workflows/_devlake-poc-window.yml`
- `modules/gateway/src/orchestration/devlake_completion_routes.py`
- `modules/gateway/src/orchestration/devlake_completion_pass.py`

Reuse the existing receipt shape, `_pilot_pins`, scenario references, protected source workflows, artifact reader and `verify_campaign` pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Fixed clocks/identities and external transport doubles may prove code behavior; they never earn a live result. Write a meaningful positive path before extending its negative matrix. A refused input, inventory row or helper unit test alone is not completed behavior.

Prerequisites: Existing PR #9439 at `70c47b059c1c3d357cfb810c24df7a83292cc67b` and merged #9605. Source/definition bindings, registered target, protected connection and finalizer readiness remain coordinator-owned, unverified prerequisites for **live launch**, not code implementation.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Run existing authority, checkpoint, criterion-inventory and campaign entry-point suites: exact protected proof is consumed, interrupted sealed state restores, and the eight implemented paths remain usable. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | At the actual launch/resume entry point, absent configuration or missing producers prevents effects; wrong source/tenant/requirement pins and corrupt checkpoints are rejected. No incomplete pilot or cleanup can become pass. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | The replacement foundation PR for #9723 merged after current-contract review and required CI, with a published 8/41 implemented and 33/41 missing pilot baseline plus three additional closure gaps (or a more advanced evidence-backed inventory). No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected existing tests under `modules/insights/tests/devlake_poc` and the listed scenario suites, plus required `DevLake POC / verify` and provider/Gateway checks when affected. The developer resolves all current-scope findings in the same PR. Handoff reports code pass/fail and live `not-run` separately. Use `Refs #9437`, never auto-close the umbrella or original live issues from a code merge.
