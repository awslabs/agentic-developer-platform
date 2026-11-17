# Engineering Insights: first pipeline-history release

Deliver on-demand managed GitLab and Jenkins pipeline history in Product Insights,
using existing native connections, DevLake normalization and ADP lineage references.
This is a bounded release under [epic #7295](https://github.com/aws-e/adp/issues/7295).
The completed connector POC remains closed.

## Current status

The owner confirmed the intent and detailed backlog. Six new implementation
stories and three evaluation issues are published; credential defect #9910 is
reused. All ten native child links and issue bodies were read back successfully.
The delivery flow is **registered, inert and awaiting owner plan acceptance**.
No gate has been approved by this authoring task.

**Authoring audit:** the corrected stories pass the canonical draft-format check,
but are not fully ready. Existing module/feature catalog bindings and the API
contract details listed in [the audit](authoring-audit.md) still need resolution.
The views-first discussion also needs a release-priority check before execution.

| Wave | Delivery | Stories | Human evaluation |
|---|---|---|---|
| 1 | Native collection and automatic pickup in the optional runtime | [#9910](https://github.com/aws-e/adp/issues/9910), [#10157](https://github.com/aws-e/adp/issues/10157), [#10158](https://github.com/aws-e/adp/issues/10158) | [#10163](https://github.com/aws-e/adp/issues/10163) |
| 2 | Versioned pipeline dataset and authorized query/refresh API | [#10159](https://github.com/aws-e/adp/issues/10159), [#10160](https://github.com/aws-e/adp/issues/10160) | [#10164](https://github.com/aws-e/adp/issues/10164) |
| 3 | Product UI and source-to-browser live qualification | [#10161](https://github.com/aws-e/adp/issues/10161), [#10162](https://github.com/aws-e/adp/issues/10162) | [#10165](https://github.com/aws-e/adp/issues/10165) |

The credential defect and native GitLab bridge can start together after W1
readiness. Runtime integration follows the bridge. Later waves follow the
preceding human evaluation. The [backlog](backlog.md) contains the full graph.

## Boundaries and limits

- USD 600 total agent spend; Project uncapped and metered, with accounting
  availability currently unavailable. No known dollar headroom is asserted.
- At most two concurrent actions and three attempts per node; 14-day wall-clock
  limit. Proposed policy expires **2026-12-01T11:49:25Z**.
- Exactly one selected managed GitLab project and one Jenkins job; on-demand
  collection, at most 30 days and five pages per source.
- Optional Insights infrastructure and a deployment feature flag; current
  source grants, tenant/Project isolation and IAM/TLS PostgreSQL.
- One readiness checkpoint before each operational wave, one human evaluation
  after it, and the initial engine plan-acceptance gate. These are expected
  owner decisions, not an unattended-execution claim.

Main merges can trigger existing deployment workflows. Reuse their rollout
receipts, activate the optional collector for the accepted slice, and retain it
for the final integrated check. Extra repair rollouts require a concrete failure.
Readiness must resolve exact target/source authority, current native login/grants,
Jenkins fixture availability, infrastructure cost bounds and owned cleanup.
The agent-spend cap does not cap cloud costs or authorize IAM changes.

## Reuse and implementation guidance

Read the [architecture](architecture.md), [planned files](planned-files.md),
[reuse audit](reuse-audit.md) and each story's bounded design. Shared source
contracts were rechecked at `34b2786dd0e436eceaec6fe4d4d517b58a4bb416`.
The wider [views](../../../views-and-metrics.md) and
[capture catalogue](../../../data-capture-catalog.md) guide subsequent releases.
DORA production/incident joins, full quality lineage and cost allocation are not
additional acceptance for this pipeline release.

The confirmed merge-complete boundaries for #9910, #10157 and #10161 are explicit
`code_only` nodes with `verified-merge` evidence. Their operational wave readiness
still governs automatic deployment effects. Runtime and qualification stories own
their specified live proof. [Node overrides](node-overrides.json) record these
three narrow adjustments to the shared plan writer's wave-level defaults.

## Verification and owner handoff

[Validation](validation.json) distinguishes the original limited checks from the
subsequent canonical authoring audit; a graph preview does not certify story quality. The local proposal
validator passed 13 nodes and 19 edges. The gateway preview reported
`would_register: true`, `execution_is_unbounded: false`, no violations and a
revision-bound plan hash. Registration added the owner acceptance gate.
These are planning checks, not implementation or live capability acceptance.

The exact registered flow, gate, plan hash and receipt are retained in private
`submission.json`; the bound executable proposal is `proposal.authored.json`.
Review the effective flow in ADP, then accept that exact revision from the owner
laptop CLI or dashboard. The authoring skill does not answer any gate. W1
readiness is the next checkpoint after initial plan acceptance.

Public files exclude native tenant/Product/connection identities and deployment
URLs. `facts.example.json` describes the inputs; replace its placeholders using
fresh CLI preflight results in private `facts.json`. The registered version was
built using the installed adp-flow `scripts/plan_writer.py`, then applying only
`node-overrides.json`, and validated before registration. Regeneration or edits
require a new preview/hash; never use placeholders as registration targets.

The [issue ledger](story-mapping.json) is the retry journal. Reuse it and the
existing registered flow; do not create duplicate issues or a replacement flow.
