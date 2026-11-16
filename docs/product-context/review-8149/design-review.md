# Product Context: executable design and backlog refinement

## Verdict and boundary

**Design reviewed and inert flow reconciled; not accepted for execution.** The corrected backlog
provides current, cited Product understanding across repositories, documents and
previous service results. It retains all EC-01–08 outcomes, personal Knowledge,
native Product/source ownership and the separately owned catalog epic #8238.
This documentation change does not implement those capabilities. The coordinator
subsequently reconciled the registered flow to the reviewed backlog, preserving
its pause and unanswered acceptance gate.
The [verification record](verification.md) lists executed checks, dependency
prerequisites and remaining evidence limits.

The original answer story combines a retrieval service with a full human/agent
client rollout. The task-context story combines evidence packaging with two
runtime integrations. Split those two cohesive outcomes, not every technical
layer: S3/S15 and S8/S16 respectively. The other stories become Medium through
reuse and explicit scope limits. Evaluation issues are Small run-only work.
Size includes implementation, integration and tests, not just lines changed.

## Evidence and review coverage

Reviewed on 2026-11-11 at source `922a8fcbc` (base implementation includes merged
plan PR #9806). Git status was clean on `agent/issue-8149`; no pending base merge
conflicts existed. The review read the current epic/amendments, every core story
#9789–#9801, evaluations #9802–#9804, parent #5411 and retained #8238/#8266.
No owner or completion boundary transfers from those separately owned issues.

The [Context build and deployment paths](deployment-entrypoints.md) identify the
components this epic changes, their packaging dependencies and release order.
The source-linked findings below establish the storage, authority and transport
contracts that matter to implementation. Repository-wide generated file lists
are omitted; they add no acceptance requirement for these stories.

Reproduce the backlog, graph and source-link checks from the repository root:

```bash
python3 docs/product-context/review-8149/validate_review.py
python3 scripts/check-public-docs.py
```

No live AWS account, deployment identity, external image content or provider
export was inspected in the design review. S12 verifies the selected installed
artifacts and schema; it does not need to classify unrelated repository files.

## Existing behavior and material corrections

| Finding and consequence | Source evidence at the reviewed tree | Corrected ownership/design |
|---|---|---|
| Product structural verbs deliberately fail closed; removing guards alone could select repository-global artifacts. | [Product admission](../../../modules/gateway/src/agentauth/product_knowledge.py#L14), [legacy structural reader](../../../modules/agent-context/door/structural_backend.py#L63) | S2 adds qualified readers before relaxing matching allowlists. Never fall back to global storage. |
| Product storage and L5 durable records already exist. A new table per conceptual noun duplicates lifecycle state. | [Context migration 018](../../../modules/agent-context/alembic/versions/018_product_context_storage.py#L15), [L5 migration 016](../../../modules/agent-context/alembic/versions/016_l5_contributions.py#L17) | S1 adds one publication header and one typed record relation; reuses assets/runs/storage/L5 receipts. S14 adds one configuration history relation. |
| Worker output reads are not the required immutable checkpoint interface. | [Object command](../../../modules/gateway/src/knowledge/ingestion_storage.py#L30) | S1 admits digest/version-bound artifact references; S9 restores only compatible, explicitly authorized prior references. No broader prefix credential. |
| The proposed `agent_context/understanding/` package is not copied into the current images. | [Build staging](../../../codebuild/bs-agent-context-image.yml#L35), [Door packaging](../../../modules/agent-context/images/context-mcp/Dockerfile#L20) | Put server readers under `door/understanding/`, Gateway mutations under `knowledge/`, pure wire contracts in `adp-common`. S9 explicitly packages shared contracts into ingestion before importing them. |
| Task bootstrap already admits four immutable input artifacts and verifies their content digest. A second route/protocol would duplicate it. | [Protocol](../../../modules/agent-factory/agent-worker-image/lib/task_protocol.py#L74), [host reader](../../../modules/agent-factory/agent-worker-image/lib/task_host.py#L675), [task artifact API](../../../modules/gateway/src/tasks/artifacts.py#L215) | S8 produces the package; S16 binds it through existing task artifacts before input freezing and rechecks source access on read. No new NDJSON protocol. |
| Wave runner can execute selectors but intentionally cannot accept integration/live cleanup. | [Runner](../../../modules/agent-context/eval/product_context/runner.py#L178) | S11 owns fixture/cleanup/report plumbing; each feature owns its selectors. Final enhanced comparison and installed selectors belong to S12. |
| Qualified baseline and promotion preparation are already merged. | [Hold policy](../../../modules/agent-context/deployment-policy.json#L1), [CI run](https://github.com/aws-e/adp/actions/runs/42852313290) | Retain preparation, do not recreate it. GitHub readback confirms successful run/source `42a61b40a9ad7337649c5bbc2717a4b9d5b3858a`; the supplied two 14/14 result claim is not independently rerun here. |
| Profile's public peer-request route still returns deferred status. | [Peer route](../../../modules/gateway/src/products/routes.py#L1278) | S1 specifies envelope; S9 implements indexing receiver/readback; #8266 independently wires the existing Profile facade. Do not require entire peer-epic closure. |

### Data flow and smallest sufficient storage

Existing Product/source APIs resolve identity and authorization. S14 saves
configuration separately from execution progress. S9 materializes one snapshot
and invokes selected S2/S6 producers. S1 admits metadata only after exact S3
version/digest validation. S10 reads existing L5 envelopes. S3 composes authorized
evidence; S4/S5/S7 derive bounded views. S15 exposes answers in existing clients.
S8 packages evidence; S16 integrates its actual task consumption. S12 owns the
compatible installed release and final proof.

S1's **proposed** two additive Context relations are:

- `understanding_publications`: UUID, tenant/Product, asset or qualified L5
  reference, binding generation, source revision/hash, producer/version,
  configuration revision, current attempt, state, exact artifact manifest and
  timestamps. Unique source/generation/revision/producer/configuration identity
  reconciles retries to the original publication ID. Currentness follows the
  existing source/attempt registry, not a competing scheduler.
- `understanding_records`: publication ID, qualified record ID, kind, native
  reference, typed JSON payload, evidence references and optional from/to/type
  columns for directed relationships. Primary key publication/record ID; scoped
  indexes support bounded reads. Corrections are append-only annotation records
  with actor, expected record revision and original-evidence references. This
  avoids separate entity/edge/item/annotation persistence frameworks.

Foreign keys/constraints validate publication scope and references. Imports retain
native IDs; new Context records receive UUIDs. No name-based identity, numeric
confidence conversion, new DDB table, bucket, credential path or graph database.
S14's configuration history is unique by tenant/Product/revision and stores a
validated JSON document; optimistic update locks the Product/current config.
Use the real Context Alembic head at implementation time, not a reserved filename.
Rollback disables new writers, retains additive history/tombstones and runs
compatible readers; do not drop nonempty evidence or encryption settings.

### Contract decisions shared by all stories

New understanding payloads use `schema_version: 1`; existing task transport
retains its `schema_version: "1.0"` and current artifact envelope. Authentication supplies tenant and
actor; Product selectors are checked against current membership and frozen task
authority. A record response contains `record_id`, `kind`, `native_ref`,
`source_revision`, `producer`, `evidence_refs`, `origin`, `coverage` and relevant
configuration/publication revisions. Origin is extracted, documented, inferred
or observed, never implicitly upgraded. Unknown, conflicting, disconnected,
superseded and revoked are distinct. A citation resolves an exact authorized
source span/artifact, not merely a URI that exists.

Human reads use current Product access; shared configuration/correction writes
reuse owner/platform-admin management authority. Agent mutation is separately
delegated and checked through the existing mediation path, never read admission.
Use existing denied/not-found behavior without confirming foreign identities;
409 means revision conflict, 422 invalid shape/bounds, 503 unavailable required
capability. Valid partial results return 200 with coverage and omissions. Async
index admission returns 202 and an independently readable operation receipt;
idempotent replay returns that original receipt, conflicting content returns 409.

S14 `GET/PUT /agent-context/products/{product_id}/configuration` stores selected
Profile bindings or Context assets, enabled capabilities, supported engine keys,
refresh policy and existing compute/model/concurrency ceilings. PUT supplies
`expected_revision`; GET returns requested/effective configuration, revision,
dependency reasons and availability separately from indexing progress. Unknown
engines fail validation. Defaults use existing search, isolated parsers and a
single documentation adapter; no engine marketplace or auto-installation.

S1 defines, and S9 implements, proposed versioned index-request POST/GET under
`/agent-context/products/{product_id}/index-requests`. Input freezes `project_id`,
`profile_revision`, source selectors with binding generation/native revision,
`configuration_revision` and idempotency key. Gateway re-resolves all sources and
the Project relation under current caller authority. It uses existing Product
operation/run records; receipt contains operation ID, frozen revisions, per-source
run IDs, state and status URL. GET reauthorizes independently. Lost acknowledgement
reconciles the same operation; revoked or changed sources cannot launch fresh work.
The Profile owner #8266 retains its facade and UI work; S9 provides a receiver
milestone, not permission to enable that facade early.

S2/S6 adapters accept the server-created snapshot, producer/configuration version,
bounded stage budget and admitted compatible checkpoint reference. They return
typed records, evidence manifest, analyzed revision, coverage and a checkpoint
reference. The scheduler owns retries; adapters do not create queues or grants.
Initial structural support is Python/TS-JS files, symbols, imports and statically
resolved calls. Existing framework/IaC facts may contribute; runtime discovery
and universal cross-language inference are excluded.

S3 `POST .../explain` accepts question, qualified source filters, max_items
(20 default/50 maximum), max_tokens (4000/16000) and freshness policy. It returns
sections, claim-to-evidence links, corrections, mixed revisions, coverage and
truncation. Recheck authority before model input and response release. A model
may format supported facts; citation IDs outside the admitted set are rejected.
No new durable answer cache is required. S15 wires existing Chat tools and Ask,
MCP discovery/mediation and CLI to that same contract; no parallel chat runtime.

S4 trace is an ordered bounded traversal (depth 3 default/8 maximum; 200 nodes).
S5 map is a grouping of the same authorized records with a list-first accessible
Explore view; no new graph visualization dependency is required. S7 accepts
either a qualified target or a diff (not both), pinned base/head and at most
32 KiB of UTF-8 diff text; the complete MCP envelope must remain below 65,536
bytes. Missing revisions, dynamic edges and heuristic test recommendations are
explicit, never a definitive no-impact result. These operations do not execute
suggested commands. Sort by qualified ID for deterministic truncation.

S8 `POST .../prepare` returns package ID, evidence/source/configuration revisions,
constraints, omissions, expiry and content digest; at most 64 KiB serialized and
4000 default/16000 maximum tokens with the tokenizer assumption recorded.
S16 uploads/binds a package through the existing artifact service **before**
freezing task input. Reserve a slot within the existing four-artifact limit; if
none is free, omit optional enrichment explicitly rather than rewriting the
assignment. The existing host supports a 256 KiB artifact read independently of
its 64 KiB control frame. On later read, revalidate Product/source access and
expiry; deny the whole immutable package if any protected content is invalid
rather than silently changing its digest. Already consumed text cannot be
retroactively erased; resumed/retried consumption must revalidate. Human task
inspection uses the same source checks, not just artifact ownership.

### L5 capability boundary

All five kinds in [the existing envelope](../../../libs/python/adp-common/src/adp_platform_common/l5_contributions/contract.py#L6)
are required for replay/invalidation: Security, DevOps, FinOps, Transform and
Well-Architected. Existing Context receipts are not a new source of authority.
S10 maps their admitted summaries and native evidence references through one
adapter, using existing current-authority and usage-receipt clients. Additional
detail is fetched only through supported owning-service read APIs. Do not build
five provider SDK integrations. Native opaque memory/export is **unavailable
unless verified**; DevOps already represents this explicitly in
[its translator](../../../modules/L5-services/src/l5_services/devops/context.py#L57).
Unsupported extra detail does not block admitted summary reuse. W3 needs one
real prior result and a later actual task decision, with independently observed
assessment-count delta zero. Synthetic five-kind replay is not that live proof.

## Actionable backlog and size

The repository [issue snapshots](../../delivery-flow/plans/adp-8149/issues) contain
the corrected six-section bodies and concrete AC/scenario contracts. Paths remain
advisory. S13 stays deferred. No requirements are hidden in mandatory file lists.

| Story | Final size and implementation boundary | Simplification / verification ownership |
|---|---|---|
| S1 #9789 | Medium: two relations, wire types, exact-artifact admission and corrections | Reuse assets/runs/L5 receipts; own transactional/replay/authority tests. |
| S11 #9790 | Medium: existing evaluator fixture/cleanup/CI plumbing and bounded baseline comparison | Qualification already done; feature owners implement feature selectors; S12 owns final enhanced comparison. No mandatory candidate engine bake-off. |
| S14 #9791 | Medium: one versioned configuration, existing Setup forms and thin API/CLI/tool adapters | No separate config framework; existing management/delegation boundary. UI behavior needs real component tests. |
| S9 #9793 | Medium: extend existing queue/stages/status and index-request receiver | No new orchestrator; contract producers unblock local work before S2/S6 exist. |
| S2 #9794 | Medium: one isolated parser adapter and Product-safe graph-disabled reader | No parser rewrite or graph service; pinned known-edge tests. |
| S6 #9795 | Medium: one documentation adapter, scoped sections and simple list/read clients | No custom tours engine or replacement mandate; reuse S9 checkpoint recovery. |
| S10 #9792 | Medium: five-kind normalization through existing publication/read clients | No peer DB or provider-memory integration; real later task proof stays with S12/S16. |
| S3 #9796 | Medium: retrieval/evidence assembly and human-authorized API | Split client rollout into S15; no new cache or chat runtime. |
| S15 #9831 | Medium: API-backed CLI/MCP and existing Ask/Chat rendering/tool path | Independently verifies real transport, delayed Product switches and citation parity. |
| S4 #9797 | Medium: traversal plus thin transport adapters | No runtime topology discovery; unknown transitions terminate explicitly. |
| S5 #9798 | Medium: grouping/read model and accessible list-first Explore | No mandatory viewer; S4 trace drill-down remains optional. |
| S7 #9799 | Medium: pinned diff mapping, recommendations and small read-only panel | No test execution or universal completeness; stale/ambiguous revisions fail explicitly. |
| S8 #9800 | Medium: package assembly/read operation and bounded artifact-ready output | Split runtime consumption into S16; no new transport. |
| S16 #9832 | Medium: bind/revalidate existing task artifacts across host/SDK paths | No task-grant mutation; test actual consumption and human read isolation. |
| S12 #9801 | Medium remaining: exact grouped release, final enhanced comparison/live report and cleanup | Hold already done; relevant packaging and release paths are documented. Default to two backend/worker activations including recovery; an explicit owner amendment recorded in S12 and the scoped private activation ledger can extend that campaign without resetting history or waiving acceptance. |
| W1/W2/W3 #9802/#9803/#9804 | Small each: run-only evidence assessment after named terminal source | No new fixtures in evaluation issues; defects return to owning story. |
| Retained #8238 | Separately owned epic, not sized as an executable story | Catalog/Portfolio scope and native parent unchanged; no duplicate catalog work. |

S1/S11 can proceed independently. S14 follows S1; S9 follows S1/S14; S2/S6
follow S1/S9/S11; S10 follows S1; S3 follows S2/S6/S10; S15 follows S3 and is
W1's complete source. S4/S5/S7 follow S2/S3 and the W1 evaluation. S8 follows
S3/S10 and S4/S5/S7 for integration order; S16 follows S8 and is W2's complete
source. W3 retains its existing deployment gate, S12 and final evaluation.

## Independent tests and evaluation reconciliation

Every story implements its own planned selectors before its PR is ready. Existing
tests are regression evidence only. Use real local PostgreSQL for transactional
tests, real Gateway/Door transport for authority checks, frontend Vitest/served
browser tests for UI assertions, and the installed host/SDK path for consumption.
A Python helper returning expected UI fields does not prove a browser interaction.

Fixture contract: two Products and two tenants; same repository at distinct
revisions; personal registration; pinned Python and TS-JS repositories plus a
document; independently authored expected symbol/edge/span and answer-fact data;
a versioned native L5 envelope for every kind. Fix clock, seed and parser/model
configuration where relevant. Allocate unique owned fixture namespaces, bounded
polling with a declared deadline and cleanup observers independent of the writer.
Test missing source access, duplicate/lost acknowledgement, late generations,
body-only edits, config conflicts, malicious source instructions, graph disabled,
partial optional providers and maximum/over-limit payloads. Compare observed
records against the fixture oracle, not a serializer's own output. For model
wording, score supported facts/citations and task outcomes, not exact prose.

S11 retains completed baseline qualification and fail-closed controls. Its
pre-merge outcome does not require enhanced features that depend on it. Evaluate
existing parser/documentation paths first; record candidate license/version and
availability, run at most a useful bounded comparison, and select the baseline
when an optional alternative is unavailable. Feature owners wire their own
selectors into the shared runner. S12 runs direct/current/enhanced comparison
after all producers/clients exist. Provider access blocks only that later live
claim, not code or isolated integration.

The original manifests have four cases per original story, yielding 32/48/52
cumulative cases. Keep those IDs; move only their client/consumption subclaims
to new story ACs and add three independent cases each for S15/S16. The proposed
manifest therefore derives **35/54/58**, not a target count. Existing runtime
`cases.json` is intentionally unchanged in this design PR; the proposed manifest
and exact sanitized flow revision are in the plan directory. S11/feature owners
implement the changed selectors; the coordinator reconciled bound case IDs,
count predicates and terminal sources together in the inert revision. Do not
submit the public placeholder proposal or auto-approve a gate.

Pre-merge: owner tests and isolated wave integration. Post-merge: exact-source
automatic evidence producer, with source/ref verification before protected
credentials. Post-deploy: real UI/Chat/CLI/MCP, installed artifacts/schema,
source refresh, actual task reuse and cleanup. Required blocked/skipped/not-run
cases remain incomplete. Counter checks supplement, never replace, independent
assertions and provenance.

## Deployment/build audit and release order

See [Context deployment paths](deployment-entrypoints.md). Build filters now include common/pipeline/migrations. However,
ingestion does not currently install `adp-common`; S9 must add installation and
its matching image-selection coverage if its new adapter imports shared types.
This is a proposed new dependency, not evidence that today's installed ingestion
already contains an outdated library. New code must reside in copied packages.

1. Keep the existing Context automatic hold; build and CI continue. Preserve
   automatic Gateway/frontend pipelines and backward-compatible disabled states.
2. Build compatible Gateway, Door, ingestion and task-runtime artifacts from
   reviewed sources, including their packaged libraries. Record digests, Context
   and Gateway schema heads and CLI/frontend revisions; never use newest tags as
   proof. No new IAM/resource work is part of this design.
3. Under existing deployment authority, apply additive Context migrations before
   enabling new writers, then activate the selected Door/worker set together.
   Auto-shipped Gateway/UI must tolerate absent schema/capabilities until then.
4. S12 records activation count and installed readback, runs W3 and cleans only
   owned fixtures. Rehearse rollback in isolated integration. If needed, one
   compatible recovery activation counts toward the maximum two; retain history,
   tombstones and encryption state, disable new admissions before rollback.

## Coverage audit and remaining uncertainties

| Spec section | Review result and remaining boundary |
|---|---|
| Description | All original outcomes retained; two bounded splits; separate #8238/#8266 ownership and completion explicit. |
| Impact | Authority, immutable evidence, optional engines, client leakage and cost bounded. Review spend is chargeable to the existing $2,000 total, not a new allowance. Actual settlement was not accessible/queried; unknown is not zero. |
| Design | Actual storage, authority, artifact, queue and transport reuse verified. Approved story contracts replace new frameworks and resolve previously unspecified wire shapes. |
| Deployment | Context, Gateway/frontend and task-consumer build/release paths analyzed. No live image/account/role/IAM verification, dynamic shell closure or external-image reproducibility claimed. |
| Validation | Original IDs retained, new subclaims mapped, planned tests labelled, runnable baseline distinguished from missing feature selectors. New evaluation bindings require coordinator reconciliation, not another production gate. |

Before live work, S12 needs protected target/access and a prior readable native
L5 result; missing optional provider exports do not block summary reuse. Before
flow acceptance, the coordinator must refresh actual preparation/review spending against the existing $2,000 total, $200/run,
five concurrent actions and original fourteen-day expiry. This review changes
none of those values or their enforcement. Completion of this design PR is not
epic completion, deployment acceptance or acceptance of the delivery flow.
