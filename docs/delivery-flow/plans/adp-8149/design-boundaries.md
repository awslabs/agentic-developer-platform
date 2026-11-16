# Product Context implementation boundaries

Status: refined 2026-11-11; the registered flow remains paused and unaccepted. The central [architecture](../../../product-context/architecture.md) and [source-backed approved contracts](../../../product-context/review-8149/design-review.md) govern this revision. S1 uses two additive relations and already packaged Gateway/Door paths, not one table or service per noun.

## Source lifecycle and retained imports

Follow [current Product Knowledge behavior](../../../product-onboarding/product-knowledge.md): connection loss/unlinking/source replacement stops new ingestion and refresh; it does not itself delete imported content. Disabling refresh stops future scheduling and may let an already authorized attempt finish. Product membership continues to govern retained imported content.

Distinguish three events in every producer, cache, query and task case:

1. Connection/ingestion grant unavailable: no new source use; retained admitted imports remain readable under current Product access, with stale/disconnected coverage.
2. Context entry removed, active attempt invalidated or caller read access revoked: deny affected reads and derived citations under the existing registry contract.
3. L5 contribution invalidation/read-authority revocation: follow that contribution's monotonic tombstone and current-authority contract across projections/receipts/caches.

“Revoked evidence” in the stories means the latter read-invalidating events; never turn every source-connection outage into universal read denial or physical deletion. Retention/physical deletion remains a separate existing lifecycle.

## S1/S9 exact artifacts and checkpoints

Current `knowledge/ingestion_storage.py:object_command` does not supply the required version-pinned output/checkpoint contract: supplied output VersionId is ignored, head loses it, and ordinary worker output grants are current-attempt-only.

S1 owns proposed artifact-reference/read admission and S9 the resume consumer. Add server-resolved operations through the existing signed ingestion-control API: admit an artifact reference with digest/S3 VersionId; read its exact version; and restore a compatible prior checkpoint. Resolve immutable object key/version from an admitted record, never a caller-selected Product prefix. For prior-attempt reads verify the same authorized asset/binding generation, compatible source/producer/configuration and a current attempt grant, then permit only the enumerated object version. Keep ordinary writes confined to the current attempt. Test forged versions, another asset's checkpoint, incompatible configuration, removed Context entry and stale callback grants.

S1 also owns a proposed authenticated human correction API: POST/GET `/agent-context/products/{product_id}/items/{item_id}/corrections`. Product owner/platform admin may create a shared correction using expected record revision and evidence references; ordinary authorized readers may inspect it. Record actor/time and immutable original source attachment; return 409 on stale revision and never rewrite native source facts. S15 owns correction/source-owner navigation.

## S14 configuration sources and mutation authority

A source selector supports either an existing Profile source binding or a registered Context asset (including document, URL and verified S3 upload), with a discriminator and immutable ID. Resolve each selector server-side to its current Product registration and authorized source; do not require a document to have a repository binding.

Human configuration GET follows Product read access. Shared configuration PUT follows the existing storage-management boundary: Product owner or platform admin, plus current Product access and optimistic revision checks. Membership alone is insufficient. This scope does not create a new default-write role.

For agents, expose proposed `knowledge___configuration` read and `knowledge___configure` mutation descriptors through the existing mediation path. Mutation has a distinct admission function; never route it through `require_read_admission`. Require an explicitly delegated configuration-write tool grant in the current task/agent binding, grounded in the same owner's management authority; scope comes from that signed binding. Revalidate grant/owner authority on each mutation. Discovery does not grant the tool. Deny read-only members, ungranted agents, forged Product IDs and revoked delegation. API/CLI/tool adapters call the same configuration service; register new routers explicitly in `knowledge/routes.py`.

## S3–S8 client and transport ownership

