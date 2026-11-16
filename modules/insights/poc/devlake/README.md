# Optional DevLake artifact finalization

## Offline isolation selector

Run `python3 modules/insights/poc/devlake/scripts/isolation_scenario.py --scenario test_isolation`
from the repository root. Its checked-in fixture pins the current schema manifest
and selects scoped cell-role, wrong-target and offline certificate checks plus the
mock-provider collection Terraform plans. The selector refuses changed pins or a
missing TLS tool; it never connects to PostgreSQL, S3 or a deployed workload.
Its JSON result explicitly marks actual SQL/storage denials and libpq TLS denials
as `not_run`. These local checks do not satisfy the deployed isolation scenario:
an authorized operator must separately use real scoped identities and a permitted
database/storage target before claiming effective isolation.

## Offline restart selector

Run `python3 modules/insights/poc/devlake/scripts/restart_scenario.py --scenario test_restart`
from the repository root. The fixture pins the optional-intent ledger and
artifact-finalizer source digests and exact local restart checks. It tests
identical retry, conflicting or lost ledger updates, abort/expiry fences and
interrupted **artifact** cleanup. Its result reports optional-resource cleanup
as `not_implemented` and state/key loss and live restart as `not_run`.
It performs no cloud cleanup and cannot prove removal or retained database
state; those require qualified optional-resource finalization and a permitted
live operator exercise.

## Offline IAM renewal selector

Run `python3 modules/insights/poc/devlake/scripts/iam_renewal_scenario.py --scenario test_iam_renewal`
from the repository root. Its fixture pins the receipt-reader and migration
client sources, exact unit tests, two physical connections and a controlled
16-minute interval. The checks verify fresh IAM tokens and verified TLS for
local mocked `psql` processes; they never connect to a database. The result
reports the worker database client as `not_implemented` and expired static-token
server rejection and live aged backend connections as `not_run`. Those checks
require an integrated worker and an authorized database target and operator;
this offline result is not deployed IAM-renewal acceptance.

## Offline optional-mode selector

Run `python3 modules/insights/poc/devlake/scripts/optional_mode_scenario.py --scenario test_optional_deployment_modes`
from the repository root. Its fixture pins absent, connector-only and full
flag selections; reviewed source and test revisions; and the artifact
finalizer's one-hour poll and two-hour deadline. Ten local checks exercise
invalid selections, ordinary deployment independence, registered retained
dependencies, terminal intent refusal and expiry/deadline handling for image
artifacts. No workload is drained or optional resource removed. The JSON result
marks worker draining and optional-resource cleanup as `not_implemented`,
gateway/broker admission as `not_integrated`, and retained shared data and live
transitions as unverified. An authorized runtime campaign is still required.

The POC publisher accepts only a pre-registered, exact image intent in a protected
DynamoDB ledger outside the removable cell. Neither pull requests nor ordinary
ADP deployments create this ledger, select a module, or publish images. The
scheduled and manually dispatched finalizer workflow records independent recent
probes. Publication and its checks refuse to proceed without both probes and a
matching digest, repository and pinned finalizer revision. A probe tests scoped
ECR read access and simulates the cleanup policy; it does **not** perform or
prove a live deletion. Artifact retirement and independently verified cleanup
receipts are separate work; do not treat a probe as live acceptance.

Before creating any POC-owned resource, an authorized operator must establish a
private, non-cell DynamoDB table with `pilot_id` as its sole string partition
key, active server-side encryption and point-in-time recovery. Its IAM policy
must allow only the chosen finalizer role to write pilot records and the chosen
publisher role to read them. The finalizer role additionally needs scoped ECR
read and image-deletion authority and IAM policy-simulation permission. Restrict
both GitHub environments to the default branch; allow the scheduled workflow to
run without a human approval wait, while preserving the separate manual path.
Provisioning these resources is an operator action, not a prerequisite for
running offline tests. Never commit the real registration or workflow bindings.

The operator configures `ADP_DEVLAKE_PILOT_ID`, `ADP_DEVLAKE_LEDGER_TABLE`,
`ADP_DEVLAKE_ACCOUNT`, `ADP_DEVLAKE_REGION`, `ADP_DEVLAKE_FINALIZE_ROLE`,
`ADP_DEVLAKE_PUBLISH_ROLE` and `ADP_DEVLAKE_FINALIZER_REVISION` in the protected
workflow environments. The finalizer checkout is pinned to that exact approved
commit so expiry cleanup can continue after the default branch advances. Configure
`ADP_DEVLAKE_CONNECTION_LABEL` with the selected publisher connection in
`adp-devlake-publisher` and with the selected finalizer connection (from
`ADP_DEVLAKE_FINALIZE_CONNECTION_LABEL`) in `adp-devlake-finalizer`. Set these
same environment variables for the private operator registration command.
Credentials must come from the selected `adp-cred` broker connection; ambient
AWS credentials are not used. The broker must return the exact account and role.

For example, the **private** registration JSON for one component has this
shape (replace all fictional values, revision, digest and future expiry after
building the pinned source; the pilot ID is `devlake-` plus the pinned revision):

```json
{
  "pilot_id": "devlake-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "account": "123456789012", "region": "us-east-1",
  "operator": "example-operator", "finalizer_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "expires_at": "2030-01-01T00:00:00Z", "poll_seconds": 3600,
  "deadline_seconds": 7200, "probes": {},
  "artifacts": {
    "api": {
      "repository_uri": "123456789012.dkr.ecr.us-east-1.amazonaws.com/devlake-poc/api",
      "digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "tag": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-api", "state": "registered"
    }
  }
}
```

From a private operator workstation checked out at the pinned revision, with
configured connection and ledger variables, run
`python3 modules/insights/poc/devlake/finalize.py --register /private/pilot.json`.
Registration is conditional: it refuses an existing pilot, forged probes, or
an ECR tag already present from a previous accepted publication.
The operator then dispatches `Insights POC artifact finalizer` manually and
verifies the hourly scheduled run on the default branch before selecting manual
publication. Check the ledger for both current probe records and the exact
resource intent. A new revision needs a newly registered pilot and both probes.
If either job, role, policy simulation, ledger protection, expiry or digest
check fails, no publication receipt is issued. Live registry readback and actual
cleanup authority still require the authorized deployment owner to verify them.

The same protected workflow accepts a manual `abort` or `failure` action by the
registered operator; its hourly schedule requests finalization on expiry, even
when delivery stopped. A manual `hold` names only a component already in the
ledger and requires a successful image readback before recording operator
approval. Terminal requests fence new publication checks. The worker acquires
an expiring per-image lease, tries each owned tag at most three times, and
records a private absence or retention receipt only after separate ECR
`batch-get-image` and `list-images` checks. A lost deletion response can be
reconciled on retry; a wrong digest, held image loss, authority loss or exhausted
attempts stays incomplete and requires operator investigation. A missed
polling or terminal-cleanup deadline is recorded and escalates to the registered
operator; a manual resume does not reset the attempt limit. If the protected
publisher job fails, a separate protected finalizer job requests failure
cleanup. The actor dispatching publication must be the registered operator;
otherwise that request is refused and the operator must resume it manually.
Old accepted
images with other tags and shared resources are never deletion targets. The
ledger retains the original request, attempt count and any remaining held
artifact cost; a completed receipt is not evidence of a live run unless its
record is independently checked under the authorized account and role.

Structured ECR `KmsError` or `ImageReferencedByManifestList` deletion responses
are recorded separately from transport errors and lost acknowledgements. A
failure receipt binds the registered image, attempt and time and is recorded
only if separate image and tag-inventory reads still find that exact image.
Provider diagnostic text is not persisted. A later successful attempt preserves
the failure history; the independent cleanup source rechecks absence and emits
a digest binding that history to the final receipt. Legacy generic errors and
attempt counts alone never establish a rejected deletion. This evidence covers
registered image-tag recovery only, not optional-resource recovery, registry
layer retention, held-resource costs or the remaining S08 evaluations. It does
not turn an incomplete cleanup criterion into a pass.

Optional-resource removal now seals each attempt's independent readback alongside
its existing ownership checkpoint. An error with the same resource still present
is distinct from an acknowledged deletion still pending, an unknown readback, or
a lost acknowledgement followed by verified absence. A later attempt observing
absence can establish recovery of that resource; it cannot establish a native
provider rejection code that was never observed. Restart validates ownership,
ordering and the sealed history before more effects. Independent cleanup readback
compares the private history with the protected receipt and carries its digest
through the pinned closure consumer. Legacy receipts retain unknown history.
This does not qualify the remaining S08 retention, cost or review obligations.

The protected finalizer workflows also record their execution identity with each
scheduled/manual probe and before each registered-artifact cleanup attempt.
The record separates the workflow dispatch commit from the checked-out finalizer
revision and keeps interrupted attempts unknown. The cleanup observer reads the
exact GitHub run attempt and named job, checks identity and timestamps, and
repeats the read to detect changes. Its execution summary measures provenance
coverage, not whether GitHub reported success or whether full S08 passed.
Legacy attempts without execution identity remain explicitly incomplete; no
current job is substituted for an old attempt. These records do not establish
optional-resource finalization, retained-cost acceptance or delegated rubric
review. Protected source readback needs the existing Actions read permission.

