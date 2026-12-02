# Focused connector POC results — 12 November 2026

**Verdict: reuse the DevLake connector code for ADP Profile discovery and enrichment.**
The focused SonarQube, Jenkins and Argo CD checks passed against real disposable
tools. The optional runtime was then removed and Gateway configuration restored.
This establishes connector reuse; Engineering Insights collection and analytics
remain under [#7295](https://github.com/aws-e/adp/issues/7295).

Scope and acceptance are defined by
[focused-connectors.md](focused-connectors.md), revision
`focused-connectors-2026-11-11`, for [#8887](https://github.com/aws-e/adp/issues/8887).
The accompanying [sanitized evidence](focused-results-2026-11-12.json) records
operation IDs, exact artifact/source digests, outcomes and private-receipt hashes.
Account, tenant, endpoint and credential configuration stays private.

## What ran

ADP's native credential and Profile APIs registered three read credentials and
selected one source binding per provider. Gateway called the optional Go API;
the Go service used its actual IRSA identity and signed callbacks to obtain
authorized provider pages from Gateway. Provider tokens stayed in Gateway.
The returned execution evidence identifies these extracted upstream functions:

- `github.com/apache/devlake/plugins/sonarqube/api.ADPListRemoteScopes`
- `github.com/apache/devlake/plugins/jenkins/api.ADPListRemoteScopes`
- `github.com/apache/devlake/plugins/argocd/api.ADPListRemoteScopes`

Their runtime executable and embedded source-manifest hashes match the published
OCI artifact. The upstream revision was
`6502e549f58eb40c40ccbcd39aab9bc8eea6616f`; the tested customization was
`06bbf6ee75b2a1aa9d050b65dadf058d08aa4cb6`. Gateway used
`028005996478a831d9a7acd9bc0ba3e4c9135dea`.

The tools were SonarQube `26.11.0.134175`, Jenkins `2.580.2` and Argo CD `v3.6.1`.
Jobs were disabled, Argo had no sync controller, and all resources were disposable.
Verified HTTPS remained enabled throughout. No collection worker, connector
database or Insights service was deployed.

## Acceptance results

| Criterion | Live result |
|---|---|
| FC-01 | Optional API ready at its pinned image digest; source/artifact agreement verified; no worker or new connector database. |
| FC-02 | Complete discovery returned two known SonarQube projects, the selected Jenkins job and two known Argo applications. Native API reads independently confirmed the IDs. Three execution pages identify the extracted provider functions; provider credentials are absent from the results. |
| FC-03 | Only the selected sources enriched `advanced.observability`, `advanced.pipelines` and `advanced.deployments`. An identical retry created no duplicates. After manually clearing pipelines, fresh discovery/enrichment preserved the explicit empty choice. Connector provenance and the manual choice were read back. |
| FC-04 | A distinct registered IAM service passed its module-control positive check but received 404 for Project access and 403 for discovery resolution without the required capability. Expiring the owned Jenkins credential caused its former user's discovery retry to return 404; old execution pages were no longer disclosed. |
| FC-05 | Disabled optional discovery returned 404 because source authority was hidden; enrichment returned 503 `feature_disabled`. Optional sources disappeared. Native Profile/GitHub reads and the same existing Jira connection remained usable; collection stayed off. |
| FC-06 | Gateway restoration verified on 12 replicas before releasing the maintenance reservation. The optional API, both owned namespaces, temporary registry rows, owned Argo CRDs, CA ConfigMap, owned API image tags and Jenkins fixture repository were removed. Native source bindings were unlinked, the disposable Product archived, and private fixture tokens/keys removed. Retained records are listed below. |

## Fixes and retained evidence

[PR #9906](https://github.com/aws-e/adp/pull/9906) fixed the optional API's
restricted-pod compatibility and excluded the Go container from unrelated
runtime instrumentation.
[PR #9908](https://github.com/aws-e/adp/pull/9908) fixed the actual discovery
blocker: Debian slim lacked CA roots, so STS credential acquisition failed TLS
verification before any callback. The pinned static Debian runtime contains
150 public roots. The image test now verifies a usable trust store across the
base layers. No IAM expansion or disabled certificate verification was needed.

The initial discovery operation reported `state=succeeded` with
`coverage=unavailable`; it was **not** accepted. After the runtime fix, a new
operation returned complete coverage. Harness assumptions were corrected to
match the implemented API: discovery lists five authorized candidates before
enrichment selects three, and disabling source authority can return 404.
Earlier attempts remain distinguishable in the private receipts.

Credential deletion exposed a separate existing lifecycle defect:
[#9910](https://github.com/aws-e/adp/issues/9910). Secrets Manager deletion was
scheduled successfully, but deleting the metadata row violated the foreign key
from retained Profile binding history. The completed POC cleanup therefore
retains these explicitly identified records:

| Retained item | Owner and disposition |
|---|---|
| Coordinator-managed IAM prerequisites | Access coordinator; retained under the standing instruction. The original connector Terraform backend contains only the imported role and inline policy, with zero planned resource changes. No workload remains attached. |
| Archived Product/base Project and operations | ADP native audit lifecycle. The API requires the base Project to remain bound; source bindings are tombstoned. No raw database deletion was used. |
| Three credential metadata rows | POC coordinator; explicitly expired through the native API, source bindings unlinked, and provider infrastructure removed. Review retention on 2026-11-19 under #9910. These rows retain no usable source access. |
| Scheduled secret deletion | Existing AWS recovery window preserved; read-only metadata confirms deletion scheduled for all three owned secrets. No force deletion. |
| Shared API image repository | Platform owner; only the two run-owned image tags were removed. |

These are audit/recovery records, not a running POC deployment. The temporary
Gateway trust mounts, provider host aliases and callback address pins are gone.

## Next decision

Continue with the existing optional Go connector module and native Profile
authority. Keep configuration and credentials in ADP; ship the Go service as a
pinned image built from the maintained extraction. The POC demonstrates the
three additional providers alongside existing native GitHub/Jira integration.

Before production adoption, resolve credential lifecycle defect #9910 and use a
durable callback egress design instead of the temporary DNS pin used here.
The distinct-actor/revocation proof does not establish complete cross-tenant
analytics isolation. Collection scheduling, PostgreSQL/IAM collection, DevLake
domain-model normalization, shared lineage, metrics, dashboards/SSO and live
GitLab/PagerDuty/Linear/Slack qualification remain separate work in #7295.
No full-campaign or production-readiness acceptance is claimed by this report.
