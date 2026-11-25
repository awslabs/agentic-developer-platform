# Complete domain installation (U23 / #5327)

The [authoritative Superplane design](../DESIGN.md) governs architecture and ownership.
This document provides supporting implementation detail or historical evidence;
its availability statements do not imply that pending design requirements are implemented.
For the governed workspace lifecycle release gate and evaluator evidence, see
[the operator handoff](NATIVE-LIFECYCLE-HANDOFF.md).

For bounded image/binding updates of an existing paused installation, use
[runtime maintenance](RUNTIME-MAINTENANCE.md) and its separate saved-plan command.

`modules/domain-apps/superplane/deploy.sh` plans, checks and executes an installation of the API, controller, platform monitor and pinned SkyPilot server on an **existing** ADP installation. It never calls a platform deployment script. Actual installation, database mutation, feature activation and workload operation remain subject to the accepted installation authorization.

The explicit `control_plane_only: true` mode installs organization administration,
the controller registration manager, platform monitor and pinned SkyPilot service
with zero registered workspaces. It verifies authenticated public reads and state
after restarting the API/controller. Workspace execution remains unavailable: the
full installation still refuses absent production credential/operation adapters.
Management health does not imply governed provisioning or workload readiness.

Each singleton service has an installation-owned PodDisruptionBudget requiring
one available replica. This blocks voluntary node consolidation/drain from
evicting the only instance. Its selector excludes bootstrap/migration Job pods.
Explicit Deployment replacement still works; deliberate node maintenance must
coordinate availability or a reviewed temporary budget change. These budgets
do not provide multiple-replica high availability or prevent involuntary failure.

SkyPilot reserves its full bounded server allocation (1 CPU and 2 GiB), in
addition to its authenticated sidecar. The scheduler must account for that
allocation when placing it alongside ADP services. Lower requests can pack the
server onto small nodes where memory reclaim stalls cause health-check failures
and repeated restarts even before Kubernetes reports node memory pressure.

## Inputs and prerequisites

Use Python 3.12 with the dependencies in [requirements.txt](requirements.txt) (`PyYAML`, `httpx`, `boto3`, `pydantic` and `cryptography`), Terraform matching the maintained module,
AWS CLI v2 with conditional S3 PUT/DELETE support, and kubectl. Set
`image_execution: cluster` for private RDS or machines without Docker. This path
verifies ECR manifest/config digests and OCI source labels, tests actual
NetworkPolicy traffic, and executes pinned image checks in a temporary restricted
namespace. Probe pods have no AWS/Kubernetes identity. Database address discovery
uses the qualified API image in a credential-free, DNS-only pod, verifies the
selected resolver over UDP and TCP, and validates a bounded address set for the
exact RDS endpoint. It does not execute in the shared Gateway. Discovery cleanup
finishes before a separate database probe receives credentials and allows only
DNS and the selected RDS addresses/port. Cleanup checks the namespace UID and
records completion. The default `docker` path requires local Docker and database
reachability. Keep output directories private and outside the checkout.
Temporary probe pods block voluntary Karpenter/Auto Mode disruption for their
bounded lifetime, so node consolidation cannot erase an in-progress check.

Supply an environment YAML based on `environment.example.yaml` and an immutable release lock based on `releases/superplane.lock.yaml`. The example deliberately leaves unresolved environment decisions blank; it is not an execution configuration. No credentials belong in either file.

The automatic dev migration preflight reads that private environment YAML from the
protected `SUPERPLANE_DEV_INSTALL_ENV_S3_URI` environment variable. Its object must
be under `s3://adp-terraform-state-<account>/dev/modules/superplane/` and have a
simple `.yaml` filename; keep the object access-controlled and do not commit it.
The preflight verifies the same-run release lock, selected deployment role,
separate schemas and a matching available RDS snapshot no more than 24 hours
old. Missing configuration or backup stops the dev release. This preflight is
read-only; it does not authorize a migration by itself. For selected API changes,
the subsequent automatic dev job downloads the same-run delivery and backup
receipts, rereads the protected target and snapshot, then holds one installation
lock and promotion claim from migration through scoped API rollout and
authenticated verification. Store `SUPERPLANE_DEV_VERIFICATION_TOKEN` as a
secret on the protected dev deployment environment; an absent token fails before
any mutation. Migration-only releases refuse rather than changing the database
without a matching API rollout. Selected SkyPilot changes use the maintained
0.14.3 retained-state build contract. Before any API migration, the installer
checks the existing single-writer SkyPilot deployment, its bound persistent
volume identity, installed version, and matching PostgreSQL/volume state. It
supports same-version state reconciliation and restart; unsupported old stores,
missing state and replaced volumes refuse without conversion or reset. The
rollout updates the owned bootstrap configuration and exact candidate image,
then rechecks state and authenticated health. Interrupted attempts retain the installation
lock for explicit recovery rather than starting a new migration.

The existing API build workflow also provides the callable SkyPilot builder.
Before enabling this lane, configure `ADP_SUPERPLANE_SKYPILOT_PROJECT` on the
protected dev build environment to name an existing scoped CodeBuild project,
along with its existing account, region, state bucket and build-role variables.
The project must support privileged Docker builds, registry access to the pinned
base images, Python 3 and package installation. Its module-owned buildspec
installs the pinned host YAML dependency, builds the maintained image context,
and runs the image's offline native checks before publishing. Missing project
configuration refuses; the workflow does not provision or broaden a builder.

