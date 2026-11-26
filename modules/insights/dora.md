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

Causal incident records must identify the exact admitted deployment reference,
incident ID, start time, restoration time, and retained evidence reference.
Incident coverage is separate from deployment coverage. The repository
collection feeds currently produce deployment coverage and deployed commit
samples; they do not yet produce complete causal incident coverage. The two
incident-dependent metrics remain unavailable until an admitted incident source
supplies that evidence. No incidents or coverage are inferred from an empty list.

For a live demo, first verify current source access, an active collector cell,
collection/export consent, compatible reviewed service images, and a sealed
history publication. These are separate prerequisites. A GitHub HTTP 403 is a
source permission result; a missing cell or consent is a native runtime admission
result. Local tests and source CI do not establish live deployment acceptance.