- S3 owns retrieval and the answer API/router; S15 #9831 wires existing Chat generation/tools, Ask, MCP and CLI. Assert the actual Chat request invokes retrieval under server-bound Product and model budget, not just an evidence renderer. S15 owns correction/source navigation.
- S4/S8 extend both Product operation admission and `internal/tools_knowledge.py:require_read_admission` for trace/prepare, with authenticated discovery/call tests. Unsupported operations remain denied.
- S5 implements the CLI's map view as well as UI and MCP. S7 owns a concrete `ProductImpactPanel.tsx` in Context that renders the same impact/test-recommendation contract.
- S7 inline diffs are limited to 32 KiB, with the complete native tool envelope below the existing 65,536-byte limit. Larger inputs are rejected with guidance; a larger artifact-input extension is outside this first contract. Test the maximum valid and oversized requests through the actual MCP mediator, not just HTTP.
- S8 produces the package; S16 #9832 reuses existing task artifact API and `task_host._input_artifacts`. The protocol already carries four digest-bound references and supports 256-KiB artifact reads outside the 64-KiB control frame. Bind before freezing input; never append to a frozen assignment or replace transport schema `1.0`. No new NDJSON protocol or artifact endpoint. If no slot is free, omit optional enrichment. Reauthorize source access/expiry at consumption and human inspection; deny an invalid immutable package rather than changing its digest. Test actual host/SDK consumption, maximum package, foreign refs and revoked evidence.

## Dependency and shared-file handoffs

S14 merge acceptance proves immutable configuration and unchanged source lifecycle; S9 proves actual scheduling suppression. S9 merge acceptance uses deterministic contract producer adapters; S2/S6 provide real producers, joined in W1 evaluation. S10 merge acceptance uses a controlled later-consumer adapter and current-authority checks; combined client proof follows S15 in W1 and actual task-startup reuse follows S16 in W3. S1 defines frozen Profile index-request/receipt schemas; S9 implements the receiver/status using existing Product operations and runs. #8266 retains its separate deferred Profile facade until receiver qualification.

S9 owns `capability_plan.py` and integrates S2/S6 adapter registrations. S2/S6 supply their implementations; integrate registration changes in S2 then S6 order through the existing merge queue, without turning the advisory file plan into locks or failure rules. S3 integrates shared Door/Product admission and human query wiring after S2/S6; S14 owns configuration routes. S12 is the cross-story integration role. Each issue still has a single owner for its behavioral contract.

## Preparation, financial envelope and release recovery

S12's hold and bootstrap-event preparation are already merged. Revalidate later unrelated-build controls; do not recreate preparation. Gateway/frontend autos continue. The [Context build/deployment paths](../../../product-context/review-8149/deployment-entrypoints.md) identify relevant packaging dependencies. S12 binds the final release and checks changes affecting those artifacts; no repository-wide inventory is required.

Every live Context activation, including rollback/restoration, counts toward the two-rollout ceiling. Rehearse destructive recovery against isolated fixtures; do not plan a deploy/rollback/redeploy sequence that consumes three live promotions. Reserve the second live activation for correction or safe restoration if needed. Further live rollout requires an explicit revised plan; restored old behavior is not falsely accepted as the new capability.

The $2,000 ceiling covers preparatory and delivery AI usage together. Before registration, sum verified preparation costs and outstanding reservations from the attributable preparation runs; do not subtract unrelated Product activity. Set the flow's available cap to the remaining allowance, unless a verified shared accumulator already enforces the single combined ceiling. Run cap is at most $200 and no greater than remaining flow/chain allowance. Verify effective limits through the existing financial read API; fields in a draft JSON are not proof of applied limits.

## Completion ownership

S12 closes this understanding delivery only after its required live contracts pass. Existing epic owner PranavSharma1000 retains scope/acceptance accountability; the selected S12 executor fills the integrator role. The flow may complete independently of the retained #8238 Portfolio/catalog work, but #8149 must not be declared fully accepted/closed while any retained required child outcome remains incomplete.
