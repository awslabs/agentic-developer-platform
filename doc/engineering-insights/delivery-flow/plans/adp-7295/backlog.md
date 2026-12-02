# Engineering Insights first-release backlog

**Intent and detailed backlog confirmed; publication authorization recorded 2026-11-17.**
All issues target the verified bound repository `aws-e/adp`; existing epic
[#7295](https://github.com/aws-e/adp/issues/7295) remains the delivery home.
This release has seven implementation stories and exactly one evaluation per wave.
Published issue identities are journaled in `story-mapping.json`. Registration is
recorded separately in the private submission receipt and does not authorize execution.

The [shared implementation approach](architecture.md) defines the source →
normalization → publication → API → UI path. Every story below contains its
bounded design, planned files, completion owner, ACs and scenario mappings.

| # | Story / issue title | Wave | Blocking dependency | Completion boundary |
|---|---|---|---|---|
| 1 | [Reuse #9910: Credential deletion fails after scheduling secret removal when Profile history references it](issues/credential-revocation.md) | W1 | None | Merged implementation and PostgreSQL endpoint evidence; normal Gateway release handoff |
| 2 | [[EI-R1] Collect managed GitLab pipelines through the existing native connection](issues/managed-gitlab-collection.md) | W1 | None | Merged grant/job/broker integration; W1 runtime owns live proof |
| 3 | [[EI-R1] Run admitted GitLab and Jenkins collection in the optional Insights runtime](issues/optional-collection-runtime.md) | W1 | #2 supplies native authority and shared collection route | Automatic pickup plus deployed/live collection; no manual per-job launch |
| 4 | [[EI-R1] Publish versioned pipeline datasets from sealed DevLake batches](issues/pipeline-dataset-publication.md) | W2 | W1 evaluation | Real collection success automatically produces a verified publication |
| 5 | [[EI-R1] Serve authorized pipeline history and refresh preparation](issues/pipeline-history-api.md) | W2 | #4 supplies versioned schema and published dataset | Deployed bounded query/preparation API with independent read evidence |
| 6 | [[EI-R1] Add pipeline history and on-demand refresh to Product Insights](issues/product-pipeline-view.md) | W3 | W2 evaluation | Merged UI/client plus browser integration; #7 owns final live acceptance |
| 7 | [[EI-R1] Qualify the live pipeline-history release and complete its operating handoff](issues/release-qualification.md) | W3 | #6 supplies deployed browser journey | Source→batch→dataset→API→browser reconciliation and owned cleanup |

## Evaluations and gates

| Wave | Readiness gate before its stories | Independent evaluation after its stories |
|---|---|---|
| W1 | Owner confirms collection target, source grants and rollout readiness | [Wave 1 Evaluation — authorized GitLab and Jenkins collection](issues/eval-collection.md) |
| W2 | Owner confirms dataset and API rollout readiness | [Wave 2 Evaluation — published pipeline datasets and authorized reads](issues/eval-dataset-api.md) |
| W3 | Owner confirms Product rollout and final live verification readiness | [Wave 3 Evaluation — live Product Insights pipeline-history release](issues/eval-product-release.md) |

The engine adds the initial owner plan-acceptance gate. Acceptance is human for
each evaluation. Readiness is separate from evaluation and accounts for existing
merge-triggered deployments. No gate is needed for an ordinary code review or
test execution. Within accepted boundaries, independent work proceeds under the
confirmed policy without repeated story-level permission requests.

## Dependency graph and parallelism

```mermaid
flowchart LR
    A[Owner accepts plan] --> R1[W1 readiness]
    R1 --> S1[1 Credential removal]
    R1 --> S2[2 Native GitLab collection]
    S2 --> S3[3 Automatic pickup and runtime]
    S1 --> E1[W1 evaluation]
    S2 --> E1
    S3 --> E1
    E1 --> R2[W2 readiness]
    R2 --> S4[4 Pipeline publication]
    S4 --> S5[5 Query and refresh API]
    S4 --> E2[W2 evaluation]
    S5 --> E2
    E2 --> R3[W3 readiness]
    R3 --> S6[6 Product view]
    S6 --> S7[7 Live release qualification]
    S6 --> E3[W3 evaluation]
    S7 --> E3
```

The confirmed **#2 → #3** dependency is included in the interview record:
both touch the collection handoff and the runtime needs the native authority
contract. #1 and #2 can run concurrently. Runtime-only infrastructure preparation
can happen independently, but #3 integrates shared Gateway code after #2.
Maximum concurrent actions remains two. Later waves retain the agreed
publication→API and UI→qualification order.

## Reuse and disposition

- Reuse the existing epic without changing its wider outcome or design-gate
  history. This flow completes the pipeline-history subset, not the whole epic.
- Reuse #9910, retaining AC-01..03 and SCN-01..03. Its approved body adds the
  release's lineage reference and native parent link; no acceptance
  expansion or replacement defect is needed.
- Publish six new stories using the publication journal and exact-title
  duplicate checks. Existing lineage, catalog and
  business-context stories remain distinct; their already merged work is reused.
- Keep #8887 and its completed flow closed. No old budget, 48-hour campaign or
  unfinished broad acceptance is imported into this release.

## Limits and live prerequisites

Confirmed agent-spend cap: USD 600 total; max 14 days, three attempts/node and
two concurrent actions. Policy expiry is 14 days after actual plan emission.
Do not auto-raise any limit or inherit a POC reservation.

Preflight refreshed 2026-11-17: user session and GitHub App valid; code repository
verified; Product delivery home unchanged. Project is uncapped and metered;
dollar headroom remains unavailable. Require a clean budget/policy gateway
preview before registration. The sole related existing flow is the completed
POC; no #7295 pipeline-history flow was found.

Native source login, fresh grants and Jenkins fixture availability are live
prerequisites; the POC's disposable infrastructure is not assumed to remain.
The delivery operator resolves the private target/resource/cost configuration
and obtains required native consent at readiness. IAM prerequisites remain
coordinator-owned. Each blocked check must state the exact missing item,
responsible owner and next action. Independent implementation does not require
live fixture access.

## Implementation discipline

Keep task boards to a few observable deliverables tied to the story's ACs:
the actual route/runtime handoff, relevant failure recovery, meaningful tests,
and the named delivery evidence. Do not create separate exploratory phases for
already verified facts or treat every assertion as another story.

Evaluate the real entry point and an independent oracle. Publish exact selectors
when implemented; planned commands are not claimed to exist. Repair the
responsible component for a reproduced failure, reuse its current task board,
and report progress as completed behavior/ACs rather than attempts spent.
The evaluation issues are run-only; their harness belongs to the implementation
stories. No evaluation expands the release to a new provider or analytics suite.

Publication, local validation, gateway preview and inert registration are complete.
The owner next reviews the plan and answers the engine acceptance gate, followed
by W1 readiness; this authoring skill never runs either approval.

## Published issue index

| Work | Issue |
|---|---|
| credential-revocation | [#9910](https://github.com/aws-e/adp/issues/9910) |
| managed-gitlab-collection | [#10157](https://github.com/aws-e/adp/issues/10157) |
| optional-collection-runtime | [#10158](https://github.com/aws-e/adp/issues/10158) |
| pipeline-dataset-publication | [#10159](https://github.com/aws-e/adp/issues/10159) |
| pipeline-history-api | [#10160](https://github.com/aws-e/adp/issues/10160) |
| product-pipeline-view | [#10161](https://github.com/aws-e/adp/issues/10161) |
| release-qualification | [#10162](https://github.com/aws-e/adp/issues/10162) |
| eval-collection | [#10163](https://github.com/aws-e/adp/issues/10163) |
| eval-dataset-api | [#10164](https://github.com/aws-e/adp/issues/10164) |
| eval-product-release | [#10165](https://github.com/aws-e/adp/issues/10165) |
