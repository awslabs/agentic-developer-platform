# AWS Well-Architected Agent: Product architecture reviews

Proposed epic scope, not an approved runtime design. Follow the
[shared L5 extension architecture](../capability-expansion.md) and
[extracted POC evidence](../poc-evidence.md). This service concerns AWS Agent
Profiles and recommendation generations; it is not a Well-Architected Tool
questionnaire/workload integration.

## Useful outcome

A human or agent reviews selected IaC and architecture documents against product
goals and chosen pillars. ADP returns native recommendations with cited source
revisions, selected coverage, uncertainty and remediation suggestions. A later
design task can reuse those findings. A source-only review must not imply that
the deployment was inspected or that the product is certified compliant.

## Inputs and ownership

| Required input | Product/Profile source | L5 selection or qualification |
|---|---|---|
| Product purpose, goals and audience | Product identity/purpose/goals/intended users | Resolve current Product–Project scope; preserve goals without inventing missing business objectives |
| Architecture and IaC | `configuration.basic.architecture`, `.documents`, `.decisions`, `.repositories` | Select entitled sources, immutable revisions, component boundaries and explicit exclusions |
| Hosting account/region | Verified environment binding and selected connection | Select eligible provider account/region, source-read role and existing/new Agent Profile |
| Review lens | Goals and governance criticality/data classification offer context | Select supported pillars/review kind; declare source-only versus explicitly authorized resource inspection |
| Existing policies | Execution/retention policy references and financial budget policy | Resolve authority, cost bounds, retention and schedule; Support eligibility is separate |
| Agent Profile and source objects | No native provider ownership in Profile | L5 binding owns provider IDs, source artifacts, role references, setup revision and cleanup disposition |

The POC's temporary four-group YAML is historical. Resolve current Profile fields
and content through Product APIs. A code reference does not contain deployed
variable values, resource state or all external security rules.

## Planned child outcomes and order

The seven native child stories are linked from [epic #9078](https://github.com/aws-e/adp/issues/9078). Use shared artifact homes and advisory
file planning from the common design.

| Group | What it delivers | Dependency / main artifact home |
|---|---|---|
| WA01 qualification and contract | Current eligibility/API/size limits, typed input/recommendation contract, documented terminal/unknown/cancellation semantics | First; `docs/l5-services/well-architected/`, shared contracts; integrator resolves eligible live fixture |
| WA02 configuration and binding | Profile autofill, pillars/sources, eligibility checks, create/adopt Agent Profile, minimal source role and owned source storage | WA01; shared configuration/bindings/models and proposed `adapters/well_architected/` |
| WA03 pinned review inputs | Bounded archive/context manifest with hashes, revision, coverage and exact provider source readback | WA01–02; source-manifest/Product snapshot integration |
| WA04 generation and recovery | Immediate native review, durable generation identity, delayed observation, result collection and ambiguous-submit recovery | WA02–03; shared worker/outbox and provider adapter |
| WA05 recommendations and context | Recommendation/pillar/source views, independent source checks, authorized Context/Insights publication and later reuse | WA04; shared results/publication plus provider normalizer |
| WA06 human/agent experience | Service tab, configuration/readiness/run/results, CLI/MCP parity, one-off and opt-in periodic reviews | WA01/04–05; gateway host and shared event/schedule surfaces |
| WA07 release and acceptance | Compatible release; two non-ADP project reviews; eligibility denial, interruption and cleanup evidence | Prior groups; L5 tests/infrastructure/workflows and runbook |

## Provider-specific decisions to preserve

No earlier POC produced native recommendations. `ListAgentProfiles` succeeded
but Support discovery returned `SubscriptionRequiredException`; the purchased
tier and a successful Agent Profile eligibility response were not established.
WA01 must verify current AWS entitlement and an authorized eligible fixture.
That blocks provider activation/live acceptance, not independent contract, UI,
source packaging or offline worker development. No automatic Support purchase.

Keep the persistent Agent Profile separate from each finite generation. Setup
must not enable unintended weekly goals/resource discovery. Source-only roles
must read only selected artifacts; workload inspection needs separate selection
and permission. Historical source ZIP limits were 25 MB; current provider limits
must be qualified and enforced without silently truncating input.

The historical `StartAgentRecommendationGeneration` had no client token; the
helper planned reconciliation by its recorded unique generation name. Qualify
that behavior before production retries. The SDK exposed no generation stop
operation. Deadline expiry, unknown/stale status and remote completion must stay
distinct; do not delete source artifacts still needed by an ongoing generation.

Live acceptance requires native recommendations compared with pinned source and
product goals, an eligible create/adopt binding, retry/restart without duplicate
generation, no unauthorized discovery, results retained after owned cleanup, and
later Context reuse. Two non-ADP fixtures must change source/goals through
configuration with the same release artifacts. A negative eligibility check is
useful evidence but does not accept the positive review criterion.
