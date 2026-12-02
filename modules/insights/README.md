# Engineering Insights

Engineering Insights is an independently deployed module. Its emitter and distiller
services, evidence schemas, deployment infrastructure and CI live here rather than
in the gateway. The gateway may expose only the bounded data owned by the gateway.

The service implementations belong to the separate emitter and distiller stories;
this module initially establishes their deployment boundary. No Insights resources
are provisioned by an agent or by pull-request CI. Platform administrators apply
the one-time runner permissions before the first deployment. Insights owns its
deployment role, EKS access, workload ceilings and prerequisite Kubernetes RBAC
in [`bootstrap`](bootstrap/README.md); the original automation backend composes
those definitions. Workload roles remain in `platform/identity.tf` and the existing
Insights workload state.

## Optional continuous release

Fresh installations keep collection off. Ordinary infrastructure and image releases,
including worker image recovery, retain the installed controller's source/native
refresh flags and collector cell from Terraform state. They still require the
protected runtime URLs, network admissions and workload identity configuration.
An unreadable controller state stops planning instead of silently disabling collection.
To remove the schedule and native-publication permissions deliberately, select
the `disable-continuous` workflow stage or invoke `deploy.sh --disable-continuous`
with the confirmed environment and region; `--plan` previews the change. This does
not delete durable cursors, pending records or published facts.

The `continuous` stage in `insights-deploy.yml` runs only on an explicit dev/apply
dispatch with an engine-approved source, definition, correlation and contract digest.
Its protected settings must identify the current collector cell, eleven source
bindings, immutable emitter/worker/collector images and the installed Gateway image
and source revision (`ADP_INSIGHTS_CONTINUOUS_GATEWAY_IMAGE`,
`ADP_INSIGHTS_CONTINUOUS_GATEWAY_REVISION`). Frontend prerequisites are the separately authorized
`gateway-frontend-deploy.yml` release's run ID, attempt, source revision and
workflow-definition revision (`ADP_INSIGHTS_CONTINUOUS_FRONTEND_RUN_ID`,
`ADP_INSIGHTS_CONTINUOUS_FRONTEND_RUN_ATTEMPT`,
`ADP_INSIGHTS_CONTINUOUS_FRONTEND_REVISION`,
`ADP_INSIGHTS_CONTINUOUS_FRONTEND_DEFINITION_REVISION`). The trusted deployment
identity needs read access to the signed frontend release in the existing private
deployment-evidence store, the frontend CloudFront domain parameter and the
reviewed Gateway image tag. Source setup and checks must be staged under the
existing Insights evidence bucket's `continuous/v1/` prefix. Apply the scoped
deployment-role policy through its existing operator-owned infrastructure release
before dispatch; this code does not change live IAM. The stage
checks the currently served index against that release; it does not deploy Gateway
or frontend. It accepts a healthy previously pinned worker before apply but requires
the reviewed worker image afterward. Missing receipts or complete CONT/feed
observations with evidence references block the release; fixture checks do not establish live
qualification. Keep account, run, source and evidence values in private settings.

## Requirements and CI evidence capture

The `source-evidence-v1` requirement input is the labelled **frozen #7299 fixture
contract**, not an installed native exporter. Its adapter preserves the source
revision and labels admitted lineage records `frozen-7299-fixture`. It never
creates an acceptance decision. The CI adapter preserves the tested commit,
selected cases, individual result attempts and the digest of the actual report;
unreported cases remain unrun. Missing coverage, deployment, incident restoration
or native requirements export remain explicit gaps rather than inferred successes.

Each workflow attempt has its own logical execution identity; test references
include the tenant, Project and source connection. Subtest outcomes aggregate
under the selected parent test (error before failure before skip before pass).
Class/module fixture errors and skips are retained separately as `fixture_results`
in the report and admitted source evidence, without inventing executed tests.

CI input requires `test_source_time`, the immutable tested commit's timestamp.
The runner reads this timestamp and the subject SHA from the Git checkout, and
publication rejects a report whose SHA differs from the workflow subject. Test
definition envelopes use the source timestamp so the same test at the same SHA
has identical bytes across runs. Execution records retain the report time;
definition timestamps describe the source revision, not each subsequent
publication. Local report generation therefore requires a Git checkout, not
just a copied tests directory.

