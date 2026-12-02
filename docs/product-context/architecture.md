# Product Context: unified understanding architecture

**Decision date:** 2026-11-10.

**Status:** Records the architecture direction agreed in the Product Context
discussion. Implementation, wire-schema extensions and engine qualification
remain work to deliver. This document does not claim that the combined interface
or the candidate integrations are deployed.

**Scope:** A generic capability for any onboarded Product, covering multiple
repositories, documents and exposed service knowledge. This is the canonical
understanding architecture under the [central Product Context document](README.md).
Candidate engines contribute through adapters; no particular upstream project is
a required dependency.

## 1. Outcome and relationship to existing architecture

Give humans and agents one place to understand a Product: how its components
work, how they connect, what has changed, and what its services have learned.
Retain source evidence so an explanation can be checked against code, documents,
investigations and observations.

Product Context provides a normalized access and understanding layer over
information whose authoritative owners remain the Product Profile, repositories,
documents and specialist services. L5 services continue building their own native
context. Context reuses exposed results and supported reads instead of repeating
their assessments or recreating their internal knowledge stores.

This document governs the combined understanding capability and its contributor
interfaces. It extends these existing contracts:

- [Product Context model and lineage](README.md): Product,
  Project, component and delivery identities, native references and relationships.
- [Shared Product Profile](../product-onboarding/shared-profile.md): saved Product
  resources, environment selections and source bindings obtained through Product APIs.
- [Current Context behavior](../product-onboarding/product-knowledge.md): source
  registration, ownership, refresh grants and existing API/MCP compatibility.
- [Product Context storage](../product-onboarding/product-context-storage.md):
  S3 isolation, encryption, upload and retention semantics.
- [L5 architecture](../l5-services/architecture.md) and the
  [shared contribution contract][l5-contract]: service-owned results, immutable
  lineage, publication, receipts and invalidation.

The existing Context model's business `Contribution` record and an L5 publication
envelope have different meanings. Add versioned understanding records and adapters
without coercing findings into business records or silently changing existing
schemas. Preserve current `knowledge` URLs, MCP names and CLI compatibility.

## 2. Agreed decisions

| ID | Decision | Consequence |
| --- | --- | --- |
| PC-01 | Product is the shared ownership and configuration boundary. | Projects and repositories contribute sources; source and Project access rules remain effective. Personal Context retains its own scope. |
| PC-02 | Contributors use a normalized contract. | Consumers can query common entities, relationships, knowledge and evidence while retaining native IDs and original artifacts. |
| PC-03 | Specialist services remain authoritative for their context and results. | Index selected reusable contributions and fetch additional details through supported service APIs. |
| PC-04 | Users select capabilities in Product Context setup. | One saved configuration drives indexing, refresh and available retrieval; UI, CLI and agent clients share the configuration API. |
| PC-05 | Multiple engines may coexist behind adapters. | Reuse shared work; normally choose one primary engine for an overlapping role on a source. Keep outputs attributable when several engines run. |
| PC-06 | Background work uses service identities with current scoped grants. | Product GitHub ingestion uses the authorized ADP GitHub App installation. Human and agent reads retain their applicable caller authorization. |
| PC-07 | The processing model is index/refresh, store, retrieve and serve. | Changes span all four layers and extend existing platform services. |
| PC-08 | A graph database is optional. | The baseline works with PostgreSQL metadata, S3 artifacts/graph snapshots and S3 Vectors. Neptune can accelerate qualified graph operations. |
| PC-09 | Humans and agents consume the same Product evidence. | Chat, exploration, MCP and CLI apply the same scope and return compatible citations, versions and coverage. |
| PC-10 | Freshness, provenance and uncertainty are part of the contract. | An inferred connection, a documented statement and an observed result retain their different meanings. |
| PC-11 | Optional enrichment degrades independently. | Missing graphs, failed guide generation or unavailable service reads report partial coverage while other authorized retrieval remains useful. |
| PC-12 | Reuse deployment and execution foundations. | No separate public service per library and no additional human delivery checkpoints; existing deployment and action authorization still applies. |

