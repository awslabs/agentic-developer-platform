# Product Context — confirmed intent

**Historical confirmation record.** Scope and financial ceilings below remain
binding. The owner-requested 2026-11-11 refinement changes granularity and evidence
ownership to fifteen core stories; see [current backlog](README.md) and
[inert revision](flow-refinement.json). The original graph tables and access
observations below are retained as history, not current registration/readiness
claims. A flow is now registered, paused and unaccepted; this review does not
accept it or renew expiry.

Status: intent confirmed on 2026-11-10 by the owner's “yes, to all.” The owner
accepted the scope, three waves, financial/concurrency/duration limits and
preparatory evaluation qualification. Backlog granularity/edges were confirmed with “proceed”; publication is complete. No flow is registered or accepted by this note.

## Existing decisions and verified planning facts

- Reuse [Product Context epic #8149](https://github.com/aws-e/adp/issues/8149).
  Preserve its existing parent and the separately owned child
  [#8238](https://github.com/aws-e/adp/issues/8238).
- The owner confirmed `aws-e/adp` as the delivery repository on 2026-11-10.
  It is now explicitly saved as the ADP Platform Product's delivery home.
  All proposed implementation stories target this repository.
- Authenticated ADP and GitHub access, the selected Product/Project, current
  GitHub App repository access, native repository identity and source binding
  were checked. Project budget is uncapped and metered; that does not grant
  unlimited flow spending. Record any selected flow limits separately.
- The flow list returned no separately titled Product Context delivery flow.
  Existing Profile, registry and L5 work must be reconciled before filing.
- The [central architecture](../../../product-context/architecture.md) governs
  this delivery. The [reviewed proposal][proposal] preserves 13 core aliases
  (S1–S12 and S14) and an optional S13. These aliases are not issue identities.
- The capability is generic across onboarded Products. Product sources can span
  repositories, documents and supported L5 publications/reads. ADP supplies an
  initial evaluation case; independent fixtures must demonstrate portability.
- Reuse service ingestion identities, existing source grants, current read
  authority, Context workers and stores. Retain Profile and L5 source ownership.
  PostgreSQL/S3/search are the baseline; Neptune and individual engines remain
  optional. Source revocation and isolation apply to every composed result.
- Low-level story designs will name shared contracts and proposed/modified files,
  grouped by purpose. File lists guide implementation; observable behavior defines
  acceptance. Optional enrichment and advisory recommendations do not block an
  otherwise authorized task.

## Confirmed measurable outcome

Humans configure Context once, then ask, explore and learn from cited Product
evidence. Agents retrieve the same authorized evidence to understand a task,
identify affected components and select relevant validation.

Acceptance uses independently specified fixtures and assertions:

1. A question combines known facts from two repositories, a document and an
   existing admitted L5 result, retaining source identities and revisions.
2. Human UI/Chat and agent MCP/CLI journeys expose consistent evidence, coverage
   and errors; configuration saved through UI/API/CLI has equivalent effects.
3. Supported Python and TS/JS structures, guides, traces, maps, diff impact and
   bounded task packages meet their story contracts with Neptune disabled.
4. Cross-Product/private/revoked data remains unavailable, including through
   caches, artifacts and derived answers. Missing optional contributions report
   partial coverage instead of invented facts or false completeness.
5. Body-only edits, duplicate/late events, interruption and corrections preserve
   lineage and recover correctly. Queries reuse at least one real prior L5 result
   without submitting another assessment.
6. A versioned comparison reports direct repository search, current Context and
   the delivered system on the same tasks: correctness, citation validity,
   supported/missed/false relationships, task outcome, elapsed time and usage.
   Do not invent a percentage improvement target or use generated prose as an
   exact-match oracle. Engine decisions cite this evidence.

The exact fixtures, case oracles, selectors and integration owner are story
authoring deliverables. The owner accepted this comparison policy without an
invented numeric improvement threshold.

## Original confirmed delivery waves

| Wave | Core aliases | Completion boundary |
| --- | --- | --- |
| 1 — Configure and query | S1, S11, S14, S9, S2, S6, S10, S3 | Contracts, evaluation foundation, setup, shared indexing, qualified producers/guides and source/L5 retrieval merged and integration-tested. |
| 2 — Understand and prepare changes | S4, S5, S7, S8 | Traces, architecture exploration, diff/test impact and task packages merged and integration-tested against the same contracts. |
| 3 — Install and qualify | S12 | Combined compatible rollout, genuine human/agent journeys, recovery and final comparison using S11's harness. |

Each story appears in one wave. S12's early deployment/migration audit is an
owned planning prerequisite and handoff, not a duplicate executable story node.
One combined Context backend/worker rollout is preferred; permit a second only
when compatible migrations or staged qualification require it. Existing normal
Gateway/frontend pipelines continue. Do not imply that every merge deploys all
affected components.

S13's artifact/runtime investigation adapter remains optional and outside this
core flow. Candidate engine qualification may reject an engine while retaining
the existing supported ADP capability. No blanket installation of all candidates,
new specialist assessments, provider-internal scraping or source-repository
generated commits is included.

## Evaluation readiness and operational boundary

The owner has previously requested autonomous delivery with minimal deployments.
Preserve that preference in planning; do not silently add recurring human
acceptance nodes or declare incomplete automation ready.

Code inspection at reviewed revision `f24b155bf7c0751a19790274059f3b5188ae9acd`
found real gaps; the relevant implementation paths are unchanged at planning
checkout `1e0ebd1a7`:

- `modules/agent-context/door/server.py` currently permits Product-scoped code/doc
  search; Product structural verbs still return an unsupported-operation result.
- Registered ingestion in `modules/agent-context/images/ingestion/ingest-repo.py`
  currently clones and embeds. Product structural extraction/guides need wiring.
- Existing Product authority/refresh, structural lookup and five-kind L5
  publication tests are reusable component checks, not full-wave live proof.
- `tests/e2e/tools/runner.py` currently blocks live Knowledge scenarios because
  the private client/worker bindings are unavailable. A named selector alone is
  not proof of an executable live harness.
- S11 must own the missing comparison fixtures, independent assertions and
  harness integration. S12 owns the installed final evaluation and recovery.

The installed adp-flow skill requires a verified deterministic harness before
promoting an evaluation to machine acceptance. Full autonomous acceptance cannot
be marked ready from the existing component tests. Qualify the required harness
before selecting full machine acceptance, then use its versioned evidence.
Resolve the preparation order before registration: never require S11 to execute
inside an unaccepted flow to satisfy that same flow's registration prerequisite.
The owner accepted preparation before autonomous registration. S11 implements and
qualifies the evaluator against supported installed behavior and faulty controls;
future capability cases truthfully report failure until implemented. S12 prepares
scoped release control before affected merges: current image-build completion can
auto-deploy Door, and code-only engine nodes do not suppress GitHub Actions. Both
preparation receipts belong to those same issues; remaining S11/S12 work remains
in the three-wave delivery. See [test-strategy.md](test-strategy.md).

Planning itself performs no deployment, IAM change, assessment submission or
data deletion. Operational waves must retain the actual applicable account,
deployment and deletion gates. Only owned evaluation fixtures may be eligible
for cleanup under their established policy. No AWS Console browser automation.

## Confirmed decisions and execution binding

| Dimension | Confirmed answer / binding work |
| --- | --- |
| Product, source repository and delivery home | Confirmed: ADP Platform; aws-e/adp; existing epic #8149. |
| Outcome and core scope | Confirmed: outcomes above; 13 core stories; S13 deferred. |
| Waves and completion boundaries | Confirmed: two code/integration waves, then combined installation/qualification. |
| Actions and operational authority | Planning authorized; proposed delivery includes develop/review/repair/merge, evaluation and the final bounded rollout. Existing actual deployment/deletion gates remain; filing is not execution approval. |
| Flow spend / per-run / concurrency | Confirmed ceilings: $2,000 total, $200 per agent run, five concurrent actions. No live limits changed. Preparatory AI usage counts toward the same total. |
| Duration / expiry | Confirmed: 14 days from plan emission; write explicit UTC expiry at emission. |
| Evaluation | Confirmed: prepare epic/stories, qualify missing automation, then register autonomous delivery. No recurring human wave evaluations are requested. |

The core policy schema carries total spend and concurrency. The per-run ceiling
belongs to the existing shared financial-limits contract, which also requires a
chain ceiling: use the same $2,000 overall ceiling rather than inventing a tighter
per-story budget. Verify the effective run/chain/flow readback before execution;
do not insert unsupported fields into policy.limits or claim a limit was applied.
Before registration, deduct verified attributable preparation costs and outstanding holds from the $2,000 ceiling, unless a verified shared accumulator already covers both. Set flow/chain limits to the remaining allowance and the run cap to at most $200 within it. Do not allocate a second $2,000 to delivery.
Registration must preserve the confirmed machine-evaluation choice after S11
qualification; the stock writer currently defaults evaluations to human mode.

Author the numbered backlog using canonical six-section
epic/story templates, stable EC/AC/scenario keys, owned dependencies and advisory
file groups. Present granularity and edges for confirmation before publishing.
Reuse existing issues and retain native hierarchy; never infer completion from
an issue's open/closed state. Registration, when ready, produces an inert draft.

[proposal]: https://github.com/aws-e/adp/blob/f24b155bf7c0751a19790274059f3b5188ae9acd/docs/understand-anything/story-proposal/README.md

## Interview record

The record preserves confirmed scope; it is not yet a compiled/executable proposal.
Per-run financial limits and qualified machine-evaluation bindings require their
real API contracts at registration. The final operational checkpoint represents
the retained target/deployment authorization boundary, not a recurring wave review.

```json
{
  "epic": "epic",
  "title": "Product Context #8149 \u2014 understand, build and learn across Product sources",
  "description": "Deliver generic Product Context with configurable indexing/guides, cited combined source/L5 queries, exploration, traces, diff impact and bounded agent task context; qualify the installed human/agent experience without requiring Neptune.",
  "story_repositories": {
    "s1": "aws-e/adp",
    "s11": "aws-e/adp",
    "s14": "aws-e/adp",
    "s9": "aws-e/adp",
    "s2": "aws-e/adp",
    "s6": "aws-e/adp",
    "s10": "aws-e/adp",
    "s3": "aws-e/adp",
    "s4": "aws-e/adp",
    "s5": "aws-e/adp",
    "s7": "aws-e/adp",
    "s8": "aws-e/adp",
    "s12": "aws-e/adp"
  },
  "waves": [
    {
      "ref": "w1",
      "title": "Configure and query",
      "description": "Merged and integration-tested contracts, qualified producers, Setup and combined queries.",
      "stories": [
        "s1",
        "s11",
        "s14",
        "s9",
        "s2",
        "s6",
        "s10",
        "s3"
      ],
      "evaluation": "eval-w1",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "evaluate"
      ]
    },
    {
      "ref": "w2",
      "title": "Understand and prepare changes",
      "description": "Merged and integration-tested traces, maps, impact and task context.",
      "stories": [
        "s4",
        "s5",
        "s7",
        "s8"
      ],
      "evaluation": "eval-w2",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "evaluate"
      ]
    },
    {
      "ref": "w3",
      "title": "Install and qualify",
      "description": "One grouped rollout, at most two if required, with installed human/agent qualification and recovery.",
      "stories": [
        "s12"
      ],
      "evaluation": "eval-w3",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "evaluate",
        "deploy",
        "operate"
      ],
      "effects": [
        "external_spend"
      ],
      "readiness_gate": {
        "title": "Existing target and deployment authorization"
      }
    }
  ],
  "edges": [
    [
      "s1",
      "s14"
    ],
    [
      "s1",
      "s9"
    ],
    [
      "s14",
      "s9"
    ],
    [
      "s1",
      "s2"
    ],
    [
      "s9",
      "s2"
    ],
    [
      "s11",
      "s2"
    ],
    [
      "s1",
      "s6"
    ],
    [
      "s9",
      "s6"
    ],
    [
      "s11",
      "s6"
    ],
    [
      "s1",
      "s10"
    ],
    [
      "s1",
      "s3"
    ],
    [
      "s10",
      "s3"
    ],
    [
      "s2",
      "s3"
    ],
    [
      "s6",
      "s3"
    ],
    [
      "s2",
      "s4"
    ],
    [
      "s3",
      "s4"
    ],
    [
      "s2",
      "s5"
    ],
    [
      "s3",
      "s5"
    ],
    [
      "s2",
      "s7"
    ],
    [
      "s3",
      "s7"
    ],
    [
      "s3",
      "s8"
    ],
    [
      "s10",
      "s8"
    ],
    [
      "s4",
      "s12"
    ],
    [
      "s5",
      "s12"
    ],
    [
      "s7",
      "s12"
    ],
    [
      "s8",
      "s12"
    ],
    [
      "s4",
      "s8"
    ],
    [
      "s5",
      "s8"
    ],
    [
      "s7",
      "s8"
    ]
  ],
  "policy": {
    "allowed_actions": [
      "develop",
      "review",
      "repair",
      "merge",
      "evaluate",
      "deploy",
      "operate"
    ],
    "human_gates": [],
    "limits": {
      "max_spend_usd": "2000",
      "max_wall_clock_seconds": 1209600,
      "max_attempts_per_node": 3,
      "max_concurrent_actions": 5
    }
  },
  "preparation": {
    "s11": "Qualify evaluator transport, independent assertions and failure controls before machine registration; remaining candidate/baseline work completes in w1.",
    "s12": "Verify scoped promotion control before affected merges; final integrated deployment remains w3."
  },
  "financial_limits": {
    "max_spend_usd": "2000",
    "max_run_spend_usd": "200",
    "max_chain_spend_usd": "2000"
  },
  "evaluation_intent": "machine_after_qualified_preparation",
  "registration_status": "qualified_preparation_plan_emission",
  "registration_budget": "Replace flow/chain maximum with verified remaining allowance after preparation unless a shared accumulator already covers both."
}
```


Emission reconciliation: S8 follows S4/S5/S7 to provide one complete W2 source for machine evaluation. The $2,000 ceiling is split into a $300 preparation envelope and $1,700 proposed delivery allowance. See [evaluation binding](evaluation-binding.md) and [budget handoff](budget-handoff.md).