For an opt-in operating campaign, add a `campaign` object to the private artifact
registration with `campaign_id`, `source_revision` (the 40-character campaign
source SHA) and `launch_sha256` (SHA-256 of the exact private `launch.json`
bytes). The registered artifact expiry must equal that sealed launch expiry.
Set `ADP_DEVLAKE_CAMPAIGN_ID` and `ADP_DEVLAKE_CAMPAIGN_REVISION` as protected
finalizer environment variables and `ADP_DEVLAKE_STORE_CONFIG` as a protected
secret. Grant the finalizer workflow's separately selected checkpoint role
read access to the immutable campaign store; this handoff does not write it. The hourly finalizer reads
the sealed **initial** checkpoint, verifies launch/frozen/limit/manifest pins
and the registered campaign and expiry, then resumes the existing artifact
retirement; no final window, closure receipt, billing result or acceptance
verdict is required. Partial campaign configuration or changed pins refuse
before artifact effects. The finalizer source checkout and the campaign source
revision remain distinct. A bound registration refuses the legacy scheduled
route when the protected campaign selection is missing. Registrations without
the opt-in binding keep the existing independent artifact schedule. Closure and artifact runs have
separate workflow concurrency slots, while manual and scheduled artifact
operations share one slot. Optional-resource cleanup remains separately gated;
this handoff alone does not prove a fully cleaned environment.

## Shared CLI merge ordering

A POC PR that edits the shared CLI capability contract runs
`modules/insights/poc/devlake/scripts/verify-poc.sh` (or its `--preflight-only`
entry point in `DevLake POC / verify`) against the PR's checked head. It must
find independently reviewed Security PR #9132 merged into the **current** main,
with successful `L5 contract and module tests`, `Lint` and `Test` check runs
from GitHub Actions and no other failed or unfinished predecessor checks. The
PR head must contain that merge and current main, and the checked-out tree must
be the same candidate. Unchanged PRs do not need this cross-flow check. An
unmerged predecessor, stale branch, missing review, skipped required check or
inaccessible GitHub evidence refuses verification; no build or publication
rights are inferred. PR validation only reads GitHub; the required-check list
is pinned to this reviewed predecessor contract rather than guessed from
unreadable branch-protection settings.

## Optional collection infrastructure (S02)

`infra/` is an independent, default-off Terraform root. Its selected state key is
`<environment>/modules/insights/devlake/cells/<cell>/terraform.tfstate`; it does not own the
shared PostgreSQL instance, the shared Evidence Lake or connector infrastructure.
The connector config's `enabled` boolean selects
`FEATURE_DEVLAKE_CONNECTORS_ENABLED`; the collection config's
`connectors_enabled` and `enabled` booleans select that master flag and
`DEVLAKE_COLLECTION_ENABLED`, respectively. With neither private config nor
named environment flag supplied, both selections default off.
When those named environment flags are supplied, only explicit case-insensitive
`true` or `false` (or an empty off value) is accepted; they must agree with the
private JSON booleans. Invalid values and collection without connectors refuse
before credential or Terraform work, even if the collection config selects off.
The connector Pod receives its master flag; the dormant collection Pod receives
both effective flags from its own Terraform variables. Both existing Gateway
rollout paths now render protected mode settings (default off) and the private
discovery URL and consumer. The S02 source reads back the served Gateway
Deployment environment alongside optional workloads; it does not itself
grant tenant admission or register a service identity.
When selected, it requires the connector switch, a registered cell, an existing
RDS endpoint/resource ID, an operator-provided CA ConfigMap, an admitted workload
role boundary, the exact local schema-manifest digest and an immutable worker
image digest. Without those inputs it fails closed. This root creates the
cell-specific service account and network-isolated worker definition with **zero
replicas**: it neither migrates a schema nor starts collection. A migration receipt,
scoped SQL roles/permissions and gated runtime admission must be completed before
any worker is started. A rendered `verify-full` setting is not evidence of a
successful TLS handshake or a renewed IAM database connection.

Offline plan checks do not read the operator's target or create a database:

```bash
terraform -chdir=modules/insights/poc/devlake/infra init -backend=false
terraform -chdir=modules/insights/poc/devlake/infra test
```

The module-local `deploy.py` is a plan-first entry point. With no private
configuration, or an explicit JSON `enabled: false`, it exits without reading
credentials, initializing Terraform or creating resources. A selected plan or
apply requires a private operator configuration, checked account and exact
assumed deployment role, fresh IAM/`verify-full` SQL readback of the exact cell
and RDS resource ID, both checked S09 image receipts, registered finalizer
probes and independent registry digest readback. A saved plan must be reviewed
privately; apply requires its SHA-256 and matching pinned variables. Both
operations use the selected credential connection and a distinct collection
state key. No public document should contain the private configuration, plan,
image readbacks or actual target identity.

Before Terraform initializes, the installer conditionally records the exact
cell-owned IAM and Kubernetes names in the existing encrypted, backed-up S09
pilot ledger. It checks the saved intent by consistent readback and accepts a
retry only with the same image, schema, cell, resource names and state key.
Every cell has its own state key. The existing DB, CA ConfigMap and shared
state bucket are retained dependencies, not resources this module may delete.
Registration is not evidence that runtime cleanup authority is qualified;
resource creation remains gated on the independent finalizer work.

For the single reviewed S02 installation, set the protected Gateway parameters
`/adp/<environment>/gateway/feature-devlake-connectors` and
`/adp/<environment>/gateway/devlake-collection-enabled` to explicit `true` or
`false`. When enabled, set
`/adp/<environment>/gateway/connector-profile-discovery-url` to the selected
`http://connector-api.<namespace>.svc.cluster.local:8080/v1/profile-discovery`
address and `/adp/<environment>/gateway/connector-profile-discovery-consumer`
to the registered identity. Use the existing Gateway rollout and service
registration with `connector:profile:read`, verify tenant module admission,
then independently read back the served environment and registration. Preserve
unrelated settings; a healthy connector Pod alone is not Gateway proof.

After owned Profile setup returns each **server-created** Project ID, place
each cell's exact tenant, Product, Project, realm, worker and three distinct
database users in a private mode-0600 JSON configuration outside the checkout.
The selected configuration has exactly these keys: `account`, `region`, `role`,
`label`, `host`, `database`, `username`, `ca_path`, `registry_table`, `tenant_id`,
`product_id`, `project_id`, `cell_id`, `realm_id`, `realm_revision`,
`database_ref`, `role_ref`, `object_prefix`, `consumer`, `role_arn`, `audience`,
`migration_username`, `writer_username` and `reader_username`. Use IDs read
from the owned Product/Project setup and existing registrations, not guessed IDs.
For each selected Project, run `python3 modules/insights/poc/devlake/cell_registry.py
--config /private/cell.json --output /private/cell-receipt.json --wait-seconds 90`
from the pinned checkout with the selected `adp-cred` connection and database
authority. It waits only for that bound Project and realm (at most 90 seconds),
refuses foreign or competing registrations and independently reads back the
cell, worker and role memberships. A missing Project, timeout or changed
identity does not create an accepted receipt; reconcile existing ownership
before retrying. There is no new fixture acknowledgement service or API;
any fixture acknowledgement must be independently reconciled through existing
owned operations, not inferred from this CLI. `pg_roles.rolpassword` is masked even for passwordless roles, so
the checks use visible role flags and grants; only live IAM/TLS authentication
can establish server behavior. Pilot and closure keep missing service
registration, attributed restart and all-client renewal as not-run.

The protected infrastructure-source workflow uses the existing GitHub OIDC
credential action rather than assuming that ARC includes `adp-cred`. Before
dispatch, the coordinator supplies the approved source base role ARN in
`ADP_DEVLAKE_SOURCE_BASE_ROLE` and a private `ADP_DEVLAKE_SOURCE_ROLES` JSON
mapping each selected connection label to its exact target role ARN. The base
role must trust this protected workflow and be allowed to assume only those
selected roles; all target roles require their existing scoped grants. The
source verifies base account and role before reading, then verifies each
selected target identity and obtains a new bounded session per operation.
Missing labels, wrong roles and expired credentials refuse; there is no
ambient-credential fallback. The deployment `credential-process` used by
engine-approved chat jobs cannot be copied into this campaign workflow: it
requires engine correlation/source inputs and an `eks-namespace` target that
this separate observation dispatch does not provide. The private role grants,
target account and workflow binding remain coordinator-owned prerequisites.

Connector-only installation uses `deploy_connectors.py` with a private JSON
configuration outside the checkout containing `enabled`, `environment`,
`aws_account_id`, `aws_region`, `deployment_label`, `deployment_role`,
`api_receipt`, `api_role_boundary_arn` and `provider_egress_cidrs`. The
connector entry point checks the selected deployment role and the API receipt,
then registers its exact resource intent before planning. It needs neither a
database nor a worker receipt. Both installers accept `--config` and
`--plan-file` to make a private plan, or `--apply-reviewed-plan` and
`--expected-plan-sha256 <reviewed-digest>` to apply one. An operator must set
`ADP_DEVLAKE_INTENT_CONNECTION_LABEL` to the approved finalizer-role connection
for the protected ledger write; publication preflight still uses its separately
selected publisher connection. Missing finalizer write authority fails before
Terraform starts. These commands do not establish a deployed installation.