## 3. Logical architecture

```mermaid
flowchart LR
    Setup[Product Context setup] --> Config[Versioned capability configuration]
    Profile[Product APIs and source bindings] --> Config
    Config --> Refresh[Existing ingestion and refresh orchestration]
    Sources[Repositories and documents] --> Refresh
    Refresh --> Engines[Selected extraction and documentation adapters]
    Engines --> Admission[Scoped contribution and evidence admission]
    L5[L5 owned results and native context] --> Publication[Existing L5 publication adapters]
    Publication --> Admission
    Admission --> Store[Context metadata and searchable projections]
    Admission --> Artifacts[Versioned S3 artifacts and graph snapshots]
    Admission -. qualified projection .-> OptionalGraph[Optional Neptune acceleration]
    Clients[Product UI and Chat or MCP and CLI] --> Gateway[Existing Gateway and caller authorization]
    Gateway --> Query[Context retrieval and answer assembly]
    Query --> Store
    Query --> Artifacts
    Query --> OptionalGraph
    Query --> ServiceRead[Authorized read adapters for L5 services]
    ServiceRead --> L5
```

Arrows show logical data and request paths, not new deployment units. Existing
Gateway, Context/Door, ingestion workers and L5 publication infrastructure own
their respective operations. New adapters run within those foundations where
compatible. An engine's packaging may require a worker-image change; it does not
automatically require another continuously running server.

## 4. Normalized model and authoritative ownership

Normalization applies to contribution and query contracts. Preserve each source's
original content and service-specific fields alongside the common representation.

| Record group | Common information |
| --- | --- |
| Scope and authority | Tenant, Product, originating Project where applicable, source binding, visibility and current access references. |
| Source snapshot | Native source reference, repository commit or document/result revision, content hash where available, observation time and artifact location. |
| Entity | Stable identity, type, aliases and source references for a component, file, symbol, API, resource or concept. |
| Relationship | Typed and directed endpoints where appropriate, evidence, origin and validity/version information. |
| Knowledge item | Explanation, decision, finding, lesson, walkthrough or unresolved question, with domain-specific detail. |
| Evidence and provenance | Source locations, producer and version, method, run/result references, supporting or conflicting evidence and limitations. |
| Lifecycle and coverage | Analyzed versions, publication revision, freshness, supersession, invalidation and explicit unavailable or incomplete coverage. |

Reuse the existing native reference shape:
`tenant_id`, `project_id`, `source_connection_id`, `record_type`, `record_id` and
`record_revision`. Add the Product association through existing governed
relationships. New ADP-owned entities receive ADP IDs; imported records retain
their originating identities. Bind a symbol to its repository/file identity and
revision, and retain mappings through verified renames when available.

Display names are insufficient to join records. Two resources called
`checkout-api` in different accounts or repositories remain distinct until an
authorized binding or supported evidence connects them. Within a Product, resolve
shared components through explicit mappings and qualified source identities.
Cross-Product relationships do not grant cross-Product visibility.

Keep graph meanings separate: a wiki link is `documents` or `related_to`; it is
not automatically a `calls` or runtime `depends_on` edge. Preserve extracted,
derived/inferred and observed evidence, along with the contributor's original
confidence labels. Do not invent a common numeric confidence from unrelated
engine scores. A valid source reference or tool verification stamp alone does
not establish the semantic correctness of an explanation.

Conflicting claims remain attributable and versioned. Ranking may prefer more
direct or current evidence, but must not silently turn disagreement into a single
asserted fact. A source deletion, unscanned region or missing edge cannot prove
that a dependency disappeared or a vulnerability was fixed.

## 5. Product setup and engine coexistence

The proposed human entry point is **Product → Context → Setup**. A Project
workspace can open the same Product configuration with its sources highlighted.
Product Profile supplies authorized defaults; users should not enter the same
repository, environment or connection twice.

