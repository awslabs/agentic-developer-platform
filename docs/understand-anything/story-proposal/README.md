# Product Context: Understand, Build and Learn

**Status:** Story proposal, 2026-11-09.

**Architecture:** [Unified Product Context decisions](../../product-context/architecture.md),
recorded 2026-11-10, govern the shared design. Engine selection remains subject
to evaluation; the architecture does not claim deployed integrations. The
[central Product Context document](../../product-context/README.md) is the
entry point for the shared architecture and model.

**Scope:** 12 core stories and 1 optional REA integration story.

**Planning identifiers:** S1–S13 are local proposal identifiers; GitHub issue identities and native parent links are assigned when filed.

Extend ADP's existing Knowledge/Context stack so people can learn a Product and
agents can make informed changes, with source-backed explanations, relationships
and reusable evidence. The capability applies to any onboarded Product; ADP and
an unrelated repository provide initial evaluation cases.

OpenWiki and DeepWiki are candidate alternatives for maintained documentation.
Graphify, existing ADP parsers and selected Understand Anything components are
evaluated for structure and exploration. REA informs evidence provenance,
explicit uncertainty and optional investigations. Product Context remains the
shared ownership and query surface, combining indexed contributions and supported
reads from L5 services while preserving their authoritative native context.

## Shared architecture

- **Product ownership:** Scope information by tenant and Product. Projects and
  repositories contribute sources; personal Context retains its existing scope.
- **Identity:** Background ingestion uses existing ADP service identities and
  source grants. Human and agent reads use their respective current Product
  authority through existing Gateway and Door paths.
- **Evidence:** Bind structures, explanations and findings to source versions
  and locations. Preserve observed, derived and inferred information, coverage
  gaps and superseded conclusions.
- **Reuse:** Extend the existing ingestion workers, registry, storage, Door,
  Gateway API/CLI/UI and L5 contribution mechanism. Choose shared contracts before
  dependent implementations introduce their own representations.
- **Configuration:** Product Context setup selects sources, one or more
  capabilities, supported engines, refresh policies and resource limits. The
  same revisioned configuration drives UI, CLI and agent operations. Shared
  snapshots and compatible stages avoid duplicate work.
- **Service context:** L5 services own their specialist context and results.
  Normalize selected publications and supported service reads into common
  evidence and query records. Preserve source identity, authority and freshness;
  provider context without a supported export/read path remains unavailable.
- **Graph optionality:** PostgreSQL metadata, S3 artifacts/graph snapshots and
  existing search stores form the baseline. Neptune remains optional.
- **Compatibility:** Preserve existing Knowledge namespaces and callers. New
  operations below are proposed interfaces; existing structural `understand`
  retains its target-based contract, while natural-language explanation is a
  separate operation.
- **Continued work:** Missing or stale enrichment reports its limitations and
  allows authorized repository tools to remain useful. Suggested files, tours,
  graph completeness and test recommendations are advisory, not delivery-node
  failure conditions. Authorization boundaries still apply.

## Core stories