Other selected domain components reuse the exact artifact and delivery gate.
Before their scoped rollout, the protected installer reads the running API's
schema revision under the same claim; it does not rerun an unselected migration.
The API also receives the new release metadata using its verified retained image,
so authenticated responses identify the composed release after a controller-only
or other scoped update without rebuilding an unchanged API.
An absent or incompatible revision refuses before modifying deployments. Worker-
only and Gateway/CLI-only pushes stop at the independently verified delivery
gate instead of needlessly rolling out domain images. The existing worker lane
selects Superplane's explicit asset package for its builds and remains the sole
owner of the global worker rollout. The gate runs the manifest file-hash and
planning-helper checks inside the exact registry digest with no network, no
capabilities and a read-only filesystem; this requires Docker on the gate runner
and registry pull access. It rejects core-only workers. Target-runtime eligibility
combines two non-admitting checks: the installed API authenticates an
organization-scoped submitter and verifies the producer and fresh executable native
worker binding; public profile
discovery uses the verification token to validate the
caller's current grants, canonical workspace/account/cluster destination and
installed profile. The worker digest, source, release, organization, workspace,
cluster and profile hash are retained together. Missing prerequisites or a
control-plane-only check cannot finalize a release. Finalization, verified replay
and successor promotion require this explicit matching evidence. Serving-workload
health remains separate: these checks do not run inference, open a paid operation,
allocate capacity or claim live workload availability.
Prepared or paused workers never count as executable readiness. For a protected
promotion with configured adapters, scoped rollout updates the owned worker binding,
then uses the maintained disabled-adapter verification, guarded worker/API activation
and active-verification sequence before readiness checks. Missing authority or an
unsupported runtime fails those existing gates. Interrupted activation retains the
original receipt and lock for confirmed original-attempt recovery. That recovery
restores the disabled state before fresh verification and activation; a confirmed
activation is read back without activating it again. A successor release checks
for outstanding work before disabling admission and pausing its owned worker.
A rerun selects its action from protected state, not the workflow attempt number.
If promotion never began, it may obtain the normal exclusive first claim. An exact
matching verified receipt is replayed without reapplying a deployment or migration.
A partial claim, changed selection or retained installation lock still requires
explicit original-attempt recovery. A replay reports historical verification, not
current live readiness.

Each automatic attempt writes its complete private recovery receipt to the
versioned installation bucket beneath
`dev/modules/superplane/recovery/<release-id>/<original-run-id>.json`.
Conditional writes retain the environment, release lock, lock nonce, object
journal, pending object identity and stage receipts before mutation boundaries.
An unconfirmed journal write stops progress. The selected installation role must
already have read/write access to that protected prefix; automation does not
create permissions. Recovery data stays private, not in public workflow artifacts.

After confirming the original runner **and its child processes** have stopped,
an authorized operator can run the same `installation.automatic_release` command
at the original source revision with its original release, delivery and preflight
artifacts, the exact protected environment, a fresh verification token and a new
private output directory. Add
`--resume-run <original-run-id> --confirm-stopped <original-run-id>`.
The module retrieves and validates the remote receipt, claims a fresh conditional
journal writer identity, retains the original installation lock, and reconciles
the original migration Job and observed rollout. It never re-applies an uncertain
rollout or downgrades the database. Partial or changed objects remain refused for
the existing scoped recovery procedure. Successful original-attempt verification
finalizes the receipt and releases only its matching lock. No stopped-run
confirmation is inferred from a GitHub retry. Artifact downloads use the original
producer IDs, including when only failed jobs are rerun.

Full installation also requires `controller_profiles`, the explicit version-1
policy consumed by the deployment API. Use the structure in
[`controller-profiles.example.json`](controller-profiles.example.json) as a mapping
under that YAML key. Replace its organization/workspace keys and every unresolved
value with reviewed inputs; the template intentionally cannot pass validation.
The policy names exactly this installation's domain organization and its actual
`adp_org_id`, and includes the selected workspace. Additional workspace entries
must each contain their own explicit profiles. Control-plane-only installation
may omit the field; deployment admission then remains unavailable.
An optional `registered_profiles` map beside `workspaces` can hold reusable
Spot-only plans for existing EKS targets. Each entry has an exact `binding`
(account, EKS region and identity, namespace UID, Product/project, connection
reference and role) and a bounded `plan` (AWS Spot, GPU/node counts, model,
workload, cost and lifetime). It does not require an entry keyed by the new
workspace ID. Full installation still requires the selected legacy workspace;
configuration validation alone does not prove provider authority, target
networking, Product consent, capacity or inference. Keep connection secrets and
activation values out of this policy.
For a worker to prove provider launch permission, the installed `plan` may include
`provider_probe`: one candidate per allowed region, each with `region`, `image_id`,
`instance_type`, `subnet_id`, `security_group_ids` (a nonempty list), and
`instance_profile_arn` in the registered AWS account. The protected worker reads
the GPU instance type and submits only a Spot `RunInstances` request with
`DryRun=true` using those exact resources; only AWS's `DryRunOperation` response
counts as permission. Profiles without these resources report `provider_actions`
missing, rather than guessing a subnet, image or role. This is a prerequisite
check of installed candidates, not a reservation, proof of physical Spot capacity,
or permission to launch a different final allocation; dispatch must independently
authorize the exact launch resources.
The serialized installer policy supports the API's 256 KiB policy size. Larger
probe inputs use separate environment chunks below the operating system's
per-string limit; both Docker and cluster probes validate the complete policy.

