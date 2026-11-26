# DORA measurements from repository evidence

The Product Insights DORA panel reads the selected GitHub or GitLab repository
and deployment environment from a sealed history publication. It requires current
Product and repository access before reading and again before returning results.
It does not require Jira. The existing history reader feature switch controls the
route; no additional IAM permissions or public service endpoint are introduced.

Choose a repository, the exact provider environment name, and a reporting window.
The UI defaults to fourteen complete UTC days. Results show each metric's sample
size, missing evidence, dataset version and reporting window. A missing snapshot,
partial collection, or revoked source cannot produce a zero scorecard.

| Metric | Measurement and evidence |
| --- | --- |
| Deployment frequency | Unique successful provider deployment IDs divided by days in the window. Repeated status observations do not add deployments or move their first success. Requires complete deployment collection for the window. |
| Lead time for changes | Median committed timestamp to first successful deployment for the commits explicitly identified by deployed revisions. This is a sample of deployed revision commits; it does not infer intervening commits or substitute pull request merge time. |
| Change failure rate | Fraction of deployments with an explicit causal incident during the seven days after delivery. Only deployments with a completed observation window qualify. Requires complete incident coverage as well as deployment coverage. |
| Failed deployment recovery time | Median incident start to confirmed restoration for the eligible causal incidents. Missing restoration or coverage remains unavailable. |

Provider statuses are source-reported deployment evidence. An environment name
such as `production` is insufficient to establish target-verified production
classification. The panel labels unqualified populations as environment/demo
measurements. Failed CI jobs alone are not proof of failed production changes.

The deployment collector retains GitHub's native commit response separately from
its deployment/status payloads and binds it to the same repository and SHA.
GitHub collection therefore needs both deployment and commit read access through
the existing installation. GitLab uses the deployment job's native commit ID and
committed date. Neither path copies credentials into evidence or follows a
provider-supplied commit URL.

The publication authority supplies a coverage window only when the job starts
at the beginning and reaches the final provider page under current grants. A job
that resumes a continuation does not establish complete population coverage on
its own. Page, byte, deadline and admission limits remain enforced. Deployments
from partial jobs remain useful observations but cannot establish a complete
frequency denominator.

Causal incident records identify the exact admitted deployment reference,
incident ID, start time, restoration time, and retained evidence reference.
The existing GitHub Actions and GitLab CI completion hooks accept the
`incident-report` format described below. They retain the original bytes through
the same scoped upload sessions as test reports. Admission reparses those bytes
and compares the normalized incident records before committing them. A changed
projection, missing artifact or foreign source reference fails admission.

Incident coverage is separate from deployment coverage. Repository collection
does not infer incidents from issues or failed pipelines. A source must explicitly
report the full incident population for an environment and time interval. A
partial or missing report leaves the two incident-dependent metrics unavailable.
An empty list establishes zero failures only with explicit complete incident
coverage and a nonempty, mature deployment population.

## Publishing incident evidence

Use the existing [CI completion hooks](integrations/ci/README.md) with a report
descriptor whose `format` is `incident-report`, an empty test `selection`, and
the digest of the retained JSON bytes. The metadata's run, job, attempt, revision,
provider and repository must match the current runner. The source-owned incident
export must satisfy [incident-report-v1.json](schemas/incident-report-v1.json).
For example, this fictional report identifies a deployment already in history:

```json
{
  "schema_version": "incident-report/1.0",
  "source_system": "github",
  "source_scope": "42",
  "subject_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "run_id": "314",
  "run_attempt": 1,
  "job_id": "incident-export",
  "environment": "staging",
  "observed_at": "2026-11-20T00:00:00Z",
  "coverage": {
    "start": "2026-11-01T00:00:00Z",
    "end": "2026-11-20T00:00:00Z",
    "complete": true
  },
  "incidents": [{
    "incident_id": "outage-7",
    "started_at": "2026-11-02T01:00:00Z",
    "restored_at": "2026-11-02T03:00:00Z",
    "caused_by_deployment_ref": {
      "tenant_id": "tenant-example",
      "project_id": "project-example",
      "source_connection_id": "source-example",
      "record_type": "deployment_attempt",
      "record_id": "deployment-example",
      "record_revision": "retained-revision-example"
    }
  }]
}
```

The causal reference must be copied from the actual admitted deployment; its
revision is not a Git SHA. GitLab uses `source_system: gitlab` and its numeric
project ID, pipeline ID and job ID. The existing source publisher derives these
identities independently from runner variables. It does not grant source consent.

Reports are bounded to 16 MiB, 9,998 incidents and a coverage interval of at most
90 days. Incident start must lie inside the interval; restoration must follow
start and cannot be later than `observed_at`. Use `restored_at: null` for an open
incident. A later report can supply its restoration without rewriting history;
the latest observation for that incident and environment wins. Conflicting
observations at the same time remain an error. Repeated statuses or reports do
not add failures. A causal reference to another successful status of the same
deployment still counts that deployment once.

For a live demo, first verify current source access, an active collector cell,
collection/export consent, compatible reviewed service images, and a sealed
history publication. These are separate prerequisites. A GitHub HTTP 403 is a
source permission result; a missing cell or consent is a native runtime admission
result. Local tests and source CI do not establish live deployment acceptance.