| Selectable capability | User outcome | Candidate implementation |
| --- | --- | --- |
| Search sources | Find relevant code and documents across the Product. | Existing ADP indexing and retrieval. |
| Maintain guides | Read refreshed repository explanations and onboarding material. | OpenWiki or the current DeepWiki integration. |
| Map code and dependencies | Explore components and supported code/document relationships. | Existing parsers, Graphify or selected Understand Anything components. |
| Explore change impact | Retrieve supported dependency paths and affected components. | ADP impact retrieval over qualified structural data. |
| Learn from completed work | Reuse available service findings, investigations and test evidence. | Existing L5 contribution infrastructure and service read adapters. |
| Investigate additional artifacts | Obtain evidence from selected packaged or runtime artifacts. | Optional REA adapter with separately configured scope. |

Users can choose one or more capabilities. Advanced settings expose supported
engine choices, their overlap and their model/compute requirements. Enabling
impact includes its structural-indexing dependency in the effective configuration.
The UI distinguishes a configured capability from one that is available and ready.

Save source selections, requested capabilities, engine/configuration versions,
refresh policies, existing budget/concurrency limits and storage references in a
revisioned Product configuration in Context-owned metadata. Reference existing
Profile/source bindings and L5 configurations; those owners continue managing
their original settings. Keep credentials in existing connection and identity
facilities. Configuration revisions are separate from job progress.
API, CLI and agent mutations apply the same permissions and concurrency rules.
Exact new route names and wire schemas remain implementation design work.

Multiple contributors can run for different roles or source subsets. For example,
OpenWiki can maintain guides, Graphify can supply relationships, selected
Understand Anything components can support exploration, and REA can contribute
an investigation. DeepWiki remains an alternative documentation engine while
replacement is evaluated. Avoid automatically running all engines on all sources.
When overlapping engines are explicitly selected, preserve their separate
provenance and account for their combined work.

Select only components that add value beyond existing ADP functionality. Libraries
and exported artifacts are the preferred integration boundary. Do not install
upstream agent hooks that make graph use a prerequisite for ordinary repository
reads or turn missing enrichment into delivery failures.

## 6. Index and refresh

1. Resolve the saved configuration, current authority and effective capability
   dependencies. Identify the source changes and work already satisfied.
2. Materialize a versioned source snapshot once where adapters can share it.
   Keep each contributor tied to the exact snapshot it analyzed. Use isolated
   analysis checkouts; publishing generated files back to a repository is a
   separate configured action.
3. Execute selected stages within configured budgets and concurrency. Reuse
   extraction and caches where their versioned contracts are compatible.
4. Normalize and admit each valid contribution, retaining artifact references,
   source evidence and coverage. Read back required publication receipts.
5. Make admitted versions available to retrieval and update per-source and
   per-capability status. Continue independent eligible work after an optional
   stage fails.

Refresh can follow authorized source events, configured schedules or a manual
request. Use existing scheduling, queueing and repair mechanisms. Event retries
must identify the same source/configuration/producer work; they must not create
duplicate publications or accidentally resubmit paid L5 assessments.

Function-body changes can invalidate explanations even when signatures and graph
edges are unchanged. Track source hashes/versions and evidence dependencies, not
only symbol shape. Persist adapter state needed for incremental maintenance and
resume, including OpenWiki page/claim checkpoints when that engine is selected.
Ephemeral workers must restore this state from the configured Product boundary.

Track admitted versions per capability. Mixed analyzed versions must be visible
in a combined answer. Serving a previous version is permitted only when it remains
authorized and the reader contract supports it; never make a superseded or
revoked attempt readable by bypassing existing registry checks.

Changing capabilities reconciles the affected stages. Disabling refresh stops
future refresh work under the existing lifecycle semantics; removing a source or
revoking its access follows its separate visibility/invalidation contract. Engine
removal does not silently delete provider resources or stored originals. Retention,
physical deletion and re-encryption remain explicit existing lifecycle operations.

## 7. Reuse L5 context through publication and supported reads