Each profile pins the serving image by SHA-256 digest, its model options and exact
invocation, compatible AMI/instance/network/cluster/public-CA inputs, registered
opaque credential reference, physical GPU capacity, finite runtime and cost
limits. No image, AMI, resource allocation or credential fallback is generated.
Serving replicas follow the approved request and available capacity. The serving image must
implement `superplane-token-file-header-v1`: read the token from
`SUPERPLANE_AUTH_TOKEN_FILE` and require `X-Superplane-Token` on `/healthz`.
`workload.auth_secret` names an **existing Secret in the target workspace
namespace** with a `token` key containing at least 32 characters. Create that
Secret through the separately authorized workspace credential process before
running a workload. The installer neither reads nor writes its token, and the
profile contains only its name.

The installer serializes the reviewed policy into an immutable, content-named
ConfigMap, mounted read-only in the API at
`/etc/superplane/controller-profiles/profiles.json`, and sets
`SUPERPLANE_CONTROLLER_PROFILES_FILE`. Missing ConfigMap content prevents the API
pod from starting. Policy changes select a new ConfigMap and replace the API pod;
resume and rollback retain the policy in the exact environment/receipt identity.
Regional profiles with an approved `network` may also include the closed
`node_bootstrap` descriptor documented in
[`executor/node-command/README.md`](../executor/node-command/README.md). Local
planning checks its shape; preflight and verification use the pinned API image's
canonical native validator for the complete runtime manifest and digest contract.
This supports native batch profiles without installing executor dependencies in
the operator's Python environment. It does not prepare an AMI, install SSM
documents, or grant native execution authority.
Preflight runs the maintained `build_deployment_preview`/plan validator in the
pinned API image, and private verification checks the mounted policy and digest
again. In cluster mode these checks run in the isolated preflight pod; execute CLI
and runtime regression tests only on the authorized EC2 harness.
Every profile for the selected workspace must match the installation's explicit
cluster UUID, ARN, namespace, AWS account and region. Before installation writes,
the existing EKS preflight also compares its endpoint and public CA with the
independently queried selected cluster. A self-consistent profile pointing at a
different destination is refused.

`controller_profiles_validated` proves configuration compatibility, not canonical
database registration or a running model. The actual API preview independently
checks current organization, workspace, cluster, account and credential bindings.
Installation receipts explicitly leave `serving_workload_ready: false`; a model
becomes ready only after its separately reviewed approval, paid admission and
authenticated provider/runtime checks succeed. API/controller management health
and a valid profile cannot establish that result.

The release lock must remove the built images from `pending_images`, supply their observed ECR digests in `images`, and record `registry`, `repository` and `source_revision` under each `image_sources` entry. Set the root `source_revision` to the exact clean ADP checkout used by the maintained build lanes. Registry tags and OCI revision labels must match each image’s recorded build revision. An image from an earlier commit is reusable only when Git proves its complete component build context (including its Dockerfile) is identical to the installation revision. Both commits must be available locally; changed or unavailable source is refused. The receipt records reused build revisions and Git tree IDs. A selected SkyPilot candidate additionally requires the `skypilot-0.14.3-retained-v1` build label and protected retained-state configuration; it cannot silently retain the legacy pin when source changes. This command consumes completed immutable builds; it does not treat a workflow dispatch as a completed build.

When the API build selects a reviewed Python base, also record the exact
`repository@sha256:<64 lowercase hex characters>` reference in
`image_sources.superplane-api.python_image`. Both local Docker and private-cluster
verification require its `<source revision>-py-<full base digest>` ECR tag and exact
source/base OCI labels. The installer reads the registry by the locked image
digest; it never resolves a selected base from a mutable tag. Omit `python_image`
for the default build to retain the existing full/short source-tag contract.