The current S09 finalizer can independently retire registered ECR tags but
cannot yet delete or verify IAM and Kubernetes resources owned by an optional
module. An apply therefore refuses with `optional_cleanup_required` before
Terraform initializes. For a registered optional intent, abort or scheduled
expiry persists the terminal request (fencing new admission), then refuses to
retire even its image or record completion until a qualified optional-resource
finalizer exists. This deliberately retains the image and reports an explicit
cleanup gap; registration alone is not cleanup proof. Turning a selection off
does not yet drain a running worker or authorize resource removal. The S03 job
entry point and S12 lease/generation revocation contract must be wired before
that disable path can be claimed safe.

The private collection configuration names three distinct, pre-registered
PostgreSQL users: `migration_username`, `writer_db_username` and
`reader_db_username`. The worker role gets only `rds-db:connect` for the selected
resource ID and writer username; no storage or database-password grant is
installed. In the migration transaction, the migration owner verifies the
cell database, IAM-only nonprivileged users, owned tables, generation guards
and matching schema receipt before granting writer DML and reader SELECT on
only the pinned tables. Reader/exporter workload IAM deployment remains a
separate integration step; these local checks are not evidence of live grants.

Current POC database-client inventory: the migration transaction and schema
receipt reader each start a new `psql` process and request a fresh IAM token
immediately beforehand. The packaged collector accepts a gateway-admitted job
and uses renewable IAM writer/reader pools; see the
[worker contract](../../../../docs/engineering-insights/devlake-poc/collector-worker.md).
The collection Deployment still has zero replicas. No exporter or Grafana database client is installed by
these optional roots. A controlled-clock fixture checks distinct tokens on
new receipt-reader connections more than fifteen minutes apart, but cannot
prove a running worker or exporter renews credentials or a real database
rejects an expired static token. Those integrations and live checks remain
open; do not configure a static password or token as their fallback.

The current schema-v2 manifest inventories migration-owned staging tables and
generation guards. Collection requires an exact receipt for the registered
cell/resource and current image manifest. Local PostgreSQL contract tests verify
DML-only writes and immutable sealing, not deployed privileges or source access.
S01 target authorization remains a prerequisite for live work. A zero-replica Pod
definition is not a running collector.

## Local collection scenario selectors (S03)

The mapped `test_backfill` and `test_incremental_replay` selectors run named Go
collection contracts from a pinned packaged worker, then named SQL contracts on
a disposable PostgreSQL fixture. Set `DEVLAKE_S03_BACKEND` to the packaged
backend, `DEVLAKE_S03_GO_BINARY` to Go from its source lock,
`DEVLAKE_S03_CUSTOMIZATION` to the packaged customization commit,
`DEVLAKE_S03_POSTGRES_DSN` to an isolated administrator DSN, and
`DEVLAKE_S03_DISPOSABLE_DB_ACK=disposable-fixture` only after authorizing fixture
creation and cleanup. Partial configuration, changed packaged test bytes,
failed or skipped SQL, and a zero-exit Go run without the named test all refuse
success. Without configuration, the local selectors skip. The S03 and S04 Go
selectors verify named passing test events; neither package's local fixture is
an independently observed deployed collection or pilot acceptance result.

## Scoped observation export (S04)

New source-batch manifests include `SourceBindings`, a snapshot of each source's
binding ID, generation and revision. Sealing checks that snapshot against current
collection authority, and the manifest digest protects it on readback. Export
uses the sealed snapshot for historical provenance while checking current export
grants separately. Rotating a binding therefore does not rewrite an observation.
Legacy manifests without a binding snapshot remain readable for collection, but
observation export rejects them rather than inventing historical provenance.

Authorized page limits cover the complete JSON response, including policy
descriptors. A smaller fitting prefix retains manifest order and a cursor for the
last returned item. A verified empty batch completes with empty items and policies;
it still requires source coverage, binding snapshots and current export authority.
These source-side contracts do not provide durable Insights admission or replay
checkpoints.

## Offline evidence-chain selector (S05)

`evidence_chain.py` prepares exact v2 Story, criterion and test snapshots, then
projects one Story/criterion/run through `read_evidence_chain`. Its reader callback
must supply captures from a currently authorized admission/read path. The required
keyword argument `resolve_reference` must be that reader's trusted policy resolver,
not a function or label supplied by the evidence producer. It rechecks every record,
snapshot, tested artifact and dev receipt dependency for the current reader. The
report includes those resolved dependencies and refuses shared output for private
dependencies; unresolved policies and mixed realms are rejected for either audience.
The offline fixtures use synthetic callbacks instead. Captures and a matching supplied dev
receipt are **not** deployed or independently read-back evidence. Missing selected
results stay visible, unknown selection stays unknown, and unknown requirement
bindings retain their attempts with an explicit gap instead of confirmed delivery
links. Actual artifact or code mismatches still fail. A recorded assessment
applies only to its exact criterion revision. The module does not publish a query
service, infer acceptance from a passing test, or grant private evidence to a
shared reader.

After installing `modules/insights/schemas/requirements.txt` into a local Python
environment, run the bounded offline tests from the repository root with:

```bash
PYTHONPATH=modules/insights/schemas:. python3 -m unittest modules.insights.tests.devlake_poc.test_s05
```

The existing S04 export is source-side only. Durable Insights admission, authorized
readback, controlled CI and dev receipts, and a named assessor are still required
before a live S05 evidence chain can be evaluated.

The protected native-source workflow does not expose S05 capture or policy
readback until shared durable admission and its authorized reader exist. The
original three S05 criteria remain required and cannot earn a live pass from
an offline chain or a caller-supplied report. See the
[bounded code recovery](../../../../doc/engineering-insights/devlake-poc/recovery-20261111.md).

For a GitHub-backed controlled Story, `map_github_requirement_revision` takes
source-owned, immutable issue JSON bytes, an exact snapshot reference and an
explicit event identity. It maps the named criterion from that revision's
validation table, rejecting absent or ambiguous rows. It does not fetch the
source, reconstruct older edits, or establish that GitHub is the S01-selected
tracker; that source binding and independently retained snapshots remain required.

`map_native_ci_run` takes a bounded source-owned run snapshot, the exact
selection-manifest bytes and individual attempt receipts. It emits v2 test
catalog, selected-instance and attempt records through the same pre-admission
policy resolver. A completed run without per-test receipts does not create
passing test results; missing selection or requirements evidence keeps
completeness unknown. Selection snapshot bytes and immutable references are checked
even when the manifest has no instances. Each selected native `test` must carry
its own retained revision provenance (`source_event_id`, `event_time`, `ingested_at`)
alongside its ID, revision and definition fields. Reuse that provenance across CI
reruns; the current run event belongs only to the run, selected instances and results,
so identical definition revisions produce identical normalized record bytes.
Real CI source authority, independently retained receipt
versions and the S04 durable sink are still required for live acceptance.

## Independent registry manifest observation (S09)

The protected infrastructure source's `publication` phase requires the protected
`ADP_DEVLAKE_PUBLICATION_SOURCE_REVISION` variable to match the requested commit
and checks that commit belongs to the current default-branch history before
checking it out. It then uses a separately selected observer role to read
immutable ECR repository metadata and both image manifests. The protected
publisher-role selection must match the private source configuration. The protected publisher job uploads
its receipt only after the checked image publication succeeds. For the protected
`publication` phase, the private source configuration must provide
`publisher_artifacts.api` and `publisher_artifacts.worker`, each with a decimal
`artifact_id` and pinned `sha256` of that publisher receipt. The observer reads
both artifacts through GitHub Actions with read-only access, verifies their
publisher workflow, job, revision and run attempt, then checks that the receipts
match the separately read ECR manifests and immutable repository metadata.
The protected source also requires `inspect_content: true`: using the selected
observer role's ECR layer-download permission, it retrieves bounded image config
and layer blobs from regional HTTPS S3 URLs, verifies their digests and inspects
the reconstructed OCI layout against the pinned source lock, schema and component
recipe. A missing permission, blob or supported regional S3 URL refuses rather
than falling back to manifest-only proof. The private artifact has scope
`independent-ecr-oci-content-inspection` and records publisher job references.
Direct manifest-only contract probes remain available for offline testing; they
cannot enter the protected publication phase. The protected publication artifact carries the pinned S09-AC-02 criterion ID and
scenario reference. When separately approved and read back by the campaign's
source reader, the pilot and closure criterion consumer accepts `pass` only with
independent OCI inspection, publisher receipts, and matched pre-publication and
post-publication finalizer-ledger readbacks. Without that proof, the producer
reports `not-run`; a repinned forged `pass` is rejected. These checks do not
attest the publisher's actual IAM session or the later S02 runtime cleanup.
A controlled fixture pass is not a protected-runner execution or live acceptance.

## Work-and-cost publication scope (S06)

The optional protected criterion mode accepts S06-AC-01/02/03 and
S13-AC-01/02/03. For S06, the private selection names an
authorized immutable S3 publication, the selected dataset and (where
needed) historical dataset, and the gateway and CLI sessions used for separate
reads. The source returns snapshot, quality and pointer bytes, **not** a pass
claim or a ready-made API/CLI projection. For S13, private stage selections
identify the current source-policy conditions; the producer performs new API
and CLI requests for the authorized, refused and restored states. An unavailable
publication reader, CLI session or policy fixture prevents a protected receipt
from being produced. The controlled transport tests do not establish that these
private selections or live grant transitions have been provisioned.