Security, DevOps, FinOps, Transform and Well-Architected services retain ownership
of their configurations, execution histories, results and provider-built context.
Context does not recreate their scanners, operational models or private stores.

Use two complementary access patterns:

- **Published knowledge:** On completed or revised work, a service publishes
  selected findings, summaries, source identities and evidence references through
  the existing durable contribution mechanism. Context creates searchable
  projections and component links.
- **Read on demand:** For current status or deeper detail, a Context adapter calls
  the owning service's supported read API under current caller authorization.
  Return source/version/time information alongside the retrieved detail.

Small derived indexes and summaries are expected. They are attributable
projections; native service records remain authoritative. Context registration
and querying reuse completed work. Creating a new scan, investigation or provider
resource remains an explicit service execution/configuration action, with its
existing authorization and budget. Any answer-generation inference uses its own
configured retrieval budget.

Extend [existing L5 admission, read and invalidation routes][l5-http] and the
versioned contribution envelope. Reuse immutable result references, idempotent
publication identities, durable receipts and invalidation watermarks. Publication
retries stay separate from assessment execution. Source access invalidation must
reach derived projections, caches and every read surface governed by that
contribution's contract.

Provider-built context participates only where a supported export, artifact or
read API exists. The existing [DevOps result translator][devops-translator]
already represents unavailable native assets/topology explicitly. A linked agent
space or a successful assessment does not establish access to all provider memory.
Record adapter capabilities and coverage instead of fabricating missing content.

If both a published result and a live read return the same native revision,
deduplicate by its qualified identity. Prevent synchronization loops: copied
explanations and re-exported findings preserve their original lineage and are not
counted as independent corroborating evidence.

## 8. Storage and identity

| Location | Responsibility |
| --- | --- |
| Existing Product/Profile APIs and stores | Product identity, relationships, source bindings and existing shared settings. |
| Context-owned PostgreSQL metadata | Capability configuration, admitted understanding records, references, publication/refresh status and queryable relationships; schema extensions require explicit migrations. |
| Product-scoped S3 | Authorized extracts, generated pages, graph snapshots and large evidence; native service artifacts may remain referenced in their owning store. |
| Existing S3 Vectors and exact-search facilities | Searchable projections with required ownership and active-version filters. Extend only qualified Product-scoped readers/writers. |
| Optional Neptune | Acceleration for supported graph traversals over the same normalized identities and evidence. |
| L5 and provider stores | Authoritative service context, native results and operational lifecycle. |

Use the existing S3 boundary
`tenants/{tenant_id}/products/{product_id}/`. Preserve the selected Product
encryption settings and version-pinned artifact access. S3 key selection does not
change PostgreSQL, vector or Neptune encryption. No new graph database is required
for the baseline; bounded traversal can operate on authorized graph snapshots and
typed relationships, with explicit size/depth/coverage limits.

Background operations use verified ADP service identities plus current Product
source grants. Product identity is an ownership scope, not a fabricated login.
GitHub ingestion uses the selected authorized ADP GitHub App installation and
short-lived credentials. L5 services retain their own established provider
identities and grants. Saving configuration neither creates a service principal
per Product nor requires a new GitHub App per engine.

Human and agent queries retain their current applicable caller/delegation rules.
Resolve Product, Project and source authorization through existing APIs; never
treat entity links, contributor identity or a Product label as an access grant.
Filter candidates before ranking and validate returned evidence before release.
Source policies determine retained visibility: stopping future ingestion,
invalidating a revocable L5 contribution and deleting stored content are distinct
operations. Enforce each existing contract rather than inventing a universal
retention or revocation rule.

## 9. Retrieve and serve

The proposed retrieval flow is:

1. Resolve the Product, caller authority, question/task and available capabilities.
2. Find candidate evidence through exact/semantic search and indexed contributions.
3. Expand selected entities through relevant typed relationships where available.
4. Read supporting source spans, generated sections or service details as needed.
5. Assemble a bounded answer or structured context package with citations,
   producer/source versions, observation times, uncertainty and coverage.

