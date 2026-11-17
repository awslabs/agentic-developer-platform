# Confirmed intent: first usable Engineering Insights pipeline view

Status: **intent confirmed by the owner on 2026-11-16** ("yesm can you impliment this end to end?"). The scope, limits and wave boundaries are confirmed. Detailed backlog publication was subsequently authorized by the owner ("so what are you waiting for?"); confirmation recorded on 2026-11-17. Registration remains separate from the owner's engine acceptance.

Deliver one useful slice of [Engineering Insights #7295](https://github.com/aws-e/adp/issues/7295):
an authorized Product member can request collection and view normalized pipeline
history from one managed GitLab project and one Jenkins job in Product Insights.
The view shows source, native record link, timestamp, normalized and original
status/result, available duration, collection freshness and coverage. Unsupported
or absent fields remain unavailable. Counts and sampled rows must reconcile with
independent reads of the selected source window.

This first release demonstrates native connection reuse, actual DevLake model
normalization, governed publication and an authorized Product read path. The
broader requirements/test lineage and ROI outcomes stay on #7295 for subsequent
flows; this flow's completion does not close the whole epic.

## Confirmed decisions

1. **Outcome:** accept the pipeline-history slice above as the first release.
   Requirements-to-tests lineage is the next analytical slice, with its own
   bounded flow. Do not fold the whole historical epic into this release.
2. **Product and code:** use the existing ADP Platform Product and its ADP
   Platform Project; all implementation issues target the bound `aws-e/adp`
   repository. Use managed GitLab plus Jenkins for the first data pair.
3. **Delivery home:** reuse #7295 in `aws-e/adp`. Put new planning artifacts in
   `doc/engineering-insights/delivery-flow/plans/adp-7295/`, following the owner's
   requested `doc/engineering-insights/` location. Reuse existing issues wherever
   their acceptance criteria cover the work; keep the completed POC closed.
4. **Waves:** three independently evaluated waves: authorized collection;
   published dataset and read API; Product view and final live acceptance.
   Independent work may run in parallel, with at most two active actions.
5. **Boundary and operations:** on-demand refresh, exactly two providers, a
   lookback of at most 30 days and at most five pages per source. Retain explicit
   grants, tenant/Project isolation, native GitLab connection reuse, IAM-only
   PostgreSQL authentication, a deployment feature flag and optional Insights
   infrastructure. Scope operational actions to the existing development target
   after each wave's readiness checkpoint. No recurring scheduler, provider
   expansion, broad scorecards, reverse ETL or 48-hour campaign in this flow.
6. **Limits:** propose a new **USD 600 total agent-spend cap**, 14 days maximum
   wall clock, expiry 14 days after plan emission, three attempts per node and
   two concurrent actions. Propose develop/review/repair/merge plus the explicitly
   gated deploy/operate actions below. The Project is currently uncapped and
   metered; accounting availability is unavailable, so no dollar headroom is
   asserted. Recheck budget and require a clean gateway preview before
   registration. Infrastructure costs and exact target/source authority must be
   reviewed at readiness; the agent cap does not bound AWS spend. Do not inherit
   the old POC's spend increases or silently raise this cap.
7. **Acceptance:** human acceptance of one independent evaluation per wave.
   Existing local tests are useful inputs, but no verified deterministic harness
   currently establishes this complete live release. Execution can proceed
   unattended within accepted wave boundaries; this proposal does not promise
   unattended human decisions. The owner also accepts the initial engine gate.

## Reuse and architectural boundary

Use the existing ADP source registry, native connection broker, collection grants,
worker fences/checkpoints, and the pinned upstream DevLake converters. Managed
GitLab discovery already reuses native OAuth; collection still needs the bounded
authority bridge. Do not introduce a second vault token for that native source.
Jenkins uses its existing supported registered-credential path.

Preserve DevLake's raw/tool/domain model and the native provenance on normalized
`CICDPipeline` records. Reuse existing tenant/Project isolation cells and IAM/TLS
database clients. The broader source model supports more entities than this
first slice actually collects; GitLab merge requests and deployments must not
be represented as collected by this pipeline-only implementation.

Propose applying the architecture's initial S3/Parquet/DuckDB pattern to this
pipeline dataset: source-owned immutable evidence and manifests, curated Parquet,
and bounded parameterized reads. This is a proposed extension of the documented
requirements/test query pattern, not a claim that a live pipeline dataset already
exists. Publication retains exact input references, mapping version, revision,
freshness and completeness. Readers resolve authorized artifacts server-side;
they do not query Gateway/engine operational tables or accept arbitrary SQL or
storage paths from a caller.

Insights-specific runtime, query code, schemas, Terraform and owning deployment
remain in `modules/insights/`. Limit Gateway changes to existing connection and
collection boundaries plus the narrow authorized Product API/UI integration.
Reuse POC code through its existing interfaces; avoid a wholesale file move or a
new general-purpose collector framework. Bind existing deployment resources and
state before planning changes. Apply no saved POC Terraform creates.

## Confirmed waves and completion evidence

| Wave | Confirmed story boundaries | Independent completion evidence |
| --- | --- | --- |
| W1: authorized collection | Reuse credential revocation defect #9910; bridge managed GitLab authority into collection; qualify the optional runtime and durable callback/egress path | Real selected GitLab and Jenkins records reach their DevLake normalized rows; independent source reconciliation; retries and lost completion do not duplicate rows; revoked grants and foreign scope are denied |
| W2: dataset and API | Publish an immutable pipeline dataset from completed collection evidence; serve a bounded authorized pipeline-history API | Expected rows and source references match; duplicate/replayed input preserves totals; failed publication preserves the previous visible dataset; foreign artifacts and arbitrary queries are rejected |
| W3: Product view and acceptance | Integrate pipeline history/refresh into the existing Product Insights page; qualify the compatible release and publish a concise operating handoff | Browser/API/source samples agree; partial coverage and stale/unavailable data are visible; two-Project denial, restart/replay and flag-disabled behavior pass |

The confirmed backlog reuses #9910 and creates six implementation stories and
three evaluation issues. It preserves existing criteria and parent links, records
planned files, and includes the native-bridge → runtime dependency. Architecture
and acceptance details belong in each bounded story.

## Deployment and readiness

Main-branch merges under Gateway and owning Insights paths can trigger existing
deployment workflows. The Insights workflow currently defaults to an infra
apply. Every wave that can cause these effects is therefore operational and has
an explicit readiness checkpoint before its stories. The plan does not describe
these merges as having no deployment effect.

Use existing pipeline rollouts and their evidence. Avoid extra per-story manual
deployments; activate the optional collector once for the accepted live slice,
reuse that runtime, and perform one final integrated acceptance. Additional
repair rollouts require a concrete failing check. Exact rollout count cannot be
promised while main-branch deployment triggers remain in place. Changing those
shared triggers is outside this initial proposal.

Before an operational wave, confirm the private target and applicable account,
the exact resources and source scopes, valid grants, fresh plans/imported state,
any external cost ceiling, and rollback/owned-cleanup boundaries. Preserve
existing native data and shared resources. A readiness checkpoint cannot stand
in for a missing real login or native source grant. IAM prerequisite changes
remain with the access coordinator unless separately authorized.

The initial plan acceptance, per-wave readiness checkpoints and human wave
evaluations are distinct. Registration is inert; this skill never answers those
gates or dispatches implementation agents.

## Proposed interview record

The following record contains the confirmed intent and backlog dependencies.
Publication and inert registration are authorized; engine acceptance remains an
owner decision.

```json
{
  "epic": "engineering-insights",
  "title": "Engineering Insights: normalized pipeline history",
  "description": "Deliver authorized on-demand managed GitLab and Jenkins collection through existing DevLake normalization, governed publication and a Product Insights pipeline-history view. This is the first bounded release under epic 7295.",
  "story_repositories": {
    "credential-revocation": "aws-e/adp",
    "managed-gitlab-collection": "aws-e/adp",
    "optional-collection-runtime": "aws-e/adp",
    "pipeline-dataset-publication": "aws-e/adp",
    "pipeline-history-api": "aws-e/adp",
    "product-pipeline-view": "aws-e/adp",
    "release-qualification": "aws-e/adp"
  },
  "waves": [
    {
      "ref": "w1",
      "title": "Authorized collection",
      "description": "Reuse existing connections and qualify one bounded two-provider collection slice.",
      "stories": [
        "credential-revocation",
        "managed-gitlab-collection",
        "optional-collection-runtime"
      ],
      "evaluation": "eval-collection",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "deploy",
        "operate"
      ],
      "effects": [
        "external_spend"
      ],
      "readiness_gate": {
        "title": "Owner confirms collection target, source grants and rollout readiness"
      }
    },
    {
      "ref": "w2",
      "title": "Pipeline dataset and read API",
      "description": "Publish governed pipeline data and expose one bounded authorized query path.",
      "stories": [
        "pipeline-dataset-publication",
        "pipeline-history-api"
      ],
      "evaluation": "eval-dataset-api",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "deploy"
      ],
      "effects": [
        "external_spend"
      ],
      "readiness_gate": {
        "title": "Owner confirms dataset and API rollout readiness"
      }
    },
    {
      "ref": "w3",
      "title": "Product view and release acceptance",
      "description": "Serve the useful Product view and independently verify the integrated release.",
      "stories": [
        "product-pipeline-view",
        "release-qualification"
      ],
      "evaluation": "eval-product-release",
      "actions": [
        "develop",
        "review",
        "repair",
        "merge",
        "deploy",
        "operate"
      ],
      "effects": [
        "external_spend"
      ],
      "readiness_gate": {
        "title": "Owner confirms Product rollout and final live verification readiness"
      }
    }
  ],
  "edges": [
    [
      "managed-gitlab-collection",
      "optional-collection-runtime"
    ],
    [
      "pipeline-dataset-publication",
      "pipeline-history-api"
    ],
    [
      "product-pipeline-view",
      "release-qualification"
    ]
  ],
  "policy": {
    "allowed_actions": [
      "develop",
      "review",
      "repair",
      "merge",
      "deploy",
      "operate"
    ],
    "limits": {
      "max_spend_usd": "600",
      "max_wall_clock_seconds": 1209600,
      "max_attempts_per_node": 3,
      "max_concurrent_actions": 2
    }
  }
}
```