`dataset.py` selects one logical work/charge revision at the requested cutoff.
Because superseded revisions are not retained in that candidate, the snapshot
records `selection_as_of`, bound to its qualified policy by the snapshot digest.
The API accepts only that instant for such a snapshot (equivalent timezone
offsets are accepted). Other cutoffs return HTTP 409 `projection_incomplete`,
not complete zero totals. Reading an older cutoff requires a snapshot built for
that cutoff; this publisher does not add automatic historical lookup. Legacy
snapshots without this selection marker keep the existing historical reader behavior.

`results_publisher.py` conditionally creates
`results/v1/{tenant_id}/{project_id}/datasets/{dataset_version}/manifest.json`
to bind each version permanently to its snapshot, policy and quality digests.
Publication and pending recovery verify this binding even after the current
pointer has moved to another version. Exact replay is allowed; changed content
under an existing version is rejected without moving the pointer. A version
reserved before an interruption must be retried with identical inputs. These
objects use the existing qualified result prefix; this code grants no storage
permissions or deployment authority.

## S07 offline operating ledger

`campaign.py` evaluates **supplied** observations; it does not collect from a
provider, query the served route, grant access, or prove live acceptance. Keep
input, checkpoint and full report files in a private operator-owned directory
outside the repository. Each input must be independently recorded and reviewed:

- `--frozen`: JSON containing a `sample_revision` and exactly 20 `updates` with
  distinct `update_id`, `provider`, `revision` and native `source_at` (timezone-aware
  ISO-8601). The two-provider sample and native event times must be frozen before
  measurement. Do not change it mid-run.
- `--batch`: JSON containing a distinct `batch_id` and `reads` with matching
  `update_id`, `revision`, `authorized: true`, `read_at`, `observer` and a private
  `evidence_ref` for each independently observed first authorized served read.
  Optional `measurements` include `query_seconds`, `jobs` (per-job `vcpu` and
  `memory_mib`), `storage_gib_per_cell`, and cumulative `cost_usd` with
  `estimate`, `billed` and `basis`. Missing measurements prevent a pass, but do
  not hide a known violation of an approved limit: for example, a measured
  storage breach fails bounds even while job usage and billing remain unavailable.
  Unapproved limits and costs without a basis cannot establish a verdict.
  The independent sealed-cell readback also records cumulative `sealed_payload_bytes`
  and `sealed_batch_count`. These are logical payload bytes, not physical per-cell
  storage, Kubernetes resource usage, or a billing receipt; they cannot qualify
  operating bounds or complete the missing producer inventory. An optional pinned
  `storage` selection uses the same independent cell database reader to record
  `pg_database_size` before fixture effects in the immutable source inventory and
  after each job in the durable window batch. Its nonnegative delta is passed as
  `storage_gib_per_cell` to operating bounds only for a matching dedicated cell
  database and current schema receipt. The coordinator must bind the selected
  reader host, database, cell, resource ID, account, region, role, username, CA
  path and credential label to the same collection database for all windows.
  A pinned `workload` selection for that Product job records durable, individual
  PodMetrics samples from the selected worker. Samples do not establish peak or
  whole-attempt usage and never become `jobs` operating-bound measurements.
  Qualified whole-attempt CPU usage and billed cost remain missing producers;
  storage deltas and sampled points alone never open preflight or live acceptance.
  A selected `billing` source may independently read Cost Explorer daily
  `UnblendedCost` through the configured connection and exact account/role. It
  checks the user-defined `adp-campaign` cost-allocation tag with
  `ce:ListCostAllocationTags` under the same role; an inactive tag or a tag last
  updated after the window began refuses the cost read. The role also needs
  `ce:GetCostAndUsage` for non-estimated, complete USD days. The source receipt
  pins the UTC billing period, currency, selected connection and revision, and
  records the tagged daily actual amount; it does not establish that every
  charged resource carried the tag. Daily, account-tagged charges include
  time outside the operating window and may omit untagged or shared resources;
  they do not establish a fully attributed campaign bill or a window estimate.
  New receipts retain each finalized UTC day's amount. The operating criterion
  independently reads the sealed cumulative receipt and checks its campaign,
  revision, final-checkpoint digest, source selection and stable readback. Only
  whole UTC days contained within the operating window contribute to
  `billed_lower_bound_usd`; partial edge days are excluded rather than prorated.
  This lower bound is compared with the approved budget using decimal precision,
  once for the campaign, not once per window. A known breach remains a failure
  even when other costs are missing. A lower bound within budget cannot earn a
  pass, and legacy receipts without daily amounts cannot supply this bound.
  The sealed batch and restored checkpoint therefore keep `cost_usd.estimate`
  and `cost_usd.billed` unavailable, and `operating_bounds` cannot pass on this
  receipt alone. Only an unfinished UTC day or a well-shaped provider day
  explicitly marked estimated remains pending; identity, currency, malformed
  provider responses and selection mismatches refuse reconciliation.
  The daily period must have ended in UTC before the read; an unfinished day
  cannot be called actual even if a transport claims `Estimated: false`. Most
  four-hour windows therefore cannot acquire finalized daily billing within
  their 20-minute batch deadline. Timed batches seal a pinned pending marker
  and unavailable `cost_usd` without waiting for billing. The protected
  `billing-reconciliation` phase rereads the final sealed 48-hour chain on a
  fresh runner, then queries one UTC period after its days are final. Only
  an unfinished or explicitly estimated day is pending. The existing hourly
  finalizer schedule invokes a separate protected due-read using the selected
  campaign source configuration and its original checkout revision. Before
  window 11 seals it reports `not-ready`; after sealing it retries pending
  billing and verifies any durable receipt through another final-chain readback.
  This read-only reconciliation can first obtain and seal finalized charges after
  campaign expiry, using the selected billing reader's current authority. It
  cannot resume expired collection or change the accepted billing interval.
  An accepted account-attribution policy may select the entire accepted forecast
  interval, including setup through expiry, instead of only the 48-hour soak.
  The daily read remains bounded to 16 days. A replay audits the sealed receipt
  without another billing read or write, and changed receipts still refuse.
  The independent scheduled cleanup probe remains runnable. Neither
  `not-ready`, `pending` nor a tagged daily receipt is an acceptance outcome.
  The immutable receipt anchors to the final chain and is checked against
  operating bounds without summing overlapping four-hour windows. A known
  resource-limit failure remains `fail` through reconciliation and read-only
  replay, including after expiry; it is not rejected as unavailable source data.
  It does not provide an accepted estimate or fully attributed bill, so
  incomplete billing cannot produce a passing qualification.
- `--approved-limits`: JSON with `limits` matching the accepted S01 numeric
  contract and `approved: true` only after actual owner approval. Checked-in S01
  limits alone are **proposed**, not approved operating ceilings.

For each bounded observation window, supply the next private batch and reuse the
same checkpoint/report locations:

```sh
python3 modules/insights/poc/devlake/campaign.py \
  --frozen /private/operator/frozen.json --batch /private/operator/window.json \
  --approved-limits /private/operator/approved-limits.json \
  --checkpoint /private/operator/checkpoint.json --report /private/operator/report.json
```