Search can select starting nodes for graph traversal; graphs need not provide
the initial natural-language match. A provider outage or missing graph returns
useful authorized partial results when possible. Report unavailable coverage
without implying that absent results mean no findings or no dependencies.

Humans enter **Product → Context → Ask about this Product**, using the existing
ADP Chat foundation with explicit Product scope, or **Context → Explore** for
components, relationships, guides and evidence. Setup and source/capability health
are reachable from the same area and use existing platform UI components/icons.
The Ask launcher, combined answers and exploration extensions are proposed work.

Agents use existing MCP/CLI transports and compatible Context namespaces.
Preserve structural `understand` and `impact` contracts. Proposed `explain`,
`trace` and `prepare` operations expose the same records and source evidence;
their exact wire contracts remain to be designed. Task context and suggested
tests are advisory. Agents retain authorized repository tools for verification.

Example question: “Explain the checkout service, its recent incidents, open
security findings and major cost drivers.” Resolve the service identity, then
combine available repository explanations, DevOps observations, Security findings
and FinOps results. Keep their time windows and analyzed versions explicit;
co-occurrence alone does not establish that a finding caused an incident or cost.
Every answer section can drill into its original evidence or owning service.

## 10. Observed implementation and evaluation boundaries

Repository references below were reviewed at [ADP revision c4accfe][adp-baseline].
They are source observations, not live deployment verification.

- Registered Product/personal repository ingestion currently performs isolated
  cloning and embeddings. The [worker][adp-ingestion] does not run the legacy
  DeepWiki/structural stages for this path. A vendor substitution alone therefore
  cannot deliver the proposed Product capability.
- ADP already has structural `understand`/`impact` and an
  [S3 graph-index fallback][adp-structural]. Product-scoped extensions must preserve
  existing behavior and close ownership gaps before enabling these stages.
- The shared L5 contribution contract recognizes all five service result kinds.
  Admission/read/invalidation infrastructure is an integration foundation; this
  review does not establish a deployed combined natural-language interface.

| Candidate reviewed | Useful capability | Qualification boundary |
| --- | --- | --- |
| [OpenWiki][openwiki] | Headless maintained pages, versioned evidence, resumable updates and section retrieval. | Evaluate as a DeepWiki replacement candidate. Claims track evidence freshness; generated interpretation still needs accuracy evaluation. Its workspace search is not ADP Product authorization. |
| [Graphify][graphify] | Local structural extraction, graph traversal, code/document links and some cross-repository resolution. | Compare with existing parsers and Understand Anything. A small check on its bundled HTTPX graph missed `authentication` but retrieved a neighborhood for `BasicAuth`, including when supplied as an external seed. This was not a fresh extraction or task-quality benchmark. |
| [Understand Anything][understand-anything] | Exploration, feature-flow and onboarding components. | Select useful components after overlap analysis. A reviewed fingerprint probe classified an implementation-only `<` to `<=` change as cosmetic; ADP refresh must still cover behavior changes. |
| [REA][rea] | Evidence/uncertainty concepts and specialized investigations. | Core contracts can adopt these concepts independently. Running actual investigation tools remains optional, scoped and separately qualified. |

No engine is selected as universally better, cheaper or more accurate. Compare
version-pinned ADP and unrelated-project fixtures using direct repository tools,
current Context and selected enhancements. Include multiple repositories and
documents, ambiguous identities, changed bodies, deletions, source revocation,
partial services, stale versions and graph-disabled operation. Measure answer
correctness, citation support, missing/incorrect relationships, refresh cost and
actual human/agent task usefulness. Preserve original artifacts for evaluation.

## 11. Delivery alignment and remaining design choices

The [refined backlog](../delivery-flow/plans/adp-8149/README.md) contains fifteen
bounded core stories and three run-only evaluations. The original proposal is
historical; S13 remains deferred. The [source-backed design review](review-8149/design-review.md)
specifies the approved implementation contracts and relevant Context build/deployment paths.
The revised delivery graph is inert and still requires coordinator reconciliation;
neither this document nor issue edits accept or resume the registered flow.