Insights CI writes an actual unittest report and retains it as a workflow artifact.
Publication to the existing controlled admission route is **off by default**.
An authorized owner may configure the private workflow variables
`INSIGHTS_CI_PUBLISH_ENABLED`, `INSIGHTS_CI_ADMISSION_URL`,
`INSIGHTS_CI_TENANT_ID`, `INSIGHTS_CI_PROJECT_ID`, `INSIGHTS_CI_PRODUCT_ID`,
`INSIGHTS_CI_SOURCE_CONNECTION_ID` and `INSIGHTS_CI_POLICY_REVISION`, plus the
`INSIGHTS_CI_TOKEN` secret, then explicitly dispatch `insights-ci.yml`. Pull
requests do not receive this publisher token. Publication still requires the
receiver's current Product/Project/source grant and durable admission; it does
not establish live source-to-Product acceptance. For local verification, run
`python3 modules/insights/scripts/publish_ci_evidence.py run-tests /tmp/insights-tests.json`
with the workflow's Python dependencies installed; it writes a measured report
without sending evidence or provisioning a service.

## Offline business-context projection

`projection.py` provides a read-only query over native work/cost facts and the
admitted Context relationship/contribution readback. Call
`query_authorized_projection` only with explicitly requested Project IDs and a
Project-access callback that checks the current caller; source admission alone
never grants read access. Each native fact needs its original six-field qualified
`subject_ref`, its event `effective_at` and `recorded_at`, and a `kind` of `work`
or `cost` (with decimal `amount` and `currency` for costs). Supply approved dated
relationships, admitted Contribution snapshots with pinned work links, and any
approved cost allocations with their allocation policy version and basis.
Native work not explicitly linked by an admitted Contribution still requires
an approved Product mapping from its source adapter; this query does not infer
Product membership from an Initiative or copy raw facts into another Project.

The result keeps original identities and dated relationship/mapping versions.
Combined Portfolio filters deduplicate each native fact before aggregating;
separate overlapping Portfolio totals are **not** additive. `coverage` is
`incomplete` if an input Project/link cannot be shown. `cost_by_currency`,
`allocated_by_currency` and `unallocated_by_currency` never mix currencies; if
an allocation target is hidden, the affected currency's remainder is omitted
rather than reported as zero. Context memberships are historical by default;
`regroup_at` explicitly requests a separately labelled current regrouping.
These in-process fixtures do not establish deployment or live source coverage.

`results.py` adapts a versioned published I22 snapshot to the bounded
`business_context` HTTP contract. Its caller supplies a current Project-read
authorizer, authenticated session resolver, snapshot reader and cursor-signing
secret; the adapter itself cannot mint authorization or publish a snapshot.
It rejects unavailable and incomplete data rather than constructing an empty
success. The local HTTP test uses run-owned in-memory fixtures only. The gateway
packages this canonical reader and projection into its service image and checks
current Product/Project visibility before using its read-only S3 provider. It
loads at most 2 MiB from `results/v1/{tenant_id}/{project_id}/published.json`
inside the versioned Insights evidence bucket; the bucket name comes only from
the protected `/adp/<environment>/gateway/insights-results-bucket` parameter.
No bucket configured or no published snapshot means pending, not an empty result.
A source-owned snapshot publisher is **not** supplied by this read-only story;
its publication must be established before live acceptance.

Run the standalone offline projection and admitted-registry scenarios with
`python3 -m unittest discover -s modules/insights/tests -p 'test_*.py'`.
With local `pytest` installed, `modules/insights/pytest.ini` also enables the
issue's exact `test_i22_registry.py::insights_deduplication`,
`test_i22_registry.py::insights_effective_time` and
`test_i22_registry.py::insights_projection_access` selectors. Their fixtures
are in-memory only; no service is provisioned.

The installed-CLI `test_i23_registry.py::insights_cli_context_read` selector
installs the candidate from a run-owned local HTTP gateway, reads a fixed
registry projection using synthetic login, and independently checks the
authenticated API response. It provisions no external service.