Cross-runner window jobs use `checkpoint_store.py` rather than assuming a prior
runner's local directory survives. The coordinator must provide a private S3
bucket, same-account KMS key and narrowly scoped runner identity, plus a
mode-0600 JSON store configuration containing `bucket`, `prefix`,
`bucket_owner` and `kms_key_id`. `publish-initial` uploads only the admitted
launch, frozen sample, limits and manifest. Each independent observation
producer must publish a batch against the matching predecessor
snapshot before the window deadline. Publication checks the complete sealed
ancestor chain, batch schema and requested window before writing; it does not
establish that the supplied observations came from an independent reader. No
producer is implied by this storage adapter. The protected window workflow now
calls `operating_batch_source.py` before `run-window`. Its private mode-0600
`ADP_DEVLAKE_BATCH_SOURCE_CONFIG` contains the selected `campaign_id`,
`source_revision`, and `windows` keyed by `window-00` through `window-11`;
each selected entry has `collection` and `profile` inputs for the existing
independent collection-result and provider/Profile readers. An optional `served`
entry selects an authenticated Insights results URL with an exact Project,
Product, dataset version and `as_of` time. Its `bindings` map frozen update IDs
to the complete `result_ref` stored with each update **before** the sample was
frozen. The reader accepts only matching normalized context references from two
identical authorized responses; it records its own first observed read time,
request durations and response digest, not a supplied timestamp or latency.
A paginated or changed snapshot cannot claim a read. During each four-hour
window, the source checks the authorized result at most 60 seconds apart and
writes through the pinned HTTPS Insights results route, including its public
`/api` mount when configured, without accepting other path prefixes. It
writes the earliest matched read for each frozen update into an immutable,
KMS-protected private receipt bound to the selected source, frozen sample and
checkpoint predecessor. A restarted runner reuses those receipts instead of
shifting first-read timestamps to its restart time. Only the authenticated
API's exact `projection_pending` response retries; denied or changed results
still refuse, and a projection pending at the boundary cannot publish a batch.
All readers must agree on
Product, Project, tenant and revision. At the selected window boundary it reads
the Product job against the separate sealed-cell reader, checks its committed
completion timestamp falls within the selected campaign window, and checks the
provider/Profile readbacks before publishing one immutable batch. The Product
finish transition supplies that timestamp; the observer checks it again after
reading the sealed batch, and a fresh runner restores the original observation.
An optional selected workload must match the Product job and provide a complete
worker selection and bounded sample count before inventory publication. During
the window the collector seals admission before Job creation, independently
checks the Pod and native Product attempt, and records each observed metrics
sample privately. An absent PodMetrics response or an initial interval too
short to cover the running attempt retries with a five-second poll; other
provider, identity and malformed-data failures stop immediately. Missing
samples at the boundary refuse the batch. Short-lived jobs can still escape
sampling; no sample proves a whole-job peak or billed runtime. A sealed batch
is replayed without repeating
the external reads. Missing configuration, changed pins, denied reads or a
missed deadline stop publication. Without a selected served source it leaves
`reads` empty; even with one it cannot infer reads preceding its first authorized
poll or recover a read that was never durably acknowledged.
Its observed HTTP durations include network time and do not replace an
independent job-resource, storage or billed-cost oracle. It records
these gaps instead of claiming full acceptance. Protected startup preflight
refuses the entire campaign before fixture effects while those producers are
missing, including when only a supplied `served` receipt claims success. This
partial producer can be exercised offline but must not start a timed pilot.
`operating_batch_source.py --preflight` is a standalone, read-only readiness
check: it validates required source selections and the revision-pinned original
41-pilot/44-closure producer inventory. It emits `campaign-source-readiness`
JSON with missing source names and criterion IDs, and exits nonzero when either
is incomplete. A null criterion list means source configuration was incomplete
and the pinned criterion inventory was not examined. A complete inventory returns
`ready` and exits without creating a store, publishing a checkpoint or entering a
window; combining preflight with an effect action is rejected.

Readiness is not a passing criterion or an authorization grant. The later native
authority, accepted-definition, frozen-sample and independent-observation checks
still apply. The current inventory remains incomplete, so real campaigns remain
refused. Controlled complete-inventory fixtures test the success branch; they do
not establish that the missing production producers exist or qualify live results.
An optional workload `resource_history` selection now reads raw cAdvisor range
vectors through a selected HTTPS Prometheus `/api/v1/query` endpoint. The private
selection contains `url`, `allowed_hosts`, a bearer `authorization` and an exact
`cluster` label. It does not deploy monitoring or infer a source from ambient
credentials. The already accepted readiness record
`approved_limits_retention_rubric_and_evidence_refs` must bind
`details.worker_resource_policy` with schema `worker-resource-policy/1`, the
selection's `source_sha256` (excluding authorization), CPU statistic
`maximum-adjacent-sample-rate`, memory statistic `lifetime-high-water-bytes`, and
`maximum_sample_gap_seconds` greater than zero and at most one. The existing
native accepted-definition reader verifies this record; runner configuration
alone cannot grant acceptance.

The reader matches the namespace, Pod UID, runtime container ID and cluster to
independent termination readback. CPU counters, memory high-water marks, native
start times and native last-seen times must describe the same bounded sample
population, with no gaps beyond the accepted interval, resets or missing terminal
coverage. A late scrape of stale statistics is insufficient. The reader refuses
history more than five hours after container start, more than 20,000 points per
series, oversized responses or an oversized private receipt. Immutable
`worker-history-NN` receipts bind the raw observations to the campaign, revision,
window, predecessor and accepted policy. Lost write acknowledgements reconcile
through readback; an empty runner can replay sealed history without requerying
monitoring or loading the original acceptance files.

This remains **partial evidence**: `maximum_sampled_vcpu` is the largest rate
between native samples, not an instantaneous whole-job peak. After verifying
lifetime coverage, the kernel memory high-water mark is carried into
`measurements.jobs` as `memory_mib`, with `vcpu: null` to preserve the unknown
CPU peak. New histories also carry `vcpu_peak_lower_bound`, projected into each
job as `vcpu_lower_bound`: an interval average above the ceiling proves that the
peak exceeded it, although an average below the ceiling cannot prove a peak
pass. This bound uses exact decimal counters and native timestamps, with the
reported number rounded down when necessary; floating-point timestamp error
cannot turn an at-ceiling measurement into a breach. Bounds consume the memory
peak and CPU lower bound even when other measurements or billing are unavailable.
A missing CPU peak without an independently verified upper bound still prevents
a bounds pass; it is neither zero nor the sampled CPU maximum. Replay compares
the measurements against sealed raw
history and rejects omitted or changed bounds, duplicate jobs or a claimed
CPU peak. New histories pin `worker-resource-history/2`; older unversioned
history-only and memory-only batches remain replayable without changing their
sealed bytes or inventing measurements they did not contain.
An optional `cpu_capacity` selection within each workload provides `account`,
`role`, `label` and `region` for an existing EC2 read-only observer. It must match
the worker account and region. The source reads the exact terminated Pod's Node
through the selected Kubernetes provider, verifies the Node's EC2 provider ID,
then reads that instance and its native instance-type CPU capacity. The instance
must still be running and its latest launch must precede the container's start;
the Pod, Node and instance identities must remain stable across readback. This
rejects a stopped/restarted or resized instance as evidence for the old lifetime.
No Kubernetes CPU limit or sampled rate is used as a hardware bound.

The raw observations remain in private, immutable `worker-history-NN` snapshots.
Their sanitized `cpu_capacity` measurement contains the native maximum and
identity digests, not an actual peak. The existing operating source independently
reconstructs it during read-only replay and includes it in the pinned criterion
receipt. The CPU ceiling is proven only when this hardware maximum is at or below
the approved ceiling. A larger host is inconclusive, not a demonstrated breach;
an observed lower bound above the ceiling still proves failure. Legacy histories
remain incomplete for CPU without being rewritten. This path currently supports
ordinary EC2 availability zones, not Fargate, non-EC2 Nodes or local zones. The
observer needs existing Node/Pod read access and scoped EC2 describe access; no
permissions or resources are provisioned by this change.

Attributable actual billing, the remaining criterion chains and full closure
qualification are still unresolved. A verified CPU bound does not admit the
campaign or promote incomplete billing to a pass. Controlled
coverage, refusal and fresh-process replay tests run with
`python -m unittest modules.insights.tests.devlake_poc.test_worker_resource_source modules.insights.tests.devlake_poc.test_worker_cpu_source -q`
using the repository's Python 3.12 test dependencies. No live monitoring source
has been verified by these tests.

After all producers pass preflight, startup pins a private, immutable digest of
the twelve selected source configurations before fixture effects. Authentication
headers are excluded so credentials can rotate. Every window runner verifies
that full inventory before reading a source or replaying a batch; a changed
later-window selector cannot be silently accepted by an earlier runner. This
pinning is tested offline and does not bypass the current startup refusal.
`run-window` validates the entire sealed predecessor chain before recording or
replaying a window. It restores the
predecessor and its separately published batch into an empty private directory,
records the actual window,
and publishes its new checkpoint and report without overwriting a conflicting
snapshot. On a fresh-runner retry, an already sealed requested window is restored
and checked against its predecessor and published batch without re-running the
observation, even after the original batch deadline. Missing or unsealed late
evidence still fails. The protected workflow assumes the coordinator-selected
checkpoint role for that account; its session must allow the full five-hour
window job.
`restore-final` requires the twelfth sealed snapshot and checks the complete
initial, batch and window chain against its final contents before restoring.
Changed bytes, missing predecessors and inconsistent batches refuse.
Missing, foreign, corrupt or stale snapshots fail closed. This controlled
offline restore does not establish independent live criteria or a closure verdict.
After the protected final restore and 48-hour offline qualification, the runner
re-evaluates the restored checkpoint into a private mode-0600 evidence index
before running the criterion verifier. It then publishes an immutable,
KMS-protected copy bound to the verified final checkpoint. A separate runner
must restore the full chain before `verify-final-index` can re-evaluate the
stored index. Neither the index nor its private references are uploaded as
public artifacts or treated as a live closure verdict; a protected completion
host and independent criterion oracles remain necessary.
The closure finalizer uses its protected `ADP_DEVLAKE_CAMPAIGN_REVISION` setting
to restore and verify that original pilot checkpoint, not the later native
`adp_source_revision` selected after the S08 merge. Before publishing an
incomplete private receipt it compares the approved private launch manifest
with the sealed pilot manifest, matches pilot and S08 predecessor revisions
separately to the native closure dispatch, and refuses missing or changed pins.
The coordinator must bind the pilot revision, campaign ID and readable private
launch manifest on each fresh runner; a missing setting is not inferred from
the later report merge. No closure summary or completion is implied by this
readback.
Read-only final restore can verify an expired campaign after billing arrives;
this exception never admits an initial restore or another timed window after
the originally approved authority expires.

