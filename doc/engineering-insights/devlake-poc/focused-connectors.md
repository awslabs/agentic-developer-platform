# Focused connector POC

Requirements revision: `focused-connectors-2026-11-11`. The owner selected a
focused SonarQube, Jenkins and Argo CD connector POC for [#8887](https://github.com/aws-e/adp/issues/8887).
This revision replaces the remaining full-campaign acceptance contract. It does
not retroactively change completed implementation results or claim live success.

The focused run's live results, cleanup inventory and explicit retained records
are in [the 12 November 2026 results](focused-results-2026-11-12.md).

## Outcome and architecture

Prove that ADP can reuse Apache DevLake provider code to discover real tool
resources and enrich a Project Profile using ADP's existing connection authority.
The coordinator owns deployment, live verification, evidence and cleanup.

```mermaid
flowchart LR
  U[Authorized Profile user] --> G[ADP Gateway and registered credentials]
  G --> C[Optional Go connector API]
  C -->|Signed request for an authorized source page| G
  G --> S[Disposable SonarQube]
  G --> J[Disposable Jenkins]
  G --> A[Disposable Argo CD]
  C -->|DevLake discovery results| G
  G --> P[Profile suggestions and selected enrichment]
```

Reuse `modules/connectors/devlake` and its pinned upstream extraction, patches,
API build and separate `infra/main.tf`. Gateway owns credentials, current actor
and tenant checks, source bindings, Product operations and Profile updates in
`modules/gateway/src/product_onboarding/` and
`modules/gateway/src/internal/profile_discovery_authority.py`. Provider tokens
stay in the Gateway credential path; the Go service receives authorized pages.
No collection worker, connector database or Insights service is needed.

Deploy one API image by digest, with one coordinated disposable-tool fixture
setup. Both the optional infrastructure and connector discovery default off.
Use the registered service identity, exact callback permissions, bounded network
access and verified HTTPS provider endpoints. Never disable certificate checks.
Keep all account, tenant, endpoint and credential configuration private.

Use run-owned projects, jobs and applications and separate bootstrap and read
credentials. A SonarQube project maps to Profile quality/observability, a Jenkins
job to pipelines, and an Argo CD application to deployments. Compare discovery
with direct native API readback; deployment health is not the discovery oracle.

## Focused acceptance

These new IDs deliberately do not recycle the previous EC/AC IDs. Each row is
a manual live procedure; unit/fixture results are reported separately. Record
source and requirements revisions, actual requests, sanitized responses,
operation IDs and every failed attempt in private evidence. Poll observable
operation state with a deadline; timeout is incomplete, never success.

| ID / scenario | Setup and action | Independent expected result | Owner / phase |
|---|---|---|---|
| FC-01 / SCN-FC-01 | Start the pinned API through its optional module with collection and Insights absent. | Ready API; digest/source manifest match; no new connector DB or worker; exact owned resource inventory. | Coordinator / deploy |
| FC-02 / SCN-FC-02 | Seed known SonarQube projects, Jenkins jobs and Argo CD applications. Register read credentials and bindings through ADP. Run native onboarding discovery through the Go service. | All three return expected native IDs/names/types; trace identifies the actual extracted provider path; complete pages and no credentials in results. | Coordinator / live |
| FC-03 / SCN-FC-03 | Apply selected suggestions to a run-owned Profile, retry the same request, and read the Profile back. Include a manual field/choice before enrichment. | Correct destinations and provenance; manual choice retained; retry does not duplicate entries. | Coordinator / live |
| FC-04 / SCN-FC-04 | Attempt discovery/read with a distinct unauthorized tenant or Project actor; revoke the owned binding/credential and retry as its former user. | Denied access; no foreign source data or enrichment; current authority is checked at the provider boundary. | Coordinator / live |
| FC-05 / SCN-FC-05 | Switch connector discovery off and retry; read native GitHub/Jira/Profile paths under their existing authority. | Optional discovery is unavailable; native paths remain usable; collection stays off. | Coordinator / live |
| FC-06 / SCN-FC-06 | Restore prior configuration; remove only run-owned fixtures, bindings and temporary credentials; independently read inventories. | Owned resources absent or explicitly retained with owner/expiry; shared resources unchanged; concise reuse recommendation and remaining limitations. | Coordinator / close |

## Delivery and recovery

1. Prepare the image and minimal installation inputs; verify native registration,
   selected account and owned cleanup inventory before creating resources.
2. Install the optional API and three disposable tools once, then execute
   FC-01 through FC-05. Fix only defects on this path and rerun affected checks.
3. Execute FC-06, publish the evidence mapping, and conclude the existing flow.

Use existing stories #8894 (deployment/live verification), #9111 (live evidence
review), #8895 (recommendation and cleanup), and #9112 (closure evidence review).
Superseded #9437 and merged recovery implementation remain in the history;
do not reopen them for analytics work. Preserve passed flow nodes, costs, budget
and retry receipts. Replace remaining campaign nodes with this revision through
the normal amendment API; evidence reviewers use FC-01 through FC-06. No new
budget, per-provider delivery wave or generic repair framework is implied.

An interrupted setup resumes from actual owned-resource readback. Do not replay
saved Terraform creates or delete shared resources to make a retry work. Native
credential, source and data gates remain. A missing authority or failed cleanup
stays an explicit blocker; neither can be waived by a successful code test.

## Previous requirements and follow-up

The previous requirements remain in Git history and issue revisions. Their
unexecuted live criteria are **deferred**, not passed. Completed provider code,
fixtures and isolated tests for GitLab, PagerDuty, Linear and Slack are retained.

| Previous epic criteria | Focused replacement | Follow-up in #7295 |
|---|---|---|
| EC-01 | FC-01/02, three-provider scope and authority | Full collection mappings and readiness |
| EC-02 | FC-01/05, API artifact and optional module | Worker, PostgreSQL/IAM collection, raw/tool/domain metrics |
| EC-03, EC-04, EC-05 | None; deferred | Immutable ingestion, shared lineage/acceptance chain, work/cost analytics |
| EC-06 | FC-02/04/05, bounded connector checks | 48-hour campaign, 20 updates, latency/load and collection recovery |
| EC-07 | FC-06 | Separate Insights reuse/operations recommendations |
| EC-08, EC-09 | FC-02/03/04/05 | Broader provider/UI/collection acceptance |
| EC-10 | FC-04, connector authority only | Raw storage, DB/S3, derived-read and lineage isolation |
| EC-11 | FC-01 through FC-06 for three providers | GitLab/PagerDuty/Linear/Slack live proof; normalization/analytics |

The Engineering Insights epic [#7295](https://github.com/aws-e/adp/issues/7295)
owns scheduling and acceptance of this deferred work under its own design gates.
This POC does not approve that epic or establish production readiness.
