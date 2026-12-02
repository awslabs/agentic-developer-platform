# DevLake POC recovery — 8 November 2026

The seven-provider implementation is merged in [#9605](https://github.com/aws-e/adp/pull/9605). The POC remains incomplete: [#9437](https://github.com/aws-e/adp/issues/9437) exhausted five development attempts while [#9439](https://github.com/aws-e/adp/pull/9439) still lacks 33 pilot and three additional closure integrations. Its current implementation is pinned at `70c47b059c1c3d357cfb810c24df7a83292cc67b`.

This recovery changes delivery units, not the POC's acceptance. Eight existing integrations plus the 36 explicitly assigned outstanding predicates cover all original 44. The requirement mapping remains in `docs/engineering-insights/devlake-poc/delivery-flow/acceptance-mapping.json`; source, definition, dispatch and requirement revisions remain distinct. No prior live result is created by this document or a code merge.

## November 10 scope correction

At the user's request, #9725 now completes three bounded product gaps: Jenkins/Argo source selection, manual advanced-field protection, and revocation during provider reads. Its [revised design](profile-discovery-evidence.md) replaces the eight-predicate campaign-integration contract. The original large branch is preserved; its private response-control service, cleanup APIs/migration and campaign harness are not required and must not be transferred into successor stories.

The original predicate lists below remain lineage, not a claim that #9725 supplies every producer or accepts those criteria. Existing Go/Gateway tests supply code evidence only. Missing campaign integrations and live observations remain explicit under #9437 and the original #8894/#9111/#9112 acceptance owners; the inventory must continue to refuse missing evidence. Before live launch, the coordinator must reconcile the remaining evidence gaps against the original contract rather than treating this story's merge as readiness. No original criterion is retired and no new story is introduced here.

#9726 consumes the normal Gateway and Go service contracts and existing fixture/retirement setup. It must not expect a private control service or the unmerged `/retire/sources/check` and `/retire/sources/credential` endpoints. Its [updated design](cell-iam-evidence.md) retains optional installation, IAM/TLS, service identity and mode wiring. #9729/#9730 continue to use existing recovery and cleanup entry points.

The reviewed #9726 implementation supplies runnable installation and partial S02 readbacks. Its consumers deliberately return `not-run` for the original criteria: service-registration observation, attributed deployed restart, all-client IAM/TLS renewal and fixture-to-registration integration still need code/integration under #9437 before the live campaign can pass. These are not satisfied by merging or deploying #9726. The bounded code story can close with its installation/readback checks; the original acceptance obligations remain open.

## November 11 code recovery

#9728 now follows the same bounded code/live split: reviewed S06/S13/provider
integration may merge while S05's unimplemented shared admission remains an
explicit integrated-acceptance blocker. Its revised [story design](lineage-results-policy-evidence.md)
and [recovery decision](../recovery-20261111.md) supersede the table's earlier
all-nine-path code completion expectation. All 49 original/supplemental criteria
remain required. #9729/#9730 must not inherit shared-service implementation or
claim live readiness from this merge.

## Delivery order and ownership

| Order | Native story | Bounded outcome | Original predicates contributed |
|---|---|---|---|
| 1 | [#9723](https://github.com/aws-e/adp/issues/9723) | Review and integrate the existing campaign foundation | Retain existing 8; no new criterion pass |
| 2 | [#9724](https://github.com/aws-e/adp/issues/9724) | Qualify two-provider execution through the Go connector service | S10-AC-01 |
| 3 | [#9725](https://github.com/aws-e/adp/issues/9725) | Complete Jenkins/Argo Profile onboarding (code contribution; full evidence remains open) | S01-AC-02, S10-AC-02, S10-AC-03, S10-AC-04, S11-AC-01, S11-AC-02, S11-AC-03, S11-AC-04 |
| 4 | [#9726](https://github.com/aws-e/adp/issues/9726) | Connect optional cell and IAM database observations to acceptance | S02-AC-01, S02-AC-02, S02-AC-03, S02-AC-04, S02-AC-05 |
| 5 | [#9727](https://github.com/aws-e/adp/issues/9727) | Connect normalized collection and durable ingestion to acceptance | S03-AC-01, S03-AC-02, S03-AC-03, S04-AC-01, S04-AC-02, S04-AC-03 |
| 6 | [#9728](https://github.com/aws-e/adp/issues/9728) | Connect lineage, result projections and current source policy to acceptance | S05-AC-01, S05-AC-02, S05-AC-03, S06-AC-01, S06-AC-02, S06-AC-03, S13-AC-01, S13-AC-02, S13-AC-03 |
| 7 | [#9729](https://github.com/aws-e/adp/issues/9729) | Complete correlated recovery and negative-build campaign evidence | S07-AC-02, S07-AC-03, S07-AC-04, S09-AC-03 |
| 8 | [#9730](https://github.com/aws-e/adp/issues/9730) | Complete recommendation and independently verified cleanup evidence | S08-AC-01, S08-AC-02, S08-AC-03 |

The integrated branch also needs the five existing S14 criteria restored through the campaign producer/oracle/consumer path: its current pass allowlist contains only the eight original integrations. The provider implementation remains merged and its passed node is preserved. These are existing acceptance obligations, assigned within the same recovery stories:

| Existing provider supplement | Integration owner |
|---|---|
| S14-AC-01: seven-provider served discovery and stopped-Go behavior | #9724 |
| S14-AC-02: provider authority, revocation and cursor negatives | #9725 supplies code regressions; full live evidence remains open |
| S14-AC-03: normalized collection, original facts and raw lineage | #9727 |
| S14-AC-04: tool qualification, ownership and cleanup | #9730 |
| S14-AC-05: complete/current provider evidence through pilot and closure | #9728 |

The current combined baseline therefore has 8 implemented original integrations, 36 remaining original integrations and 5 provider integrations to restore: all 49 required criteria. Track original and supplemental coverage separately; none of these code integrations substitutes for live qualification. No additional story, provider implementation or infrastructure module is introduced.

The foundation story reuses the existing #9439 commits on `agent/issue-9723` in a replacement draft PR. Native PR bindings cannot cross issue identity, so #9439 remains the historical review reference rather than being reassigned. Its merge condition is reviewed reusable implementation with an honest readiness refusal for missing producers. It does not complete the #9437 umbrella. Reviewers retain all correctness findings on included code; only unfinished source integrations are assigned to successor stories. There is no blanket approval of the current 203-file diff.

The original campaign slices deliver source operation -> independent oracle -> protected artifact -> existing pilot and closure consumers. The November 10 #9725 revision is a bounded product-code exception, with full campaign coverage still open. Reuse existing readers, runner, receipts and checkpoints. Shared observations can support several assertions. No new framework, service, secret store or workflow per criterion is required.

The code lane is sequential because these integrations share `verify_campaign.py`, `source_reader.py` and `criterion_inventory.py`. The coordinator prepares private environment bindings concurrently. Provider work #9449 remains passed. At most two activities run concurrently; independent preparation must not mutate shared campaign files. Each linked story lists actual files at the inspected revision and the merged prerequisite supplying them.

After all eight code slices: existing `release-and-qualify` (#8894) -> `pilot-evidence` (#9111) -> recommendations/finalization (#8895) -> `closure-evidence` (#9112). Use one release and one campaign. Keep >=48 hours, >=20 updates and the >=56-hour minimum launch window; repair within that campaign when authorized. Failure/expiry cleanup remains independently reachable.

## Existing flow amendment

**Applied November 8:** native plan v8 (`12fa32e809f8f706f761097c3240ca90ec731b3ae1a0dac0d881c93a59045bf5`), acceptance `2321b90a-5001-40ca-a5c4-35b2dacee24e`. The native budget receipt `0be8bd3c-d8e2-5ccf-9d09-353aa18868cf` enforces $150/run and $300/chain. Readback preserved $1,947.528851 spent and $90.680040 reserved, with $2,501 total. The old node is superseded with five attempts retained; all 16 passed nodes remain passed. Foundation code continues in [#9732](https://github.com/aws-e/adp/pull/9732).

Apply to `devlake-poc-8887` / `77273271-7f72-4388-a118-366d2c154cc5`, accepted v7 at preparation. Supersede only the failed scheduling node `pilot-evidence-integration`; keep its cost/attempts and #9437 acceptance umbrella. Replace its edges with the eight-story chain, after existing code evidence and merged provider expansion and before release. All passed nodes and their definitions remain unchanged. Existing live gates and acceptance owners remain.

The native preview must confirm preservation of every passed node, new dependencies, original scope and accounting. Changed policy bounds replace historical budget/retry supplements through native acceptance; the historic receipts and actual metered spend/reservations are retained. No direct state edits, retry resets, reservation deletion or replacement flow.

At preparation: $2,501 total; $1,947.528851 spent; $90.680040 still reserved; $462.791109 available. Seven interrupted requests have no trustworthy settlement and stay reserved. The $500 per-run admission ceiling cannot fit. Recovery proposes smaller enforced runs, targeting $150/run and $300/chain while keeping the total at $2,501. Native amendment/budget previews must confirm actual resulting limits before dispatch; never reduce admission holds without also enforcing the matching run ceiling.

The existing November 10 expiry has insufficient launch time. The recovery proposal renews the deadline through **November 17, 2026 23:59:59 UTC**, with a 21-day maximum flow lifetime. This bound is now in force under the native acceptance above. No extra AWS/credential authority is granted. The flow remains bounded if the remaining funds prove insufficient; report exact required work and cost instead of blindly retrying.

## Live prerequisites and closure

The coordinator must bind the registered target, protected environment connection, source/definition predecessors, finalizer owner and independently verified readiness. A follow-on source-binding preview found that the existing release node has prior execution history, so its revised runtime contract needs a successor address. Apply that runtime amendment after the code lane settles; preserve the active code execution now. The release must select the original 12 source receipts plus provider, foundation and final recovery merges (15 sources, within the native limit of 16), and resolve its workflow definition from the final recovery merge. The sequential chain and explicit prerequisites retain every intermediate recovery merge. Current accepted policy has no environment connection IDs; the release/finalizer nodes still carry an unresolved connection reference. Access to a devbox AWS role does not supply these operation bindings.

November 8 readback: the selected development AWS connection is assumable and has existing agent consent, but only narrow verification/investigation permissions. Campaign and publisher workflow environments are absent; the finalizer environment exists without secrets, variables or branch protections. These are live setup gaps, not code blockers. Before a live run, prepare the exact private configuration/handoff and follow existing deployment/data-deletion gates. IAM-only PostgreSQL with verified TLS, tenant/project/cell isolation, current source authorization, lineage, default-off connector infrastructure and separately optional collection remain required. Native GitHub/Jira integrations remain. Jenkins and Argo CD use disposable selected fixtures; provider supplements remain separate from original predicate identity.

Logical POC closure requires the complete live evidence, reviewed reuse recommendation and independently verified cleanup or explicitly authorized retained resources/cost. #9437 and the original live issues remain open until their required evidence is accepted. A blocked, failed or not-run required predicate is not completion.

## Verification of this recovery design

- Inspected #9439 at the exact source SHA above and #9605 merged November 5.
- Native epic parent links verified for all eight recovery stories.
- Checked every owned path exists at the inspected #9439 revision; files absent from main explicitly depend on the foundation merge.
- Checked all 36 outstanding criterion IDs appear once and, with the eight implemented IDs, equal the original 44.
- Native amendment preview/acceptance and execution readback are the authority for runtime state; this document is the design, not an execution receipt.