The checkpoint and report are private mode-0600 files. Exact batch retries are
idempotent; changed samples, limits, conflicting retries and duplicate reads
are rejected. The command prints only offline status and batch count, not private
identifiers. Preserve the private evidence references and independent source/read
receipts separately: self-supplied JSON and passing local tests cannot establish
live freshness, cost, tenant isolation or recovery.

To include AC-02 recovery in that same private campaign, freeze a nonempty
`required_db_clients` list in `--frozen` containing **every** deployed DB client.
Each `--batch` can carry a `recovery` map with distinct case keys `b1`,
`source_outage`, `revocation`, `db_clients`, `modes`, `profile` and
`finalization`. A case is a record with `attempt_id`, `observer`, private
`evidence_ref` and `data` matching the recovery verifier's observations.
For finalization, each `failed`, `aborted` and `expired` attempt also needs its
own `attempt_id` and private `evidence_ref`. Cases can arrive in separate
windows, but a conflicting attempt for an already recorded case is refused.
The report retains case statuses and receipt references. If client inventory
is not frozen, recovery is explicitly `not_run`; if it is frozen but any
required observation is missing, recovery is `unavailable` rather than passed.
This is an offline check of supplied receipts, not evidence of actual faults,
read denials, IAM renewal or finalizer execution.

For AC-03, pin `upgrade` in the frozen manifest with baseline and candidate
upstream revisions and image digests, plus schema-manifest, requirements and
connector-contract SHA-256 digests. The candidate upstream and image must differ.
Submit one `upgrade` receipt in a batch with `attempt_id`, `observer`, private
`evidence_ref` and `data`. The data records matching revision `pins`, per-patch
`patch_id`, reuse/rebase/conflict status, measured `effort_minutes` and conflict
resolution. It also includes `negative_admission` cases for missing/incompatible
schema, missing guard and incompatible connector, all with independent
`migration_required` readbacks before provider calls or writes. Record migrator
receipt and first/new-scope DML, worker CREATE/ALTER/DROP denials, and a rollback
receipt with the restored prior image, Profile/retained-evidence/shared-state
comparisons and a private `evidence_ref`. Absent proof remains `unavailable`.
A local receipt report cannot prove that an upstream image was actually deployed,
that migration-role permissions were effective, or that rollback was exercised.

For AC-04, freeze an `isolation` object containing `collision_id`, policy
`descriptor_sha256` and at least four `scopes`. Each scope binds a distinct
`scope_key`, `cell_id`, `tenant_id`, `project_id`, `realm_id`,
`source_connection_id` and shared/private `visibility`. Include two tenants,
two same-tenant Projects, and a shared/private pair in one Project. Supply
one private `isolation` receipt with `attempt_id`, `observer`, `evidence_ref`
and `data` recording six-field routed identities, concurrent collection,
forged/foreign/private/stale-policy negatives, current policy graph and a
fixed revocation barrier. Record denied DB/S3/KMS workload-role probes and
independently read shared response bytes as base64 plus status, pointer,
coverage and freshness before and after rejected private publication. A
missing storage denial remains unavailable; a foreign write, leaked byte or
changed shared view fails the report. None of these supplied observations
proves actual identity, storage denial or policy enforcement without a
separate authorized live run using real workload roles and storage oracles.

## S07 bounded freshness windows

`resume_campaign.py` is the **offline SCN-01 selector**. Its opt-in Actions
wrapper has twelve sequential, four-hour measurement jobs (each capped at 300
minutes) and a short read-back job. Each job receives a fresh workflow identity
and consumes one `window-00.json` through `window-11.json` from the **same**
operator-owned private directory; a missing predecessor, batch or update blocks
the result. It never invents a native event or provisions a validation target.
Before a live dispatch, the verification owner must qualify an existing runner
pool with a persistent mode-0700 shared private mount, the protected
`adp-devlake-campaign` environment and its `ADP_DEVLAKE_CAMPAIGN_ROOT` secret.
These resources and their permissions have **not** been verified or created by
this code. Configure them privately; never put their values in the repository.

A separate `devlake-poc-provider-profile.yml` source workflow can measure the
existing GitHub and Jira provider objects and the served Product Profile and
source bindings without creating resources. Its protected environment secret
`ADP_DEVLAKE_PROBE_CONFIG` must point to an absolute, owner-owned mode-0600
JSON file on that runner. The file supplies `source_revision`, `allowed_hosts`
(an explicit list of approved HTTPS hostnames), `providers.github` (`url`,
`native_id`, numeric owner-ID `namespace`, `owner_login` and a protected
`authorization` header), and `providers.jira` (`connection_id`, `native_id`,
site-ID `namespace`, `project_id` and `project_key`). The campaign entry point
refuses Jira `url` and `authorization`; its Jira board observation uses the
selected Product-shared connection, never a personal OAuth token or direct
Jira REST credential. The `gateway` supplies `profile_url`, `bindings_url`,
an independently authorized Product observer's bearer `authorization`,
`tenant_id`, `product_id` and `project_id`. The dispatch input `launch_manifest` points to
the private mode-0600 manifest with the same selected source revision,
run and attempt, definition revision and component digests. Before contacting
providers, the source job rejects missing campaign pins or a changed selected
revision. It includes those pins in the measurement envelope so a later consumer
can reject a foreign run or replayed attempt; this alone is not a Profile
criterion pass. The source job checks each upstream identity, the selected
connection and binding generation, and the Profile's tenant, namespace, native-derived revision and
provenance against independent provider readbacks. It uploads campaign pins,
measurement digests and an observation timestamp; missing
approved configuration, an endpoint, a required source or a matching binding fails the job.
The Profile bindings reader follows at most 500 scoped bindings in 50-item
pages, rejects malformed cursors and repeated IDs, and rereads every page
before emitting a digest of the complete inventory. A larger or changing
inventory refuses readback rather than selecting two bindings from a partial
page. Its `observation.json` is an intermediate source measurement, **not** a
criterion pass receipt or live pilot acceptance. Its private native-source configuration
must set `gateway.window_started_at` and `gateway.window_ended_at` to the
manifest's `launch.planned_start_at` and `launch.workflow_until` respectively.
The native read refuses missing or mismatched bounds and incomplete human-decision
or flow-action ledgers; it pages the flow execution inventory up to 1,000 rows,
refuses missing or duplicated rows and changing multi-page readback, and returns
measurements, not an unattended verdict. Larger inventories require an independently
bounded source; a partial page cannot be relabeled complete.
The native flow measurement separately digests the selected accepted plan
document and confirms the plan listing did not change during observation. This
is plan readback continuity, not approval of every mapped issue body: requirement
revision must remain distinct from the implementation source revision.
The native flow measurement also records a digest of the complete unresolved
action inventory across its selected flow. Missing or repeated action identities,
unknown action states and inconsistent resolution are refused. A failed action,
an action without a provider receipt, or an accepted workflow dispatch awaiting
correlated provider observation remains unresolved; the digest does not establish
that other services have no outstanding operations. Those sources and independent
provider correlation must be measured separately before claiming pilot closure.
For a generic `delivery_workflow_dispatch` action, the gateway's usage-read
projection exposes only `dispatch_correlation_sha256`, not the invocation ID or
action detail. The native source now requires private `gateway.provider_dispatch`
pins for `repository_id`, `source_revision`, `dispatch_revision`, `workflow`,
`branch`, `window_started_at` and `window_ended_at` whenever such actions exist.
The bounded GitHub workflow-run listing must match the digest, workflow,
repository, branch, revision and run attempt. A missing or incomplete listing,
ambiguous match or foreign run cannot prove dispatch; a queued or failed run
remains unresolved even with a matched dispatch. A completed successful run
only resolves this dispatch measurement, not runtime verification or a criterion
verdict. The selected source revision must match the campaign manifest.
The campaign manifest pins `acceptance_mapping_sha256` alongside the immutable
`source_revision`. The selected native accepted plan must opt in with matching
`acceptance_mapping` source revision and mapping digest under the original epic;
the binding changes the accepted plan hash and requires its normal decision or
amendment. The source verifies the original acceptance mapping from that revision
through GitHub; it refuses missing or altered bytes and does not infer acceptance
from a commit or a fabricated GitHub approval comment. It also reads each distinct
automatic scenario file from that same commit, checks the named top-level selector
exists and records only a digest of the selector inventory. Missing files,
unresolvable selectors and changed source bytes refuse the source read. This
static inventory cannot prove that a scenario ran or that its oracle is
independent of the system under test.
For every original issue in that mapping, the manifest and protected configuration
must agree on `issue_number` and `body_sha256`. The accepted native plan must
contain at least one node for each selected issue with matching repository identity
and `requirement_revision` equal to that body digest. Repeated stages for a selected
issue must agree; other issues need no pin from this source. Independent GitHub issue
readback checks the current body against the plan-bound revision twice; a missing
plan binding, changed body, or changed plan readback refuses the source. Neither
the manifest nor a human comment can approve a requirement on its own. The
measurement retains digests rather than issue bodies or author identities.
Full scenario producers must
still collect and validate each acceptance criterion before the pilot reader
can accept a summary. No source targets or credentials are supplied here.