| Story | Deliverable | Human consumption | Agent consumption |
|---|---|---|---|
| **S1 — Evidence and source versions** | Common records for source snapshots, citations, observed facts, inferences and incomplete coverage. | Inspect where information came from and whether it is current. | Receive versioned evidence references and uncertainty alongside results. |
| **S2 — Product-scoped code structure** | Index files, symbols, imports and calls within the Product boundary. Initially support Python and TS/JS through extensible extractors. | Inspect components and dependencies. | Use Product-scoped `understand` to locate definitions and relationships. |
| **S3 — Search and explain with citations** | Combine exact, semantic and structural retrieval; return relevant source spans and cited explanations. | Ask how a feature works and follow the answer into source material. | Use `search` and proposed `explain` to resolve concepts and verify implementation details. |
| **S4 — Trace features across components** | Connect supported UI, endpoint, handler, worker, data and infrastructure relationships. Link documentation and distinguish inferred connections. | Follow a feature through the system as a sequence. | Use proposed `trace` to identify components involved in a change or failure. |
| **S5 — Explore the Product architecture** | Grouped Product, repository and component maps with summaries and source drill-down. | Open Context → Explore to inspect responsibilities and dependencies. | Retrieve the same component map as structured data through `understand`. |
| **S6 — Guided project onboarding** | Source-backed walkthroughs for a role, subsystem or learning objective. | Follow tours such as understanding deployment or starting an API contribution. | Request an orientation brief before working in an unfamiliar subsystem. |
| **S7 — Change impact and relevant tests** | Extend `impact` to accept a diff, traverse relevant dependencies and identify related tests, with coverage limits. | Inspect affected features and suggested validation when reviewing a change. | Plan edits and tests using explained dependencies; recommendations remain advisory. |
| **S8 — Context prepared for an agent task** | A bounded package of relevant code, decisions, constraints, tests, findings and unresolved questions; integrate with existing agent task startup. | Inspect the context used to plan a task and its sources. | Call proposed `prepare`, then retrieve further details through evidence references. |
| **S9 — Keep understanding current** | Refresh affected structures and explanations after source changes, including implementation-only changes, deletions, retries and indexing budgets. | See analyzed versions, freshness and partial coverage. | Detect stale context and consult current repository sources where necessary. |
| **S10 — Learn from verified work** | Make L5 findings, relevant test results and completed investigations searchable and connected to components. Preserve contradictions and superseded conclusions. | View findings, lessons and their supporting evidence in Context. | Recall previous supported outcomes and contribute evidence through authorized run records. |
| **S11 — Measure usefulness** | Compare repository search, current Context and enhanced Context on identical questions and development tasks. | See whether onboarding and explanation quality improve. | Measure correctness, missed dependencies, task success, time and token usage. |
| **S12 — Deploy and qualify the complete capability** | Migrations, configuration, existing CI/CD integration, grouped rollout, recovery and live verification. | Use a working capability with understandable setup and status. | Exercise deployed MCP/CLI paths with genuine Product authority. |

## Optional story

| Story | Deliverable | Human consumption | Agent consumption |
|---|---|---|---|
| **S13 — REA investigation adapter** | Run selected artifact or runtime investigations in an authorized execution environment and ingest normalized evidence through the shared Context contract. Initial target/tool scope must be selected during design. | Inspect an investigation's findings, supporting observations and limitations. | Investigate selected binaries, packaged applications or runtime captures, then reuse the results. |

S13 is optional and does not block the 12 core stories. S1 and S10 adopt evidence
principles using existing ADP sources, tests and L5 results without depending on
the REA adapter.

## Delivery waves and dependencies

| Wave | Stories | Usable outcome |
|---|---|---|
| **1 — Useful, trustworthy retrieval** | S1, S2, S3, S9 | Product-scoped structure, source evidence and useful search/explanations with freshness information. |
| **2 — Understand and change the system** | S4, S5, S6, S7, S8 | Feature tracing, exploration, onboarding, change impact and agent task assistance. |
| **3 — Accumulate learning and qualify delivery** | S10, S11, S12 | Connected verified outcomes, comparative evaluation and deployed integration acceptance. |

These waves describe integration order, not a requirement to serialize all work:

- S1 supplies the common evidence and source-version contract.
- S2 builds on S1. S3 uses S1/S2 for citations and structural retrieval.
- S9 develops alongside S2/S3; implementation-only behavior changes must refresh
  relevant explanations even when function signatures remain unchanged.
- S4 uses the scoped structure and evidence contracts. Bound the initial
  framework and relationship support during story design and report missing
  coverage explicitly.
- S5/S6 consume the common map, trace and explanation APIs. S7 consumes the
  dependency graph and available feature relationships. S8 assembles these
  capabilities while representing unavailable enrichment explicitly.
- S10 can start after S1's contract settles; its implementation need not wait for
  the UI. It reuses durable L5 contributions and qualifies each learning by its
  supporting evidence, rather than treating every successful run as proof of
  every conclusion.
- S11 starts baseline measurements in Wave 1 and evaluates the complete result
  in Wave 3. Each implementation story owns its relevant regression tests.
- S12 starts deployment integration early and owns the combined rollout and
  post-deployment verification.

Aim for two grouped Context backend/worker rollouts. Gateway and frontend use
their existing deployment pipelines. S12 must verify actual triggers, migration
ordering and recovery before promising an automatic deployment. Existing
deployment authorization remains applicable; this proposal adds no human
approval checkpoints to delivery flows.

## How the capability is consumed

**Human journey:** Open Product Context → understand the overview → follow a
feature → inspect code and evidence → review what changed or was learned.

Product Context → Setup controls sources and capabilities. Ask about this Product
opens the existing ADP Chat foundation with Product scope; Explore presents maps,
guides and linked evidence. These interface extensions remain proposed work.