The `test_i23_registry.py::insights_cli_deduplicated_view` selector compares
two-Portfolio and historical CLI results to independent API responses, proving
one native cost and version-pinned membership at both times.

The `test_i23_registry.py::insights_cli_denial_coverage` selector compares
installed CLI denials to separate API reads after Project access is revoked,
against an older server, and while the projection is pending or incomplete.
It also checks that preexisting Product help still works.

The [lineage v2 contracts](schemas/README.md#requirements-and-test-analytics-v2)
add story/criterion revisions, coverage mappings, distinct test definitions,
pack runs, planned instances, results and acceptance assessments. The proposed
initial query path uses S3 snapshots/JSONL, curated Parquet and bounded DuckDB
workers. Schemas and offline validation exist; issue ingestion, Parquet
publication, DuckDB services and acceptance evaluation are not implemented by
this contract change. Existing v1 delivery records remain supported.

The bootstrap policy grants no IAM writes or `PassRole`. Before enabling the
pipeline, the operator must bootstrap and admit the exact emitter and distiller
roles with reviewed permission boundaries. The Insights `bootstrap` module owns
the ceiling definitions, composed by `platform/automation-infra`; workload roles
and attachments remain in the Insights workload state.
Supply those role-to-boundary inventory entries as a JSON object in the
protected environment variable `ADP_INSIGHTS_ROLE_BOUNDARIES`; local operator
runs use `TF_VAR_deployment_role_boundaries`. Before the first worker image build,
the operator must approve `ADP_INSIGHTS_ENABLE_WORKER_REPOSITORY=true` for the
owning infra stage. Before installing that image, admit its separate
`insights-worker-reader` role/boundary in the same protected inventory. Without
an approved worker image, the repository and role remain absent. Set the protected
`ADP_INSIGHTS_GATEWAY_URL`, `ADP_INSIGHTS_PROFILE_URL`, and
`ADP_INSIGHTS_CATALOG_URL` to reviewed HTTPS sources before either registry
image is installed. Terraform rejects missing or incorrectly targeted entries;
configuration alone does not grant admission. The operator-owned policies remain
authoritative. Bucket-key encryption uses the evidence bucket ARN as KMS context;
the IAM object grants additionally restrict exact evidence namespaces. The worker
identity can read registry objects but cannot write lake objects.

The [live deployment runbook](../../doc/engineering-insights/live-deployment.md)
connects the optional deployment identity, protected workflow configuration and
flow target to the existing module state.

The deployment entrypoint is `deploy.sh`. It supports `--infra`, `--emitter`,
`--worker`, `--distiller`, `--continuous`, `--disable-continuous`, `--verify`,
`--plan` and policy-only `--bootstrap-ci`. Use a
confirmed account, region and protected deployment identity; application
image stages require immutable digests; the worker must come from the selected
account's worker repository. `--bootstrap-ci` also requires `--account` and
`--kms-key-arn` for the operator-verified existing evidence key in that account
and region. The emitted policy grants only exact-key and exact-alias KMS access;
key creation, policy and tag changes remain operator-owned. See the live
deployment runbook for the matching Terraform input and required readbacks.

For an already enabled controller, register each additional project's existing
collector with `scripts/bind_continuous_controller.py`, verify its selected source
bindings and policy, then add its cell with a reviewed maintenance plan:

```bash
modules/insights/deploy.sh --infra --additional-cells '["REGISTERED_CELL_ID"]' --plan --env dev --region us-east-1
```

The list replaces the additional cells; include every additional cell to retain.
Remove `--plan` to apply the reviewed scope. The primary cell retains its existing
job. Each additional cell gets an independent one-minute CronJob, while source
collection intervals and authorization remain governed by its Product policy.
Persist the list as `ADP_INSIGHTS_ADDITIONAL_CELL_IDS` (a JSON array string) in the
existing deployment configuration. Ordinary image and infrastructure releases
preserve all installed cell schedules from Terraform state. This maintenance
option cannot enable collection when it is disabled. Verify actual collection
and admitted evidence for every added project; a created schedule alone is not
proof of collection.

PR CI runs a local QEMU software VM on ARC, using a
checksum-pinned Alpine image and Docker 28.3.3. It requires no host Docker daemon,
KVM device, privileged container, remote executor, or AWS operations. Only tracked
image contexts and the smoke script enter the VM through a read-only seed disk;
host credentials, environment, and checkout are not mounted or forwarded. Docker
builds run inside the disposable VM; cold-start containers use synthetic credentials
and no network. Only completion of both smoke checks signals the dedicated QEMU
test-exit device; ordinary shutdown is not success. A build, cold-start, boot,
or timeout failure fails the job. Host
QEMU packages come from the runner's signed distribution repositories. To reproduce,
install `qemu-system-x86`, `qemu-utils` and `genisoimage`, run
`python3 modules/insights/scripts/prepare-smoke-source.py /tmp/insights-smoke.zip`
from the reviewed commit, then
`python3 modules/insights/ci/smoke-vm.py /tmp/insights-smoke.zip`.
This path never assumes a deployment identity or publishes images. See the [architecture and operator handoff](../../docs/engineering-insights/architecture.md)
for permission setup, machine identity registration, live checks and recovery.

Registry HTTPS egress requires a separate operator admission. Set protected
`ADP_INSIGHTS_REGISTRY_HTTPS_ADDRESSES` (local: `TF_VAR_registry_https_addresses`)
to a JSON map from each configured HTTPS origin to its exact stable destination
addresses, for example `{"https://gateway.example":["192.0.2.10/32"]}`. Supply
every Gateway, Profile and catalog origin, including the port when specified;
an HTTPS L5 authority override also requires an entry. IPv4 `/32` and IPv6 `/128`
destinations are supported; broader networks and empty lists are rejected.
The operator must verify these addresses against the actual TLS endpoints and
maintain the mapping if DNS changes. TLS hostname verification stays enabled.
Only configured origins open rules, on their configured TCP port (443 by default),
and only emitter/worker pods can use them. Unrelated destinations remain denied.

Pipeline publication uses the same optional Insights worker, not a per-dataset
service. After a successful GitLab/Jenkins collection, Gateway issues a short-lived
export-purpose continuation and selects the HTTPS destination through its protected
`INSIGHTS_PIPELINE_PUBLISH_URL` setting. That URL must terminate at the worker's
`/internal/v1/pipelines/publish` route (for example,
`https://insights.example.invalid/internal/v1/pipelines/publish`); admit the
registered cell's HTTPS egress and the worker's ingress through the approved
private route. Do not route bounded exports through an API with a smaller body
limit. The worker rechecks the Gateway-issued publication token and current
source grants before writing immutable `pipelines/v1` objects and again before
moving the visible pointer, including the export delegation and its owner's
current Product/source access. Pipeline batches contain the complete bounded
enumeration, including unchanged rows; removal records remain available to the
upstream history, while the Parquet dataset contains only current rows. An empty
complete enumeration therefore clears the dataset, but an unchanged refresh does
not. Expired, non-revoked continuations can renew within the original job and grant
deadlines. A newer authorized snapshot can conditionally supersede an abandoned
pending publication without authorizing its old payload or first clearing the
last-good pointer. The worker role and its operator-approved boundary
must permit S3 writes **only** to that prefix and the separately scoped
`datasets/v2/` general dataset prefix, with bucket-context-bound KMS key
generation; existing `results/v1` and registry facts retain their own paths.
Configure the route, network admission, role boundary, pinned image, and restart
readback during rollout; local contract tests do not establish live acceptance.
The deployed health verifier's destination inventory must recognize this admitted
path before live qualification; offline policy assertions are not connectivity evidence.

Repository deployment collection is an explicit, default-off Product feed mode
(`repository.deployments.v1`) for a selected GitHub or GitLab source. Its scheduled
refresh reads bounded deployment pages and GitHub status or GitLab detail pages
through the registered connection. Cursor checkpoints retain unfinished pages
across jobs; only a complete, sealed refresh can publish its observations. Gateway
selects its private `/internal/v1/deployments/publish` route through
`INSIGHTS_DEPLOYMENT_PUBLISH_URL`. The worker rechecks the current source grant
before admitting the native records and exposing received Events. Provider-reported
outcomes do not constitute target verification: absent or contradictory target
receipts remain gaps, and existing verified receipts remain separate evidence.
Enabling this feed or qualifying it against live sources is a later controlled rollout.

General dataset publication in the same worker is disabled unless protected
`INSIGHTS_DATASET_PUBLICATION_ENABLED=true` is set. Its private
`/internal/v2/datasets/publish` route accepts committed admission IDs, checks
the caller's current Product/Project/source grants, independently reads the
sealed records, then pins input checksums, revisions and a Parquet object in an
immutable manifest. The `datasets/v2/` pointer changes only after verification;
pending publications reconcile after restart. The owning rollout must include
the `datasets/v2/` S3 permissions in the worker's operator-approved permissions
boundary before enabling this route. It is not a managed Iceberg catalog or a
live Product view.

Callers may set `include_history=true` on the same protected publication request
to retain every admitted revision in a separately checksummed `history.parquet`
object alongside the compatible latest-only `evidence.parquet` view. The manifest
pins admission order, available profile/binding/schema/mapping/policy and attempt
provenance, and both object digests. History keeps original source event and
ingestion times, plus historical Product membership when known; missing
historical membership remains unknown rather than being inferred from today's
grant. The pointer records publication time separately, while aggregation time
stays unknown unless supplied by source evidence. This does not enable a live
history reader or change the default-off UTC scheduler.

Recovery authorizes the sources of the pending manifest's committed admissions,
not the admissions supplied by the request that happened to trigger recovery.
The catalog retains typed record identities and validates nested source references
and declared sources under the same tenant/Project boundary as upload admission.
Existing admission-v2 records do not require a per-record mapping version.
The manifest preserves any supplied mapping versions and reports `mapping_status`
as `recorded`, `partial`, or `not_recorded`; an empty version list does not assert
an invented mapping. Sealed input bytes, source revisions, schema declarations,
and policy revisions remain pinned even when the producer supplied no mapping version.

Daily slot admission is also disabled by default. Protected
`INSIGHTS_DATASET_SCHEDULE_ENABLED=true` and
`INSIGHTS_DATASET_SCHEDULE_SELECTION` select a tenant, Project, Product, one to
twenty distinct source connection IDs and matching existing grant IDs. An
authenticated human caller may tick `/internal/v2/datasets/slots/tick`; the worker checks current
sources, records a UTC slot and calls the existing human-authorized collection
job endpoint with a stable idempotency key. It never creates or renews grants.
Rotating grants cannot start another job for the same source set and slot.
Before admission, the ledger freezes the authenticated actor ID, cutoff, grants,
and profile revision, but never bearer credentials. Only that actor can replay
an uncertain admission, using the frozen request. A rejected replay remains
uncertain rather than being treated as proof that no job started. Later slots
reconcile it before admitting more work. Claims durably marked as unsent can be
conditionally abandoned after the UTC date changes; a `submitting` claim must
instead be replayed or reconciled. If current profile/grant checks prevent replay,
the source set stays held for operator reconciliation, not automatic resubmission
with a new identity. Legacy claims lacking the frozen request also stay held;
they cannot safely be assumed unsent.
There is no unattended trigger or live enablement in this delivery node; the
owning operator must separately authorize any operational schedule.

Emitter and worker installations start with one replica; distiller starts with
zero until its owning rollout enables it. Replica counts remain rollout-owned
after creation for all three services. Terraform ignores subsequent scaling
changes, so an unrelated stage apply cannot stop an enabled distiller. Release
evidence still requires a nonzero ready emitter/worker and the selected image.

The engine's health adapter verifies the complete namespace network-policy set,
including exact DNS and gateway selectors and ports. HTTPS egress must include
the regional S3 prefix list and the target VPC's private STS interface addresses;
GitHub destinations must fit GitHub's published API ranges. Registry HTTPS uses
the separate exact-address admission described above. The registered
verification identity needs read access to namespace network policies and EC2
`DescribePrefixLists`, `DescribeVpcEndpoints` and `DescribeNetworkInterfaces`.
When additional destinations are configured, verification reads the public
`https://api.github.com/meta` endpoint without credentials. Missing or unreadable
destination evidence, unexpected policies and broader grants block health
evidence rather than being accepted. These checks do not provision resources or
establish live network connectivity.
