# Engineering Insights

Start with the user questions and views, then identify the evidence needed to
answer them.

1. [Views and metric definitions](views-and-metrics.md): DORA delivery
   performance, flow and velocity, quality, security/readiness, costs, agent
   operations, reliability and developer experience.
2. [Data-capture catalogue](data-capture-catalog.md): which source records and
   changes each view needs, their identity and linking rules, capture methods,
   and current implementation gaps.
3. [Existing architecture](../../docs/engineering-insights/architecture.md) and
   [lineage contracts](../../docs/engineering-insights/lineage-schema.md): the
   underlying module boundaries, storage approach and versioned evidence model.

The [native delivery lineage export](native-lineage-export.md) describes the
bounded source and default-off emitter; it does not establish live availability.

The catalogues are a product/design proposal grounded in the repository and
current measurement guidance. They do not claim that all these views, collectors
or contracts are deployed. Delivery remains tracked under
[Engineering Insights #7295](https://github.com/aws-e/adp/issues/7295).

The completed [focused connector POC](devlake-poc/focused-results-2026-11-12.md)
and [managed GitLab reuse](devlake-poc/managed-gitlab-profile.md) supply reusable
foundations. The proposed first release qualifies GitLab/Jenkins collection and
pipeline history. The catalogues show the additional evidence needed for DORA
and wider engineering outcomes; they do not expand that release's budget or
acceptance scope.