Intermediate provider/Profile, native-readback and active infrastructure
measurements are retained through the existing private S3 CI-evidence action
under the runner's scoped identity, with seven-day retention. These diagnostic
objects do not supply GitHub artifact IDs for criterion or native pass receipts.
Only three runtime handoffs retain GitHub artifact transport: finalized
infrastructure `observation.json`, read by `source_reader.approved_reader` for
`delivery_cleanup`; pilot `summary.json`, read by the repository evaluator's
accepted `pilot.workflow` contract; and `delivery.json`, read by
`ReleaseProvider` under the accepted generic delivery contract. Their exact
names, run/attempt bindings, seven-day retention and authenticated readers remain
unchanged. Migrate these handoffs only together with their readers and contracts.

`devlake-poc-infrastructure-source.yml` has two separate protected dispatches:
`active` reads the selected IAM policy simulation, the live RDS schema receipt
through a fresh IAM token and verified TLS, and the versioned, published S3
snapshot, policy and quality lineage; `finalized` reads the protected finalizer
ledger and independently checks registered ECR image absence or approved holds.
The former uses `adp-devlake-campaign`; the latter uses the existing
`adp-devlake-finalizer` environment and its selected finalizer connection.
Each environment must privately provide `ADP_DEVLAKE_SOURCE_CONFIG` as a path
to an owner-owned mode-0600 JSON file. It includes `source_revision`; for
`active`, `database` names the scoped host, database, cell, resource ID,
username, CA path, region, account, exact role and broker label. `iam` names
the same account, region and resource ID plus the observer role, broker label,
worker role, allowed writer and forbidden username. `lineage` names the
selected account, exact role and broker label, region, bucket, tenant, project,
dataset version, and exact pointer/snapshot/policy/quality object version IDs.
The `finalized` configuration needs the source revision and the pre-existing
finalizer environment variables and connection; it refuses unqualified optional
resources. Neither policy simulation nor registered-image readback proves an
actual database denial, IAM renewal by all deployed clients, optional-resource
cleanup or complete pilot acceptance. The workflow uploads source measurements,
not criterion verdicts; absent sources or incorrect scope fail before upload.


The protected pilot qualification needs a separate, approved `delivery_cleanup`
source binding for the finalized infrastructure workflow (`observe` job,
`devlake-infrastructure-finalized-{run_id}-{run_attempt}` artifact). The private
campaign manifest must pin its actual artifact ID and SHA-256 under
`delivery_cleanup_receipt`. Dispatch the finalized source under its authorized
environment after finalization; a missing source, an incomplete ledger, optional
resources without qualified cleanup, or different registered-image readback
prevents the generic delivery receipt. The protected campaign environment also
requires `ADP_DEVLAKE_DELIVERY_TARGET`, a private JSON object with `account_id`,
`region`, `resource_kind` (`engineering-poc`), `resource_id` (the registered
pilot ID), and `component` (`devlake-poc`); its identity must match the finalizer
readback and the coordinator's accepted delivery contract. The engine supplies
`adp_correlation`, `adp_source_revision`, `adp_definition_revision`, and
`adp_contract_digest` at dispatch. Only after the pilot summary and independent
finalization readback pass does qualification upload the separate
`devlake-pilot-delivery-{run_attempt}` artifact containing `delivery.json`.
This registered-artifact check does not replace independent optional-resource or
off-state acceptance; missing evidence remains failed.

The optional `shared_state` observer compares selected shared tables before and
after cleanup, using the independent IAM/TLS database reader in a read-only,
repeatable-read transaction. New snapshots also hash database, schema, table and
column grants, ownership, row-security settings and policy expressions, plus
cluster role attributes, settings and memberships. Role credentials are not
queried; only a digest and bounded population counts leave the database for this
authorization comparison. Both observations use the same selected tables and
sealed campaign inventory. A changed authorization digest is a failure even when
the rows and columns are unchanged, and that failure survives pinned S08 receipt
consumption and closure persistence. This detects change, not which actor caused
it; unrelated role changes in the same cluster also invalidate the comparison.
Catalog populations above 10,000 roles, memberships or selected-table policies
are unavailable rather than silently truncated.

Older sealed data-only snapshots remain readable and are never replaced with a
post-cleanup baseline. Their `authorization_status` is `unavailable`, even if the
data is unchanged. Missing readback cannot establish preservation, and an
unchanged comparison still does not qualify all S08 obligations: delegated rubric
review, complete resource disposition, retention costs and the other independent
evaluations remain required. Full cleanup qualification remains disabled.

The root contains a safe campaign-ID directory with mode-0600 `launch.json`,
`frozen.json`, `approved-limits.json` and independently supplied numbered
window files. Launch pins the ID and reviewed code revision, SHA-256 digests of
the frozen sample and approved limits, a UTC `planned_start_at`, and private
`source_consent_ref`, `runner_capacity_ref`, `authority_ref` and
`engine_qualification_ref`. Its `engine_until`, `workflow_until`,
`authority_until` and `expires_at` must all cover at least 56 hours after the
planned start. The script checks structural bindings and expiration, **not**
the actual runner capacity, owner consent, access or engine authority behind
those references. An operator must check those independently before launch.
Each window ends at its real four-hour boundary and permits at most 20 minutes
for a pre-collected, independently observed batch; the final native update may
fall at the 48-hour boundary. The final read-back refuses fewer than twelve
checkpointed windows, missing updates, unapproved bounds or freshness p95 over
15 minutes. It emits no acceptance artifact and cannot replace an authorized
live soak or the other integrated scenarios.

The **offline SCN-02 selector** reads recovery receipts from the same private
checkpoint. Once independently supplied outage, B1/B2, revocation, IAM-client,
optional-mode, Profile and off-state finalization observations have been
checkpointed, run `resume_campaign.py --root <private-absolute-root>
--campaign-id <approved-id> --revision <pinned-revision> --recovery` in the
authorized operator environment. It requires the frozen DB client inventory,
all seven distinct cases and three terminal attempts, checks launch pins and
read-back consistency, and rejects any failed or missing recovery check. It
can pass recovery before the 48-hour freshness sample completes; that result
does **not** qualify freshness or the overall pilot. A successful offline
receipt evaluation does not prove a live fault injection or authorize one.

The **offline SCN-03 selector** reads the pinned upgrade receipt from that
private checkpoint: run `resume_campaign.py --root <private-absolute-root>
--campaign-id <approved-id> --revision <pinned-revision> --compatibility` in
the authorized operator environment. It compares the baseline and candidate
upstream, image, schema and connector pins; requires migration-required
denials before provider work, DML migration, worker DDL denials and a compatible
prior-image rollback. Missing or failed observations, changed launch pins and
inconsistent report receipts are refused. Passing supplied receipts before the
48-hour soak does not qualify the whole pilot or prove a live upgrade/rollback.

The **offline SCN-04 selector** reads the isolation receipt from that private
checkpoint: run `resume_campaign.py --root <private-absolute-root>
--campaign-id <approved-id> --revision <pinned-revision> --isolation` in the
authorized operator environment. It requires frozen tenant/Project/visibility
scopes and checks colliding routed identities, concurrent collection, forged
or foreign scope denials, the current policy and revocation barrier, denied
DB/S3/KMS probes and unchanged shared response bytes following rejected
private publication. It refuses missing denials, leaked work, changed scope
pins or a report that disagrees with the receipt. An offline pass can precede
completion of the freshness soak and is not live proof of real identity,
storage enforcement or an authorized revocation under load.

For unattended continuation (AC-02), add optional `continuation` maps to
successive private window batches. The seven keys are `worker_restart`,
`workflow_loss`, `queued_ci`, `token_refresh`, `checkpoint_recovery`,
`mediated_repair`, and `automatic_successor`. Each value is a receipt with
`attempt_id`, `observer`, `evidence_ref`, and `data`. Every `data` object binds
`campaign_id`, `revision`, `correlation_id`, `operation_id`, `workflow_id`,
`frozen_sha256`, `limits_sha256` and an observed ISO-8601 `observed_at`.
The restart, loss and recovery receipts additionally name an already recorded
`checkpoint_batch_id` and its `checkpoint_batch_sha256` from the protected
checkpoint. Supply independent references for repair, queued CI, verified
merge, component release, independent read-back and automatic successor.
Run `resume_campaign.py --root <private-absolute-root> --campaign-id <approved-id>
--revision <pinned-revision> --unattended` for private read-back. Missing steps
stay incomplete; incompatible pins or references are rejected. This selector
checks supplied receipts only; it neither performs nor proves a live repair,
workflow retry, merge, release or successor.

The public `campaign.schema.json` defines the shape of privately stored launch,
frozen sample, approved limits, observation batch, checkpoint and report
documents. Install the existing Insights JSON Schema dependency with
`python3 -m pip install -r modules/insights/schemas/requirements.txt` before
using the local campaign CLI. The qualification workflows install it in each
short-lived job. Both direct batch recording and protected-file read-back
validate shape and timestamps before trusting evidence or writing checkpoints;
invalid inputs produce only a document-kind error, not private contents. The
schema fixes the 20-update sample and disallows freshness limits above 15
minutes; semantic authorization and live provenance still require independent
oracles and the acceptance owner's approved run.

To inspect the original source-to-consumer gaps from the pinned checkout, run
`python3 modules/insights/poc/devlake/criterion_inventory.py` at the repository
root. Its JSON enumerates all 41 pilot and 44 closure rows, identifies the
available offline selectors and their artifact/consumer contract, and explicitly
leaves live producers, independent live oracles and closure consumers unset.
The report is an inventory of code paths, not a campaign observation or approval.