| Existing stories | Architecture work to carry into their detailed designs |
| --- | --- |
| S1 — Evidence and versions | Normalize contribution/query records, entity references and evidence while reconciling existing Product and L5 contracts. |
| S2 — Structure; S4 — Trace; S7 — Impact | Qualify structural adapters, cross-source joins and bounded traversal with graph-disabled support. |
| S3 — Answer API; S8 — Task packages | Combine indexed evidence and supported service reads; produce bounded evidence packages without changing task runtime authority. |
| S15 — Answer clients; S16 — Task consumption | Wire existing Ask/Chat/MCP/CLI and existing digest-bound task artifact transport; revalidate current source authority at consumption. |
| S5 — Explore; S6 — Onboarding | Provide accessible maps and scoped guides with thin API/CLI clients, without mandatory viewers or a separate tours engine. |
| S14 — Setup; S9 — Refresh | S14 owns persisted configuration; S9 owns execution, stage dependencies, shared snapshots, checkpoints, bounded recovery and Profile receiver/readback. |
| S10 — Learn from work | Extend existing L5 publications and service-read adapters; preserve authority, invalidation and native lineage. |
| S11 — Evaluation; S12 — Qualification | Compare candidates, verify integrated human/agent paths and perform grouped rollouts using existing deployment units. |
| S13 — Optional REA adapter | Add selected investigation execution only when its concrete scope and supported evidence are defined. |

The reviewed contract fixes versioned record/configuration fields, adapter inputs,
API shapes, ownership and errors. S1 implements two additive understanding
relations rather than one table per conceptual record type. Native source and
L5 stores remain authoritative. Runtime qualification still determines optional
engine availability, supported extra L5 exports and measured operational limits;
the existing engines are sufficient defaults. No extra human gate is introduced.

Keep backend/worker rollouts grouped where compatible; the existing proposal aims
for one grouped rollout, at most two including recovery by default, with explicit
migration and reader/writer ordering. An [owner-approved scoped amendment](activation-amendments.md)
can extend one campaign while preserving its activation history and acceptance gates.
Gateway and frontend can continue through their normal pipelines. Engine
availability, file suggestions and optional enrichment must not become unrelated
delivery-node blockers. Existing deployment/data-deletion gates remain unchanged.

[adp-baseline]: https://github.com/aws-e/adp/tree/c4accfe274c6f332deb601f15e714917e44bc43d
[adp-ingestion]: https://github.com/aws-e/adp/blob/c4accfe274c6f332deb601f15e714917e44bc43d/modules/agent-context/images/ingestion/ingest-repo.py
[adp-structural]: https://github.com/aws-e/adp/blob/c4accfe274c6f332deb601f15e714917e44bc43d/modules/agent-context/door/structural_backend.py
[l5-contract]: https://github.com/aws-e/adp/blob/c4accfe274c6f332deb601f15e714917e44bc43d/libs/python/adp-common/src/adp_platform_common/l5_contributions/contract.py
[l5-http]: https://github.com/aws-e/adp/blob/c4accfe274c6f332deb601f15e714917e44bc43d/libs/python/adp-common/src/adp_platform_common/l5_contributions/http.py
[devops-translator]: https://github.com/aws-e/adp/blob/c4accfe274c6f332deb601f15e714917e44bc43d/modules/L5-services/src/l5_services/devops/context.py
[openwiki]: https://github.com/langchain-ai/openwiki/tree/261b9ffa57493f9768d6e565d444194c7ee5cadc
[graphify]: https://github.com/Graphify-Labs/graphify/tree/5eedffa87476a063a05bed96f17275ed63f05c1a
[understand-anything]: https://github.com/Egonex-AI/Understand-Anything/tree/a6ea4024767df85ce4f99140d4f12ecfc5a81eb6
[rea]: https://github.com/morluto/rea/tree/4a1c4a59ba4ea964115fd36001ac3d2c05133fc6