**Agent journey:** Receive a task → obtain relevant context → inspect source and
dependencies → make and test changes → publish supported findings → refresh
affected Context.

Both journeys use the same underlying Product records and contracts, with the
appropriate caller authorization. An interactive map is one presentation of
those records; agents receive structured results and focused source material.

## Implementation areas

| Area | Existing repository location | Proposed responsibility |
|---|---|---|
| Ingestion and refresh | `modules/agent-context/images/ingestion/` | Structural extraction, source snapshots and incremental enrichment. |
| Retrieval and evidence | `modules/agent-context/door/`, `modules/agent-context/alembic/` | Product-scoped queries, evidence storage and additive migrations. |
| API and CLI | `modules/gateway/src/knowledge/`, `modules/gateway/cli/` | Human API/CLI consumption and existing authenticated agent integration. |
| Human experience | `modules/gateway/frontend/src/components/knowledge/`, `modules/gateway/frontend/src/pages/Knowledge.tsx` | Exploration, explanations, learning and evidence views using platform components. |
| Learning contributions | `libs/python/adp-common/src/adp_platform_common/l5_contributions/` | Reuse durable Product result lineage and contribution handling. |
| Evaluation and rollout | `modules/agent-context/tests/`, `modules/agent-context/eval/`, existing deployment paths | Behavior tests, authenticated comparisons, rollout and live verification. |

These areas guide planning. They are not an exhaustive or binding file list.
Individual executable stories will identify their owned files, shared contracts,
acceptance scenarios and integration owner using the repository templates.

## Existing backlog to reconcile

The following issues were open when checked on 2026-11-09. An open issue is not
evidence that all its proposed functionality is missing; reconcile its code and
acceptance against the Product-scoped outcomes before filing duplicate work.

| Existing work | Proposed overlap |
|---|---|
| [Comprehension quality #1665](https://github.com/aws-e/adp/issues/1665) | S2/S3 structural understanding and useful retrieval. |
| [Framework route resolution #1666](https://github.com/aws-e/adp/issues/1666) | S4 endpoint-to-handler relationships. |
| [Analytical verbs #1667](https://github.com/aws-e/adp/issues/1667) | S5 architecture grouping and S7 diff impact. |
| [Infrastructure relationships #1647](https://github.com/aws-e/adp/issues/1647) | S4 infrastructure connections and S7 infrastructure impact. |
| [Self-describing repositories #7310](https://github.com/aws-e/adp/issues/7310) | Potential future producer/consumer of the same source snapshots; local graph distribution is not required for the first increment. |

## Evaluation and completion

Use version-pinned ADP and unrelated-project fixtures. Compare direct repository
tools, current Context and enhanced Context with the same tasks and independently
specified expected facts. Include explanation, feature tracing, change planning,
implementation-only changes, missing coverage, revocation and cross-Product
isolation. Measure the agent's completed task outcomes as well as query quality.

Use genuine human and agent entry points for integrated acceptance. Existing
legacy evaluation modes that bypass or self-assert identity cannot establish
Product authorization or native-client acceptance. Report measured improvements,
regressions and uncertainty without inventing performance targets or results.

The core outcome is complete when its implemented capabilities are deployed and
verified together on compatible revisions. S12 owns that integration boundary;
individual merges and local tests are separate evidence. Local proposal IDs
remain stable when expanded into the repository's epic/story templates, with
actual issue references and native hierarchy established on filing.

## References

- [ADP Product Context ownership and indexing](https://github.com/aws-e/adp/blob/50c23d43a182e3fa3c7777e45a6e3a9493e78fa0/docs/product-onboarding/product-knowledge.md).
- [ADP issue-authoring contract](https://github.com/aws-e/adp/blob/50c23d43a182e3fa3c7777e45a6e3a9493e78fa0/modules/agent-factory/rules/agents/issue-authoring.md).
- [Understand Anything graph model](https://github.com/Egonex-AI/Understand-Anything/blob/a6ea4024767df85ce4f99140d4f12ecfc5a81eb6/understand-anything-plugin/packages/core/src/types.ts).
- [REA evidence model](https://github.com/morluto/rea/blob/4a1c4a59ba4ea964115fd36001ac3d2c05133fc6/src/domain/evidence.ts).
- [REA unresolved-question records](https://github.com/morluto/rea/blob/4a1c4a59ba4ea964115fd36001ac3d2c05133fc6/src/domain/residualUnknown.ts).