Both managed VPC CNI and EKS Auto Mode are supported when NetworkPolicy enforcement
is verified. Set `gateway_namespace` to the existing Gateway's actual namespace.
Native EKS Auto Mode DNS is discovered automatically during target preflight
from the cluster's service network. No DNS address is required in the environment
file. The installer derives the resolver (service CIDR network address plus 10),
refreshes the rendered manifests and records `management_dns_configuration`.
Workload and database-probe policies then allow UDP/TCP 53 to that exact address,
in addition to traditional `kube-system` DNS peers. Auto Mode runs CoreDNS as a
node system service, which cannot be selected by a namespace selector. It does
not require Superplane to install another CoreDNS Deployment. The cluster image
execution path checks Kubernetes service and private database DNS over both UDP
and TCP inside the restricted probe boundary and records `management_dns`.
The discovered configuration is included in the reviewed plan hash and is read
again on execution/resume and rollback. User inputs remain unchanged. The default
offline plan performs no AWS calls; native DNS rules appear in `manifests.yaml`
after online preflight. Missing or invalid Auto Mode service-network data refuses
preflight rather than silently producing the old namespace-only rule.
Standard clusters retain pod-based DNS. An older explicit `cluster_dns_ip` remains
accepted as an assertion against the discovered address; it is never required.
Mixed clusters must retain traditional CoreDNS for their non-Auto Mode nodes,
including managed node groups currently scaled to zero and Fargate profiles.
Removing an existing add-on is a separate platform operation: inventory both
current nodes and configured non-Auto Mode capacity, verify native DNS with the
replicas stopped, preserve recovery configuration, then verify DNS and application
health after removal. A cluster with only Auto Mode nodes today can still require
the add-on when a dormant node group starts.
See [AWS's CoreDNS considerations](https://docs.aws.amazon.com/eks/latest/userguide/auto-networking.html).

Full workspace activation requires a distinct cluster, approved CRDs/namespace,
scoped identity and controller handover. Management-only installation omits these
workspace inputs and mounts no workspace credential. It does not attach AWS roles
to service accounts; the installer supplies only the named runtime secrets.
SkyPilot binds to pod loopback behind its authenticated sidecar.
The four services explicitly opt out of injected OpenTelemetry language agents.
CloudWatch auto-monitoring can prepend incompatible Python packages to the pinned
API and SkyPilot images; per-workload opt-outs preserve their tested dependencies.
This does not change cluster-wide monitoring or the domain's health endpoints.
Service selectors include the installation ownership label used by the network
policies. AWS policy resolution requires this match to allow Service ClusterIPs
before destination translation, as well as the selected pod IPs.
The rendered SkyPilot config omits the legacy `db: {backend: postgres}` mapping:
SkyPilot 0.12 expects `db` to be a URL string. Its connection comes exclusively
from the required `SKYPILOT_DB_CONNECTION_URI` Secret reference.
`IS_SKYPILOT_SERVER=true` is required to select PostgreSQL rather than SQLite.
The pinned server expects its configuration in PostgreSQL as well, so a bounded
startup script seeds the installation's provider settings through SkyPilot's
configuration API before starting the server. Its initial file config is empty.
Private verification reads the actual engine dialect, database, schema, TLS,
initialized state tables and effective configuration; a healthy SQLite server
cannot pass installation verification.
It also supplies `USER=skypilot`: the pinned image has no password-database entry
for UID 1000, and SkyPilot calls `getpass.getuser()` while importing its modules.
Exec probes allow time for Python startup and the bounded health request, rather
than using Kubernetes' one-second default.

Install Gateway transport version 2 through the normal reviewed platform release before running the domain installer. `/api/superplane/installation-support` must report configured `s3-conditional-domain-registration`; older or unconfigured Gateways fail preflight. The gateway derives the route bucket from its existing platform account setting; the Superplane installer owns the route object and its scoped read IAM policy. The Gateway may read only `s3://adp-terraform-state-<account>/domain-routes/<environment>/superplane/public-route.json`, not Terraform state. Each installer route write durably records its complete payload, unique revision and prior ETag before using S3 `If-None-Match` or `If-Match`; concurrent creation, replacement or stale writers refuse enable/disable, rollback and cleanup without overwriting another registration.

Version 2 no longer reads the legacy SSM route parameter. Preserve it for rollback; do not copy it over an existing S3 registration. A controlled Gateway upgrade disables the legacy route until an authorized installer resume/reinstallation publishes the verified S3 route. Perform this cutover under the existing installation gate. Subsequent activation/removal takes at most five seconds and needs no Gateway restart. An explicit `FEATURE_SUPERPLANE_ENABLED=false` overrides registration. The public proxy forwards only inventoried domain methods/paths and the original ADP bearer token; the domain API performs token and workspace authorization. It does not publish local login/token minting, internal callbacks, OpenAPI or service diagnostics.

The selected existing RDS instance, database and **two isolated schemas** (API and SkyPilot) need named migration, backup and restore owners and an available matching snapshot. The installer reads the configured snapshot from RDS before preflight and again under its exclusive lock just before migration. It refuses a missing, unavailable, replaced, future-dated or more-than-24-hour-old snapshot; it does not create one. Runtime and migration roles must have the correct schema search path and no rights to mutate other schemas, no role memberships that can elevate authority, and no database-creation/superuser authority. Configure migration-role default privileges so the runtime role can use migrated domain tables and sequences. The API and migration use an explicit verifying SSL context from `ca-pem`; the pinned SkyPilot package uses both psycopg2 and asyncpg, so it receives `PGSSLMODE=verify-full` and a mounted `PGSSLROOTCERT` bundle with a driver-neutral URL. Runtime API and migration sessions explicitly configure asyncpg's `search_path`; they do not rely on the ignored libpq `PGOPTIONS` variable. The maintained Alembic chain runs from the API image and must reach the selected image's required migration head (`043_workspace_grant_changes` for this release). An image rollback does not reverse a database migration.

Three environment-scoped Secrets Manager references contain these exact JSON string fields:

| Reference | Fields |
|---|---|
| `secrets.database` | `runtime-url`, `migration-url`, `skypilot-url`: distinct scoped `postgresql://` role URLs with no query parameters, all bound to the selected RDS endpoint/database; `ca-pem`: trusted PEM certificate bundle for that RDS endpoint |
| `secrets.observation` | `submitters` (serialized JSON array), `monitor-credential`, `monitor-signing-key`, `controller-credential`, `controller-signing-key`, `skypilot-token` (at least 32 characters), `jwt-signing-key` (at least 32 characters) |
| `secrets.workspace_access` | `kubeconfig`: one workspace cluster and one static bearer/certificate identity; no exec plugins, local file references, impersonation or proxy/TLS overrides |

The submitter array has exactly two entries with distinct `submitter_id` and credentials, matching the two named credential/key pairs and the exact immutable workspace UUID. Only the monitor has `lease_scopes: ["budget_monitor/global"]`; the controller has no global lease scope. The installer reads values into memory, supplies Kubernetes Secret objects through stdin, and records only secret **version IDs**. Version changes restart the consuming pods. Output does not contain credentials.

`jwt-signing-key` signs and verifies the org-scoped tokens the API's `/auth/login`
issues. It is **required, and an installation refuses to start without it** (issue
#5683): the API previously fell back to a placeholder default committed to this
repository, so a deployment that never supplied a key ran on a value any reader of
the source could forge tokens with. The field check is set equality, so an
**existing** `secrets.observation` secret that predates this requirement is refused
until the field is added — add it before the next installer run. Generate at least
32 characters of random material; a short HS256 key can be recovered offline from a
single captured token, which would leave the tokens forgeable while appearing
fixed. Replacing this value invalidates tokens issued under the previous one, so
for an environment already running on the removed placeholder follow
[the rotation and cutover runbook](../../../../docs/runbooks/superplane-jwt-and-db-credential-rotation.md).

For a fresh installation, `adp_org_id` names the actual ADP organization (for example `aws-e`); the three UUIDs identify the new domain organization, workspace and cluster. After migration, a one-shot bootstrap Job verifies the signed ADP access token and current `org_admin` membership through `/api/auth/workspaces`, checks both again before commit, and stores an explicit organization binding and one initial `administer` workspace grant for that human subject. The policy defines the permissions implied by this grant. Resume is idempotent and never restores a revoked grant, rebinds an existing organization, or adopts an unbound legacy organization. The temporary token Secret is deleted with UID preconditions after terminal bootstrap success; an interrupted or failed Job requires recovery inspection. U21's historical identity mapping, migration and cutover remain separate.

## Selected deployment role

Offline planning and SQL emission remain available without AWS authority. Every
live phase, including preflight probes, requires a `deployment_identity` mapping
in the private environment file:

```yaml
deployment_identity:
  service: aws
  connection_label: <authorized connection label>
  expected_role_arn: <independently verified full IAM role ARN, including path>
  expected_role_id: <independently verified immutable IAM RoleId>
```

Resolve these values from the authenticated connection owner and its reviewed
role inventory **before** requesting a deployment session. Do not populate the
expected values from whichever identity happens to be active. Keep the selected
connection, tenant and role evidence with the private installation plan. The
label is an operator-selected assertion; the installer does not authenticate an
ADP invocation or prove which broker connection issued the AWS session.

Execute the maintained entry point inside that connection's session, for example
`adp-cred assume --service aws --label <selected-label> --exec bash
modules/domain-apps/superplane/deploy.sh ...`. Preserve the broker's separate
transport identity and private credential store. The selected role requires
`iam:GetRole` for its own exact ARN in addition to the reviewed domain authority;
a denial is a readiness failure, never permission to fall back to ambient AWS
credentials or widen grants automatically.

Before each phase and AWS/Kubernetes mutation, the installer compares STS
account, assumed-role ARN and `UserId` with the expected role name and immutable
RoleId, then verifies IAM `GetRole` returns the exact ARN and RoleId. This catches
a different role in the same account, a role recreated under the same name, and
credential refresh to another identity. Compensation, probe cleanup, route
updates and lock recovery use the same check. When identity is lost, cleanup may
retain resources and the recovery receipt rather than mutate through another
role. Resume preserves the exact environment and rechecks live authority before
continuing; a saved successful identity observation cannot authorize a new phase.
The receipt stores only selected metadata and sanitized observed identity.

Older receipts without this metadata remain readable for offline inspection but
cannot authorize live recovery. Do not edit their history to manufacture proof;
reconcile their ownership and prepare an explicit reviewed recovery with the
installation owner. This guard does not replace cluster/server/CA checks, source
and plan validation, human bootstrap authorization or workspace runtime grants.

## Organization bootstrap before the first workspace

The API bootstrap command accepts `control_plane_only: true` in
`SUPERPLANE_BOOTSTRAP_CONFIG`, with only `adp_org_id`, `org_id` and `origin`.
It verifies the ADP access token and current organization-administrator membership,
then records an explicit organization binding and `organization:administer` grant
in one transaction. It creates no workspace, cluster or workspace grant. Both
membership and token validity are checked again before commit. Repeating bootstrap
preserves existing identities and refuses revoked or restricted grants.

This grant permits organization-level administration, including listing an empty
workspace collection. Access to an individual workspace still requires that
workspace's own grant. A later full bootstrap can add the selected workspace and
its grant under the same organization. Bound ADP organizations cannot substitute
workspace grants for organization authority; unbound legacy organizations retain
their existing policy pending explicit migration.

The management controller reads this durable registry using a dedicated credential
with `controller_management/<org UUID>` scope and a finite PostgreSQL lease. An
empty registry is healthy. The API management mode blocks workspace mutations and
does not start legacy credential/bootstrap loops. Activation through the governed
provider/operation integrations remains a separate delivery requirement.

## Database and credential preparation

`--prepare-database` emits reviewable, transactional SQL without contacting AWS.
It accepts either a full environment or a management-only environment. After the
preparation is authorized, supply the selected database administrator's URL in
`SUPERPLANE_DATABASE_ADMIN_URL` for the one-shot process and use the same entry:

```sh
modules/domain-apps/superplane/deploy.sh \
  --environment /secure/environment.yaml --release-lock /secure/release.yaml \
  --output /secure/superplane-preparation --prepare-database --apply-preparation
```

This requires `image_execution: cluster`. It verifies target/source/image/backup,
creates or reuses installation-owned Secrets Manager values, and creates separate
migration/runtime/SkyPilot roles and schemas in one transaction. A fresh observation
secret includes independently generated service credentials, service signing keys, a
SkyPilot token and an API JWT signing key; none has a deployed fallback. Existing unowned
roles, schemas or secrets are refused. All three roles must authenticate over TLS
with their stored passwords and pass the schema boundary checks before preparation
succeeds. Credentials never enter argv, rendered manifests or receipt files. The
administrator credential is only in a temporary Secret removed with its namespace.
Preparation does not run migrations or claim application installation.

## Run

Use absolute paths for clarity. With complete inputs, the default command renders every action and manifest without contacting AWS:

```sh
modules/domain-apps/superplane/deploy.sh \
  --environment /secure/environment.yaml --release-lock /secure/release.yaml \
  --output /secure/superplane-run
```

Preflight verifies the relevant cluster identities and credential scope, image
capabilities, database privileges and backup identity, observes Gateway support,
and produces a checked domain-only Terraform plan. Cluster execution additionally
creates and removes the bounded probe resources described above:

```sh
modules/domain-apps/superplane/deploy.sh \
  --environment /secure/environment.yaml --release-lock /secure/release.yaml \
  --output /secure/superplane-run --resume --preflight
```

Review the saved Terraform plan and its `plan_sha256`, then obtain the retained installation authorization for the exact environment/release, database, permitted operations/spend and recovery owners. Supply an authorized ADP access token through `SUPERPLANE_VERIFICATION_TOKEN` in the process environment, never argv or a file committed to Git.

```sh
modules/domain-apps/superplane/deploy.sh \
  --environment /secure/environment.yaml --release-lock /secure/release.yaml \
  --output /secure/superplane-run --resume --execute \
  --approved-plan-sha256 <reviewed-plan-sha256>
```

Preflight is repeated, and a changed plan is refused. An atomic conditional S3 lock serializes installers across machines. Terraform applies only its saved, reviewed domain plan. The command installs foundations, runs and waits for the exact migration and fresh-tenancy bootstrap Jobs, waits for all four deployments, verifies runtime auth/schema and authenticated SkyPilot health, and waits for fresh authenticated **observations from both the controller and monitor** for the selected workspace. The controller must report healthy; a monitor result of `not_checked` is retained explicitly because an empty fleet and unavailable cost/vault probes cannot establish workload health. Degraded, unknown or unreachable reports refuse completion. Only the independently configured controller submitter can advance controller liveness; a monitor cannot refresh it. Only then does it register the public route and verify an authorized request through the existing ADP origin, invalid/missing credential denial, private-route denial and existing ADP availability. A dispatch, successful `apply`, or a ready pod alone cannot produce `installed-and-verified`.

Kubernetes writes create absent objects and update owned objects using the observed UID and resource version. Concurrent replacement or ownership changes refuse the write; they cannot adopt another installation's object. Each successful write records its returned UID before the next write.

The private JSON receipt records the source, release, environment, plan, run ID, migration Job, object UIDs, secret versions, authenticated observations and public endpoint. This is installation evidence; GPU/workload parity and the five live evaluations remain separate.

## Interruption, resume, rollback and cleanup

Terraform uses the platform's canonical `adp-terraform-locks` DynamoDB table as
well as the separate installation lock. This preserves its S3 state checksum and
coordinates plans/applies with platform CI. A checksum mismatch requires inspecting
the S3 version history; never discard state or disable locking to get past it.

Every phase records its state before starting. `--resume` requires the identical environment/release and uses the same migration and bootstrap Job identities. A nonterminal Job is waited on, never duplicated. Failed/interrupted mutations retain the shared lock with status `recovery-required`; time passing never steals it.

After the named operator verifies that the prior installer and child processes have stopped, inspect the recorded migration Job and Terraform backend lock. A still-running migration or bootstrap Job prevents lock recovery. Recovery first deletes any recorded temporary preflight namespace with UID/resource-version preconditions and verifies its absence, then releases only the recorded lock version. Lock acquisition persists a unique owner/run/nonce identity before PUT. If the response is lost, readback must match that complete identity before recovery adopts its ETag; a lost DELETE response is accepted only after verified absence. Recovery also reconciles any pending route operation and disables an unverified publication while still holding the installation lock. A changed owner or failed cleanup retains the recovery marker and lock. The same command recovers interrupted database preparation even when it never acquired an installation lock:

```sh
modules/domain-apps/superplane/deploy.sh \
  --environment /secure/environment.yaml --release-lock /secure/release.yaml \
  --output /secure/superplane-run --resume --recover-lock \
  --confirm-stopped <recorded-run-id>
```

Then rerun preflight and resume with the newly reviewed plan hash. A terminal failed migration Job is not silently deleted/retried: diagnose its schema state and follow the named restore owner's recovery decision. A new installation attempt requires the failure to be resolved first. Publication or verification failure attempts to disable the public route. A committed PUT with a lost response is recognized only by its complete recorded payload and unique revision; if the prior version remains, a requested publication retries with its original condition. Compensation instead writes a disabled operation directly, never publishing an uncommitted enable. Its receipt retains the superseded enable identity to fence a late commit. Unavailable or conflicting readback retains the pending operation and installation lock, reports route state as unknown, and requires same-receipt recovery. Before returning a compensated failure, changing rollback workloads, removing cleanup workloads, or releasing a recovery lock, the installer waits out the Gateway-advertised cache lifetime and polls the inventoried public workspace path for the Gateway feature-off response while verifying unrelated ADP health. Failed disable observation retains the recovery marker and lock. It never silently claims the previous release remains available or overwrites a foreign registration.

For a historical `kubectl-patch` image ownership conflict, the optional
`deployment_image_recovery` environment list pins each selected service's `name`,
`namespace`, observed `uid`, `spec_sha256` (the canonical JSON digest from
`installation.config.digest` of its current full `spec`) and `images` (container
name to prior immutable image reference). Capture and review these live values;
never generate them from the desired manifest. Changing this input requires a
new installation selection and plan, not editing an existing resume receipt.

Recovery runs only during rollout after migration and bootstrap, under the
installation lock. It checks ownership, the reviewed current spec/images, exact
historical image field managers, and a fresh UID/resourceVersion fence. A server
apply dry-run holding only the reviewed images at their current values must have
no conflicts. Only then may the exact desired Deployment be applied with conflict
recovery. Non-image conflicts, replacement, changed prior configuration or a
concurrent write refuse the operation. The receipt records the per-object
pre-apply evidence. A retry whose images already match uses ordinary apply.
This option never enables global force, edits managedFields or advances rollout
before schema preparation. Remove it from subsequent routine release selections.


Rollback records and fences the current route before preparation, separately from the receipt selecting the release to restore. Both rollback and cleanup require the configured version-2 Gateway transport before mutation.

For image/configuration rollback, pass a prior **successful receipt from this same environment** using `--rollback /secure/previous/receipt.json` and a new output directory. The command verifies schema compatibility, restores pinned secret versions and the prior four-service release, and repeats private/public verification. It refuses cross-schema rollback and performs no downgrade or restore automatically.

`--cleanup /secure/failed-or-current/receipt.json` requires that receipt's exact route observation, including an explicitly recorded absence, and carries forward any pending publication evidence for reconciliation. A newer route or a legacy receipt without this evidence is refused before mutation, even when Kubernetes UIDs are unchanged. With a new output directory, cleanup disables routing and removes only recorded, still-owned Kubernetes object UIDs, using API-server UID/resource-version preconditions. Workloads are removed before network policies. It preserves namespaces, Kubernetes Secrets, databases/backups, domain Terraform/ECR resources and external workspace/provider resources for recovery, and reports those retained resources explicitly. It does not destroy the core platform or pretend to reclaim billable external capacity.

## Code validation

The offline integration harness uses instrumented tool processes and HTTP responses. It exercises the real installer sequence, missing prerequisites, account/source/image/ownership boundaries, migration and rollout failure, public verification failure, lock retention, schema-incompatible rollback, and secret-free receipts. Separate API tests exercise schema confinement against disposable PostgreSQL. Gateway tests compare the public route list with the maintained API inventory and exercise authentication forwarding and private-route denial. Go tests validate signed controller observations and SkyPilot token/redirect handling. None is presented as live installation acceptance.

### Staging existing API adapters

The optional `api_adapters` environment mapping configures existing vault evidence
and IAM producer transports on **the API only**. Omission keeps the previous
manifest and installer path. This feature creates no key, Secret, IAM role, Gateway
registry or producer binding. See [API-ADAPTER-STAGING.md](API-ADAPTER-STAGING.md)
for the reviewed boundaries and verification limits.

To create the dedicated API producer identity in the same reviewed Terraform
apply, explicitly select [api_producer_role](API-PRODUCER-ROLE.md). Preserve that
desired configuration on subsequent upgrades. The installer verifies the saved
IAM plan and the applied live identity before changing the API service account.

The closed mapping requires `vault`, `dispatcher` and `verification`:

- `vault.url` must equal the selected `dispatcher.endpoint`; `vault.auth` must be
  `api-producer-iam`. Evidence uses renewable API workload IRSA credentials to sign
  the exact POST body for `execute-api`. Shared keys and direct Service evidence
  URLs are refused. `transport` retains the selected Gateway Service namespace,
  service, ports, selector and `security: reviewed-cluster-http` for the native
  worker network and health contract; it is not API evidence authentication.
- `dispatcher` contains the existing `endpoint`, `region`, `role_arn`, `api_id`
  and `stage`. The endpoint must exactly match that API Gateway invoke API/stage
  in the selected account's region. The dedicated role must trust only the
  management cluster OIDC and API ServiceAccount, and grant only POST invoke on
  the six controller-execution producer routes and `/internal/v1/credential-evidence`.
  Only the exact original three- or six-route policies can be upgraded to seven
  while retaining role identity and trust. Other role authorities require
  separate review and are refused by this installer.
- `verification` contains an existing `workspace_id`, `connection_id`,
  `credential_id`, `service` and `label`. The installation verification token must
  belong to a real user with the current workspace credential grant and the
  existing organization administration grant. The private metadata check uses
  that authenticated caller; the API IAM role never supplies human authority.

The existing execute command disables routing, refuses outstanding admitted or
active work, and rolls out the API in management mode with admission and dispatch
explicitly disabled. An isolated image contract check is not a production
capability verdict. The actual installed API must pass the original four composed
ports, workload STS identity, tenant producer readiness, live credential metadata,
management reads and a deliberately unapproved admission-refusal control. The
IAM evidence mode/endpoint/region and selected Service/role/profile/environment/release
are bound to a private receipt. Full mode activates only a fresh unchanged stage;
management-only mode stays disabled. Changed metadata or expired proof requires
verification again. Public routing still uses the existing publication fence.

An activation failure restores the same release's disabled API and independently
checks its internal management process; public routing stays disabled. This does
not promise uninterrupted management availability or cancel previously admitted
workers. Credential version proof is unavailable in the current evidence contract;
the receipt reports that limitation rather than inventing a version. Existing
broad API TCP443/5432 egress remains; API evidence uses HTTPS and receives no
additional direct Gateway HTTP egress. The native worker retains its selected peer. Cluster-specific denied-neighbor network evidence
and all behavioral tests still require remote CI and authorized live verification.

The rotation check negotiates Kubernetes `PartialObjectMetadata` with no full
Secret fallback. It does not request Secret `.data` or `.stringData`. Metadata
annotations can nevertheless contain legacy embedded values (for example a
`kubectl` last-applied annotation); they are received privately and discarded,
never logged or persisted. Only the Secret UID and resourceVersion enter the
receipt. Kubernetes still authorizes this operation through Secret `get` RBAC;
metadata negotiation is response minimization, not a separate RBAC capability.

### Optional native paid-worker source preparation

The default offline plan can include a closed `paid_worker` projection with a separate paid-worker image. It remains paused through KEDA’s pause annotation with a schema-valid positive maximum; activation preflight refuses before external tools because authenticated shared binding attestation is unavailable. See [native paid-worker preparation](PAID-WORKER-PREPARATION.md) for the exact input and remaining image/identity/schema/network gates. This is preparation only and does not change [DESIGN.md](../DESIGN.md)'s story acceptance or live evidence.

The separate [domain runtime preparation source](RUNTIME-PREPARATION.md) provides a reviewed-plan entry point for the dedicated queue and IAM roles. It is not connected to the installer until the foreground owner reviews and wires it; shared registry/Gateway/database authority and real binding proof remain independent prerequisites.

### Renew a provider authority as its installation owner

When a deployment update changes the installed binding, first review
`python -m installation.provider_authority --document SUCCESSOR.json --rotate-binding-from PREVIOUS.json`.
Binding rotation changes only the installed digest and generation (+1), including
for an expired active identity baseline. It retains the exact original expiry;
normal provider consumption still refuses expired authority. All live owner,
registry, role, policy, secret, boundary and installation checks remain required.
Apply only the reviewed successor with `--write` and preserve both documents.
Revoked records cannot be restored. Closed cleanup requires its own fresh permit;
binding rotation does not issue credentials or admit or resume paid work.

`python -m installation.provider_authority --document SUCCESSOR.json --renew-from PREVIOUS.json`
performs a read-only renewal review. Add `--write` to apply that exact successor
with a conditional generation update. Run with the original authorized operator
and management-cluster kube context. Preserve both private owner documents and
review/write receipts; never rewrite the predecessor document.

Renewal changes only `generation` (exactly +1) and `expires_at` (later than the
predecessor and no more than 24 hours from now). All identities, request/workspace,
permissions, provider role, secret version, boundary, and installed binding must
remain identical and pass the ordinary live owner checks. An expired active record
can be renewed explicitly; revoked records cannot be restored. Lost-response
retries are idempotent and concurrent updates refuse. Renewal does not approve a
workspace operation or reuse stale validation: validate the new authority generation
through the genuine beneficiary session before provisioning.


Deployment conflict diagnostics: `adp superplane deploy` reports the bounded
server reason returned with HTTP 409 in both terminal and JSON errors. Retain the
original operation and review that reason before retrying. This diagnostic does
not change authorization, consume an approval, or retry a request automatically.