The protected offline scenario source executes a selector only from the frozen
Insights S02–S09 and S13 automatic mappings and uploads a single pinned observation.
Its local test result is independently read from the artifact; even a passing
selector produces `not-run` for live acceptance. The S08 cleanup selector tests
only an offline interrupted-cleanup contract, not live artifact retirement. S01
manual decisions and S10–S12 fixture-dependent tests still need separate
approved live producers.

To index current AC-01 through AC-04 campaign results without publishing
private evidence, run `operating_report.py --root <private-absolute-root>
--campaign-id <approved-id> --revision <pinned-revision>` on the owned mount.
It checks the pinned checkpoint against the report and writes a private,
mode-0600 `operating-report.json` with run/attempt/evidence references and
explicit missing live proof and cleanup. Even after an offline pass or launch
expiry, its live verdict stays incomplete. The public
`docs/engineering-insights/devlake-poc/operating-report.md` is a sanitized
pending-live template, not a copy of that private JSON.

The native pilot artifact keeps the original 41 Sxx acceptance IDs in
`summary.json`; its accepted native predicates use those same 41 keys. The
incomplete private closure receipt keeps the original 44 Sxx results without
claiming a pass. A *separate, qualified* closure summary retains all 44 Sxx
results and adds ten EC rollups in `summary.json` under `criteria`, as required
by the accepted native closure predicates. Each EC passes only if every Sxx
observation mapped to it by the frozen acceptance plan passes; failed and
not-run observations stay failed/not-run. The gateway checks the exact 54-key
envelope and its mappings when reading the bound artifact. The envelope
formatter does not convert an offline receipt into live evidence; the finalizer
still cannot publish a qualified summary or close issues without independent
live producers and a guarded post-verdict consumer.

The closure publication path distinguishes incomplete observations (verifier
exit code 2) from qualified evaluator output (exit code 0). It persists incomplete
receipts under their existing private key. Qualified summaries use a separate
immutable key bound to the closure source revision, run and attempt; they must
pass the native envelope checks before storage. The `finalize` job restores the
sealed pilot on a fresh runner, verifies the qualified receipt and expected
digest, then exports `summary.json` as
`devlake-closure-{run_id}-{run_attempt}`. Its `closure_receipt.py verify
--qualified --plan <frozen-mapping> --expected-sha256 <receipt-digest> --output
<private-summary>` invocation requires the protected workflow context. These
arguments select and verify already-qualified output; they do not qualify raw
observations. Incomplete output still follows `closure-verify`, which records
its acknowledgement and fails without publishing a native summary. Scheduled
cleanup remains independent of both branches. Controlled transport tests cover
publication of an already-qualified evaluator fixture, not the still-missing
full-inventory producer and qualification path.

A closure manifest can now reference the predecessor's native pilot summary with
`pilot_receipt: {"ref": "<artifact-id>", "sha256": "<summary-sha256>"}`. Its protected
source bindings must include `pilot`, selecting `.github/workflows/devlake-poc-qualify.yml`, job
`qualify`, artifact `devlake-pilot-{run_id}-{run_attempt}`, and the predecessor's
dispatch revision. The reader requires that exact successful run and attempt and
a single bounded `summary.json`. The closure evaluator validates all 41 native
pilot outcomes and the predecessor's source, definition, dispatch and component
pins before recording the summary digest. Missing pilot input still remains
incomplete; invalid supplied input is refused. A verified pilot summary does not
qualify closure rows or replace full S08 cleanup and current native authority.
The actual closure evaluator therefore remains incomplete-only at this checkpoint.

The existing `retained_reads` source can also observe shared Project source
bindings when its private configuration sets `preserve_bindings` to `true`
before source-inventory publication. It uses the same authenticated control
user and the native Project `/bindings` endpoint; it does not query new providers
or read vault secrets. The pre-cleanup baseline requires at least one accessible
binding. Two complete, ordered reads, limited to 500 bindings and native
50-item cursor pages, must agree. The private baseline stores a digest of binding
identities, generations, revisions, selections and connection accessibility,
not raw connection identifiers. The protected cleanup ledger pins that baseline.

After cleanup, removal, unlinking, restricted connection access, or a changed
binding generation, revision or selection produces `changed`, which the closure
consumer preserves as failure. Ordinary expiry of a binding health observation
does not alone mean the selection or connection access was removed. Missing,
foreign, truncated or unstable reads remain unavailable. An unavailable baseline
does not stop cleanup, but cannot be replaced with post-cleanup observations.
Restart reuses the same private baseline, including after a lost write
acknowledgement. Omitting the opt-in or baseline digest after publication is
refused. Existing campaigns without this selection keep their original receipt
shape and do not claim binding preservation.

These checks cover the selected Project's API-visible bindings and current
connection access, not vault contents, every shared connection in the tenant,
remaining costs or full S08 qualification. Matching observations remain partial
`not-run` evidence in aggregate cleanup. Controlled cleanup/closure CLI and
persistence tests run with `python -m unittest
modules.insights.tests.devlake_poc.test_retained_read_source
modules.insights.tests.devlake_poc.test_closure_campaign -q` using the repository's
Python 3.12 test dependencies; they do not establish live acceptance.

The finalizer workflow now authorizes its own `closure-authority` job through the
existing native target endpoint before `closure-receipt` evaluates observations.
The protected `ADP_DEVLAKE_CLOSURE_AUTHORITY_CONFIG` secret contains a JSON
configuration with the same target, role, endpoint and revision fields as the
pilot authority configuration, plus the closure operation's `correlation` and
`contract_digest`. It is separate from the pilot configuration. Each job writes
it to a private temporary file; only the redacted authorization receipt is
uploaded as `devlake-closure-authority-{run_id}-{run_attempt}`.

`verify_campaign.py --phase closure --authority-config <private-config-path>`
independently reads that exact artifact and successful authority job. It matches
the finalizer workflow, source/definition/dispatch revisions, run, attempt and
native operation binding. It does not wait for `finalize` or for the workflow's
final verdict. The incomplete private receipt retains this readback as
`closure_authority`; missing or invalid supplied authority cannot produce a
qualified summary. This proves job authorization, not full S08 cleanup,
requirements/decision evaluation or 44-row qualification. Scheduled
artifact cleanup remains independent of closure authorization and evaluation.

Closure can also read current accepted requirements and human decisions through
`verify_campaign.py --phase closure --authority-config <private-authority-path>
--native-config <private-native-path>`. The protected workflow accepts this
optional configuration through `ADP_DEVLAKE_CLOSURE_NATIVE_CONFIG`; omission keeps
the existing incomplete-receipt path. Supplied configuration must match the
authorized closure operation or evaluation fails without publishing a receipt.
It contains:

- `source_revision`, `definition_revision`, `dispatch_revision` and `correlation`
  for the current closure operation, not its pilot predecessor.
- `requirements`, identical to the manifest's issue-number/body-SHA256 bindings,
  and `acceptance_mapping_sha256`, identical to the manifest's mapping digest.
- `gateway.url`, `gateway.allowed_hosts`, `gateway.authorization` (scoped bearer
  access), `gateway.flow_id`, `gateway.plan_version`, `gateway.plan_hash` and
  `gateway.decision_id`, selecting the current immutable accepted plan.

The reader checks that the correlated dispatch belongs to that flow, verifies
the original mapping and scenario selectors at the pinned code revision, and
compares current issue bodies with requirement revisions in the accepted plan.
Requirement revisions remain distinct from code SHAs; no manual approval stamps
are introduced. The human-decision window starts at the independently read pilot
workflow creation time and ends at observation time. The existing API contract
bounds it to seven days and 500 decisions; longer or truncated reads are refused,
not treated as zero decisions. Plans, dispatch pages, issue bodies and the
decision ledger are reread to detect changed inputs.

The redacted `closure_native` snapshot survives private receipt publication and
restore, including lost acknowledgement. It records nonzero decision counts
without promoting any criterion to pass. It does not settle unresolved native
operations, delegated review predicates or full S08 cleanup. The closure
evaluator still returns exit 2 with `status=incomplete`; no qualified closure or
live completion is established by these observations. Controlled production-CLI
and transport regressions run with the repository's pinned Python dependencies:

```bash
python3 -m unittest discover -s modules/insights/tests/devlake_poc -p 'test_closure*.py' -q
```

Post-verdict issue closure is a separate operation. The orchestration actor
offers an opt-in completion pass after engine progress commits, not from the
workflow whose evidence produces the verdict. For an accepted completion plan,
the pass rereads the native machine verdict, original closure inventory and
pinned pilot issue identities through scoped provider readback. Before closing
each issue it persists a service-owned intent; independent post-write readback
confirms the exact issue and requirement revision. A repeated pass replays only
its own successful intent, while an ambiguous write remains unknown rather
than being retried as a new close. GitHub issue close is not an atomic
compare-and-swap. The standalone `complete_campaign.consume` is a contract
double, not the scheduled host. The current finalizer emits an incomplete
receipt and refuses qualification; no live post-verdict issue completion is
established until the missing independent producers and accepted sources exist.
