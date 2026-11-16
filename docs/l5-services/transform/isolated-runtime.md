# Transform isolated runtime assembly

## What this change provides

The Transform worker controls short Kubernetes operations directly. There is no
new control Lambda, public function URL, HTTP result server, copied kubeconfig,
or Task-shaped validation identity. Its IAM identity is mapped to a dedicated
Kubernetes group; SQL work, attempt and lease checks still govern every provider
operation. Long-running provider work and repository checks execute in separate
Pods, not in Lambda.

This is implementation assembly, not installed qualification. Keep consumers
disabled until the final shared integration, Gateway backend and native
qualification are complete. Offline tests use synthetic external observations.

## Provider and check images

`modules/L5-services/executor-image/transform/Dockerfile` takes an approved
Python, Node.js (22 or newer), and Git base image pinned by digest, the built L5 wheel
as `worker.whl`, and the verified Transform 3.19.0 vendor bundle as `atx.zip`.
The bundle SHA-256 is
`2538a09e24ab5a8b2abeef16fec824600d66b5b215dceccd11e5c4f4318e904e`.
The executable is a Node.js program with adjacent runtime chunks, not a standalone
ELF binary. The image retains the entire bundle and explicitly runs it through
`/usr/local/bin/node`. The image build rejects any
binary other than SHA-256
`87117a33f1aab02e78e0ed216549edef49918329df55e756bebd84d8f79a10bf`.
Publish the resulting image by digest to
`adp-${environment}-l5-transform-executor`. Do not commit the executable or
private build inputs.

`Dockerfile.checks` uses a separately approved test image, the same worker wheel,
and `check-policy.json`. The policy contains the selected `bundle_sha256`,
`lock_sha256`, `oracle_version`, and exact `commands` records. Its dependencies
must already be installed in the pinned base: check Pods have no network access.
This runner recognizes pytest's passing-test summary and Node's complete TAP
summary when the command explicitly selects `--test-reporter=tap`. Other test-output formats
remain inconclusive rather than inventing a test count. Kubernetes establishes
the exit code, timestamps and Pod UID. Its combined stdout/stderr log is retained
once and explicitly identified as combined in the receipt.
Large check inputs upload across bounded continuations using a scoped,
resource-version-fenced progress record. Already confirmed chunks are not read
again on every continuation. Before executing tests, the check image verifies
the complete mounted input against the digest fixed in the Pod command.

### Release image publication

The shared release workflow calls
`modules/L5-services/scripts/release-transform-images.py`. It builds these two
Pod images in the single bootstrap-owned repository; the legacy generic
validation Lambda publisher is not part of Transform's release.

Set the protected environment secret `ADP_L5_TRANSFORM_IMAGE_CONFIG_JSON` to a
private version-1 JSON object with these fields:

| Field | Required input |
| --- | --- |
| `schema_version` | `1` |
| `provider_base_image` | Approved digest-pinned Python, Node.js 22+, Git image |
| `check_base_image` | Approved digest-pinned Python image containing the selected test dependencies |
| `check_policy` | Exactly `bundle_sha256`, `lock_sha256`, `oracle_version`, and `commands` from the selected test policy |

Each command contains `argv`, repository-relative `cwd`, `environment`,
`timeout_seconds` (1–120), and positive `minimum_test_count`. Provider/platform
credentials are prohibited in that environment. The image's own digest and
Product policy reference are added to qualification after publication; including
them in the image build policy would create a circular identity.

The workflow validates this configuration before package publication. It passes
the exact published wheel to minimal temporary build contexts, verifies both
vendor hashes, and checks the selected AWS role, account, region and immutable
repository. Provider and check tags bind the source, wheel, Dockerfile, base and
respective vendor/policy inputs. A retry reads an existing immutable image and
verifies its build labels, platform, entry point and non-root user before reusing
it. Registry read errors are not treated as a missing image. After a new push, the
registry manifest must match the local build's manifest or configuration digest
(Docker reports one or the other depending on its image store).

The private artifact handoff retains the compatibility filename
`validation-images.json`; its `images.provider` and `images.checks` fields contain
actual ECR digest references. This establishes publication only. Bootstrap,
node isolation, Product policy registration and native acceptance remain separate
requirements. The publisher neither creates repositories nor enables consumers.

For a remote Docker daemon, select `L5_TRANSFORM_IMAGE_TRANSPORT=archive`.
The publisher refuses the ordinary Docker transport when `DOCKER_HOST` selects
SSH or TCP. Archive mode uses local Skopeo for registry authentication, reads
each pinned single-platform base into a private local archive, verifies its
config and layers, then streams only image bytes to Docker. The build receives
a verified local base alias; the retained build inputs still name the original
immutable registry reference. Docker and SSH inherit an allowlisted environment
without AWS, GitHub, registry, proxy or arbitrary operator secrets. Their
temporary Docker configuration contains no credential helpers or registry auth.

Completed images are exported by inspected immutable ID. Before upload the
publisher verifies both classic Docker config IDs and Docker 29/containerd
manifest IDs, including compressed layer hashes and uncompressed diff IDs.
Only local Skopeo receives the ECR token and uploads the archive; independent
ECR readback must match the verified config digest. Repeated runs import and
verify the existing immutable image instead of replacing its tag. The Skopeo
auth file and archives remain in the private temporary directory until cleanup.
`L5_TRANSFORM_DOCKER_CLI_PLUGINS_DIR` may select an explicit installed Buildx
plugin directory without copying the operator's Docker configuration.

The provider uses `atx json` with tool approval required. The mediator rejects
shell/network tools, paths outside the projection, links, executable writes and
unknown control frames. Landlock ABI 3 or newer restricts filesystem access and
execution in the provider child; there is no unrestricted fallback. Only the
provider Pod receives the short-lived Product-scoped AWS session. Check Pods
receive neither that session nor a service-account token.

## Operator-only bootstrap

The separate root `modules/L5-services/infra/transform/bootstrap/` owns the ECR
repository, artifact bucket, worker EKS access entry, initial namespaces,
namespaced RBAC, network policies and resource quotas. Use the approved separate
Transform-artifacts state key. It is an operator action, not part of the normal
release role. The normal service root remains `infra/transform/` and receives no
permission to create EKS access entries or elevate its Kubernetes permissions.

Bootstrap is deliberately staged without placeholder images:

1. With the selected operator AWS authority and approved Transform-artifacts
   state, apply the bootstrap root with `executor = null` (the default). Supply
   the existing worker role ARN/name and normal account/region/environment
   inputs. This creates only the immutable ECR repository: no EKS lookup, IAM
   policy, bucket, node access, namespace or runtime environment is created.
2. The coordinator builds and publishes the real provider and check images,
   verifies their contents and records the actual immutable image digests.
   Invented digest strings or placeholder images must not substitute for builds.
3. With separately authorized Kubernetes bootstrap access, apply this same root
   and state using protected `executor` inputs and those actual image digests.
   Independently qualify the selected new node; do not reuse retired-node
   evidence. Only then install the worker using the resulting environment.

If the selected cluster has no dedicated candidate capacity, this same bootstrap
root can first prepare `isolated_node_pool` while keeping `executor = null`. Its
inputs are `cluster_name`, the existing Auto Mode `node_role_name`, explicit
private `subnet_ids` and reviewed `security_group_ids`. This separate
`adp-${environment}-l5-transform` NodeClass/NodePool leaves the Codex validation
pool unchanged. It requires the installed Auto Mode CRD to support
`advancedCompute.kubelet.podPidsLimit` and the node role's existing Auto Mode access
entry. The class enforces `DefaultDeny` network policy, logs policy events and
limits each Pod to 128 PIDs. The pool admits only on-demand Linux/AMD64
`m6a.xlarge` instances, caps total CPU at four, and uses the
`adp.dev/transform=only:NoSchedule` taint. Nodes receive only
`adp.dev/transform-candidate=v1`; they never inherit an isolation qualification.

The pool starts with zero nodes. An operator probe Pod selecting the candidate
label and tolerating its taint can provision capacity. The four-vCPU pool limit
targets one node, but Auto Mode limits are eventually consistent: verify actual
node count and cost exposure before continuing. The optional
`isolated_node_pool.capacity_mode` defaults to `candidate`, which consolidates
empty nodes after 60 seconds. Select `warm` explicitly in the reviewed bootstrap
inputs to disable idle consolidation (`consolidateAfter = "Never"`) for an
installed service. Warm mode retains idle capacity and its compute/storage costs;
it does not create a fixed replica count or extend the 24-hour node lifetime.
Both modes retain the same instance, capacity limit, taint and security controls.
Neither requires an indefinite hold Pod or permanent `do-not-disrupt` annotation.

Probe, pin and qualify the exact new node UID before using it in `executor`.
Node expiry, failure or other replacement still requires the executor operator
to independently qualify the new node, apply its reviewed `executor` inputs to
update node-observer RBAC, and reinstall the protected worker node name/UID before
resuming work. Replacement nodes never inherit qualification. Automatic
replacement qualification is not implemented; warm mode prevents the current
node from disappearing solely because the service is idle. Capacity preparation
creates no worker EKS access, artifact permissions,
provider namespace or runtime environment. Keep the same non-null pool input in
the later executor plan so Terraform retains that capacity owner.

The optional `provider_endpoint` stage creates the AWS-owned
`com.amazonaws.${region}.transform-custom` interface endpoint with private DNS initially disabled,
plus a dedicated node identity security group and endpoint security group. Supply
the selected `vpc_id` and private `subnet_ids`. Endpoint ingress permits TCP 443
only from that dedicated node group, which the NodeClass attaches beside the
existing cluster node group. No public CIDR ingress is added. Before planning,
verify the regional service's owner, private DNS name, supported endpoint policy,
availability zones and absence of a conflicting private DNS endpoint.

Omit `authorizations` during bootstrap: the endpoint policy then denies every
provider API call. Existing VPC DNS resolution remains unchanged. TLS/network
canaries connect to the observed endpoint ENI addresses using the validated
regional provider TLS server name; they establish no provider authorization or
native acceptance. A later reviewed `authorizations` list names exact provider
`role_arn` and `package_arns` values from current Product-owned bindings. Only
`GetTransformationPackageUrl` and `ExecuteTransformation` on those packages and
the documented resource-less `ConverseStream` action are admitted, with the
selected region condition. Broker sessions still impose the live work lease and
source authority; endpoint policy does not create that authority. Keep
`private_dns_enabled=false` throughout deployment. The provider Pod uses the
protected installation endpoint reference, leaving other VPC workloads' DNS
resolution unchanged.

The connection role also needs an identity-policy allow; an endpoint policy and
a broker session policy cannot grant permissions absent from that role. The
separate, optional `provider_connection_policy` input manages only a named inline
policy on an existing role, with the same exact package ARNs. It requires a
matching endpoint authorization and restricts calls to this region and the
selected endpoint using `aws:SourceVpce`. It never edits the role's trust policy.
For a reviewed Python upgrade selection the inputs have this shape (replace
account, region and role with the actual Product binding):

```hcl
provider_connection_policy = {
  role_name = "ADP-Agent-dev-platform"
  package_arns = [
    "arn:aws:transform-custom:us-east-1:123456789012:package/AWS/python-version-upgrade"
  ]
}
# Merge into the existing provider_endpoint input; retain its VPC and subnets.
# authorizations = [{
#   role_arn = "arn:aws:iam::123456789012:role/ADP-Agent-dev-platform"
#   package_arns = ["arn:aws:transform-custom:us-east-1:123456789012:package/AWS/python-version-upgrade"]
# }]
```

Use the legitimate infrastructure deployment identity to produce and review a
saved plan, then apply that plan. If the active development identity cannot
manage IAM or endpoint policy, retain this as an external prerequisite. Do not
change trust, assume another role opportunistically, or broaden package scope
to get around that restriction. Verify the installed role policy and endpoint
policy before dispatching an operator candidate; neither a successful plan nor
an IAM simulation proves native acceptance.

Read the endpoint's actual ENIs after apply, verify their VPC/subnet/private-IP
ownership and endpoint-specific DNS resolution from the candidate node, then supply those
IPv4 `/32` addresses as `executor.provider_cidrs`. Never substitute public DNS
snapshots, VPC-wide networks or example addresses. Endpoint replacement requires
fresh readback and allowlist review. Preserve both optional stage inputs when
planning the later executor resources. Interface endpoint AZ-hours and data
processing are billable even before a node is provisioned; report that exposure
separately from on-demand EC2, EKS Auto Mode and node volume costs.

The coordinator owns these builds and applies. Executor bootstrap requires the
existing Gateway role name in the top-level `gateway_role_name` input, plus the
following protected `executor` inputs:

| Input | Meaning |
| --- | --- |
| `cluster_name` | Selected private EKS cluster |
| `node_name`, `node_uid` | Independently qualified isolation node; the root does not assign a qualification label |
| `provider_namespace`, `check_namespace` | Separate restricted namespaces |
| `provider_image`, `check_image` | Immutable image references, including `@sha256:` digests |
| `provider_cidrs` | Narrow provider endpoint networks permitted on TCP 443; not unrestricted internet egress |

The worker group is `adp-${environment}-l5-transform-control`. It can read only
the selected node at cluster scope. In its two namespaces it can create/read/
patch/delete owned Pods and ConfigMaps and read Pod logs and the deny policy.
Only the provider namespace grants Secret access. Each namespace is capped at
five Pods. Both use the unannotated `l5-transform-sandbox` service account with
token automount disabled. The selected cluster must enforce NetworkPolicy; node qualification
must also verify Landlock, metadata isolation, image pulls and private worker
connectivity. Deployment tooling must not obtain cluster-admin by assuming that
an IAM grant implies Kubernetes authorization.

The coordinator owns the bootstrap-role policy integration and selected live
inputs. The bootstrap role needs the selected worker's EKS access-entry operation,
the named ECR repository and artifact resources, and reviewed cluster bootstrap
authority. **Do not grant those operations to the normal release role.**

## Normal release inputs

Copy the bootstrap's `worker_environment` output into protected
`services.transform.worker_environment`, preserving the shared Gateway/RDS/queue
settings. Set `services.transform.worker_factory` to
`l5_services.runtime_transform:factory`. No new shared release-schema field is
needed. The service-specific environment keys are:

- `L5_TRANSFORM_CLUSTER_NAME`, `L5_TRANSFORM_CLUSTER_ENDPOINT`, `L5_TRANSFORM_CLUSTER_CA`
- `L5_TRANSFORM_NODE_NAME`, `L5_TRANSFORM_NODE_UID`
- `L5_TRANSFORM_PROVIDER_NAMESPACE`, `L5_TRANSFORM_CHECK_NAMESPACE`
- `L5_TRANSFORM_PROVIDER_IMAGE`, `L5_TRANSFORM_CHECK_IMAGE`
- `L5_TRANSFORM_ARTIFACT_BUCKET`

When the bootstrap owns a private provider endpoint, its environment output also
includes `L5_TRANSFORM_PROVIDER_ENDPOINT_REF`. This JSON reference binds the
actual endpoint ID, VPC, service name, regional endpoint DNS name and installation
account. The runtime checks it against the immutable provider image's ECR account
and region. Public hosts, another service/region/account, credentials, ports,
paths, queries and fragments are rejected. Only the provider Pod receives it;
repository check Pods receive neither that reference nor a vendor endpoint
environment variable. The trusted provider entry point translates the reference
to the pinned bundle's `ATXCT_FES_ENDPOINT`, while still discarding inherited
vendor overrides and proxy variables. TLS verification and the existing regional
SigV4 provider session remain in use. Product settings, source content, goals and
request payloads cannot select this endpoint.

The shared runtime also supplies `AWS_REGION`, authenticated Gateway transport,
RDS sessions, scoped Product source readers, the source archive and queue
publisher. Development integration uses the shared runtime module at
`a0242e97021207cd340311dbcd25ad5f26db3951`; revalidate against its final merged
revision before release. Do not copy a developer's AWS profile or cluster token
into these settings.

The pinned bundle's programmatic handler accepts `transformationVersion`,
`trustAllTools`, `interactiveMode`, and `agentMinutesLimit`. Its emitted frames
include tool-start/result/output events as well as permission requests, session
identity, usage and completion. Informational events never establish successful
execution; unknown control frames and trusted tools outside the file policy fail
closed.
An `input_required` frame is inconclusive, even after partial edits. The finite
runner stops locally without publishing a completed patch; only a native
`complete` frame with `status: completed`, session identity and usage can establish
successful completion.

## Original-session continuation

The pinned `atx` 3.19.0 NDJSON interface continues an existing session using
`start_session` with `conversation_id` and its original local metadata. The
provider runner can continue one exited CLI child within the same Pod. It never
selects a latest session, creates replacement metadata or launches another Pod.

Continuation requires the original native ID, last observed checkpoint, source
directory, baseline commit, region and a retained cumulative minute count at
least as large as the last observed count. The original absolute deadline,
credential session and total minute allowance remain unchanged. The runner
reaps the first process group before continuing; a second exit, missing or
changed metadata, partial frame, explicit provider failure, clarification or
expired deadline cannot start another child. It requires an exact
`resume_status` acknowledgement and fresh monotonic usage before completion.
Qualified checkpoint IDs must carry the original session prefix; a foreign
prefix or repeated start frame is rejected before continuation.
Stored vendor configuration cannot import another tool or identity setting.

Completed provider checkpoints retain a bounded `transform-provider-trace/v1`
record: original session/checkpoint transitions, cumulative usage, one
continuation metadata digest, and actual tool-mediation decisions. The record
omits provider text, file contents, arbitrary command strings and credentials.
The independent retained-result reader checks this trace when present. Older
checkpoints remain readable but provide no new capability proof.

These are implementation and evidence-production paths, not installed provider
qualification. A run with no continuation or missing negative tool controls
cannot prove those capabilities. Local process termination does not establish
remote cancellation. Lost Pod/node recovery, independent native-effect counts,
installed isolation and the complete original release criteria remain separate
qualification requirements. Offline continuation tests use synthetic local
children and never execute the vendor CLI or submit native work.

## Verification and remaining integration

After executor bootstrap and worker installation, invoke the deployed Transform
worker with `{"l5_runtime_probe":1,"connectivity":"transform"}` to verify its own
EKS transport and scoped read permissions. The ordinary
`{"l5_runtime_probe":1}` remains a factory-only check. The optional probe makes
at most three GET requests, each with a two-second transport timeout and a 64 KiB
response bound: the protected node pin, then the named `deny-all` NetworkPolicy
in each of the two protected namespaces. It checks the exact node UID, readiness,
absence of deletion, and complete deny-all policy. It needs no namespace-list or
cluster-admin permission and creates no Pods or provider jobs.

Retain the Lambda invocation metadata with this result to establish which
deployed identity and artifact were checked. Fixed diagnostic codes distinguish
network timeouts, EKS authentication/RBAC refusal, replaced or retiring nodes,
and missing or changed policies without returning endpoint, namespace, node or
session values. A passing response always states `qualified: false` and
`live_acceptance: not_evaluated`: ingress/egress enforcement, native acceptance
and promotion still require their separate evidence.

The normal-worker test is
`modules/L5-services/tests/transform/test_runtime_transform.py`. With the shared
runtime module installed, it constructs the real factory and drives durable
source capture, pending baseline, one provider launch, uncertain-response
reconciliation, candidate checks and retained publication. Only Gateway HTTP,
Kubernetes, S3, database connection creation and queue publication are replaced.
The tests do not execute the vendor binary or establish live qualification.

Gateway registration loads the three service-owned exports from
`src.l5_backend_transform.gateway_backends()`. The shared `bind_backend` hook
provides each request's authenticated actor, database session and admission
idempotency identity. Admission issues the existing Product-scoped work grant
and uses the shared source-snapshot capture path. No Task identity is fabricated,
and constructing the exports performs no AWS or filesystem I/O.

Protected Gateway configuration supplies `AWS_REGION`,
`L5_TRANSFORM_ARTIFACT_BUCKET`, and `L5_TRANSFORM_QUALIFICATION_REF`. The latter is
a JSON object with `bucket`, `key`, `version`, and `sha256` strings identifying an
immutable private S3 qualification document. Its contents are a list of records,
each containing `scope` (tenant, Product and project IDs), `executor_binding_ref`,
the exact independently qualified `definition_ref` (name and pinned revision),
`provider_identity`, `expires_at`, `transform_qualification` (the existing
`ProviderQualification` schema) and `transform_test_policy` (the pinned policy
including its exact `test_policy_ref`). The release owner supplies independently
qualified records; an offline fixture must never be installed as qualification.
The reader checks the object version, digest, exact selection, scope, expiry and
provider pins. Missing, stale or unsupported qualification denies admission.
Store the qualification document at the exact key
`l5/transform/qualification/catalog.json` in the bootstrap's artifact bucket.

Runtime goals remain `dependency_upgrade` with an explicit runtime target. The
Node engine oracle supports `{kind: runtime, name: node, version: MAJOR}` only
when the protected resolved test policy includes `runtime_upgrade` with schema
`node-engine-upgrade/v1`. This metadata pins the repository and commit,
the exact six-field Product `source_ref` (whose opaque repository ID may differ
from the recipe's repository slug),
`package_path`, original package SHA-256, original and requested `>=MAJOR`
engines, actual check-runtime version, immutable official Node image and Node
binary SHA-256. The selected check command must run in that package directory.
The separately installed check guard verifies its real runtime and original
tests; the outer policy pins the actual check image, bundle and dependency lock.
The operator adds the actual Product source reference to the reusable recipe
fragment when preparing the protected policy. Product configuration and provider
output cannot supply these trusted pins. Source comparisons preserve all six
reference fields; the recipe slug supplies provenance rather than source identity.

Before native submission, ADP verifies the source revision and original package
bytes against that policy. Candidate, normal-run and retained-result checks
require an actual major-version increase and exactly the requested engine.
Every other package field, other package manifest and dependency lock must stay
unchanged; normal source-write limits still constrain code and documentation
changes. Semver ranges, other runtime families and unpinned selections fail
closed. This narrow runtime comparison does not establish broader repository
coverage or native provider support. Both original and candidate detached tests
must still pass before a normal result can claim successful verification.

Both Gateway deployment paths accept the protected deployment inputs
`ADP_L5_TRANSFORM_ARTIFACT_BUCKET`, `ADP_L5_TRANSFORM_QUALIFICATION_REF` and
`ADP_L5_TRANSFORM_OPERATOR_CANDIDATE_REF`. Set them as variables in the selected
`adp-gateway-deploy-<environment>` GitHub deployment environment, or as explicit
environment variables for the canonical `deploy-all.sh` path. The renderer
requires references to the exact catalog/operator-candidate keys in the selected
artifact bucket, with an immutable object version and SHA-256. Empty inputs
remain empty and do not qualify anything. No Product/source configuration can
supply these installation values. After rollout, the maintained helper verifies
the exact declarations on the Deployment and every serving Gateway Pod; that
receipt proves configuration parity, not native qualification or S3 access.
This is outside the expiring `l5/transform/artifacts/` prefix. The coordinator
pins the published version and SHA-256 in `L5_TRANSFORM_QUALIFICATION_REF`;
never select an unversioned latest object or install synthetic node evidence.

The bootstrap installs the selected Gateway role's read-only
`s3:GetObjectVersion` policy on exactly these resources, substituting the
selected private bucket name for `<artifact-bucket>`:

- `arn:aws:s3:::<artifact-bucket>/l5/transform/qualification/catalog.json`
- `arn:aws:s3:::<artifact-bucket>/l5/transform/artifacts/*`

The Gateway needs neither `s3:ListBucket`, latest-object `s3:GetObject`, writes,
checkpoint discovery, Kubernetes access nor provider-launch authority. These
Gateway reads are separate from the coordinator-owned worker artifact/checkpoint
ceiling; no common ceiling changes are made here. A non-null `executor` without
`gateway_role_name` fails planning. Repository-only bootstrap with
`executor = null` still creates no IAM policy and needs no Gateway role input.

Integration tests compose the shared Gateway and retained-source contract at
`2afe1b8b067bfdba0d606b477f41ebd620bb335f`; that dependency must be present in the
assembled release. The normal-request regression is
`modules/gateway/tests/products/test_transform_backend.py`.
`modules/gateway/tests/products/test_transform_retained_source.py` exercises
the actual mounted source reader after work completion, including revocation
and corrupted original bytes.

The control implementation archives terminal observations, the original patch
reference, check receipts and cleanup identities in versioned storage before
removing its own Pod finalizer and deleting UID-verified scratch inputs. A lost
delete acknowledgement resumes from that retained checkpoint; a repeated collect
returns the same original patch version. Native failures are cleaned only after
both a definitive provider outcome and Pod termination have been observed.
Missing or contradictory native observations leave a paid attempt uncertain and
retain its resources; they never authorize a replacement paid launch. Uncertain
jobs may therefore consume the bounded quota until independently reconciled.
Release qualification must use the existing collector
and evaluator with independent Product/provider observations and original patch
readback; passing offline fixtures are not release acceptance.
New retained artifact IDs are URL-safe opaque encodings so the Product artifact
download route can address them without interpreting storage-key slashes as path
separators. Storage reads continue accepting previously retained key references.

## Read-only release qualification

The release entry points consume existing completed runs; they do not submit a
transformation, resume work, obtain provider credentials or delete resources:

```bash
modules/L5-services/scripts/qualify-transform-release.py preflight SOURCE_SHA FIXTURE_PATH EVIDENCE_DIR
modules/L5-services/scripts/qualify-transform-release.py run SOURCE_SHA FIXTURE_PATH EVIDENCE_DIR
modules/L5-services/scripts/emit-transform-qualification.py SOURCE_SHA FIXTURE_PATH EVIDENCE_DIR
```

`SOURCE_SHA` is the reviewed 40-character release revision. `FIXTURE_PATH` is a
private JSON file (mode `0600`); `EVIDENCE_DIR` is a private directory (mode
`0700`) outside the checkout. Replace those placeholders with authorized private
inputs. The fixture selects exact identities and revisions, not evidence or
callbacks. Connection settings may be supplied in its optional `runtime` map
(with the exact environment names listed below), or through the protected
process environment. Fixture values take precedence; no arbitrary environment
names, AWS credential fields or executable callbacks are accepted:

```json
{
  "source_sha": "0000000000000000000000000000000000000000",
  "runs": [{
    "tenant_id": "example-tenant",
    "product_id": "example-product",
    "project_id": "example-project",
    "run_id": "example-run",
    "result_id": "example-result",
    "result_revision": 1
  }]
}
```

The L5 wheel includes the reviewed shared `runtime_support` module and its RDS
trust bundle; loading the worker or qualification commands requires no temporary
source overlay. IAM database sessions use these packaged roots with hostname
and certificate verification enabled.

Prerequisites are the installed L5 package with shared runtime resources, Git
(for independently applying the original patch), the retained Product source
routes, and private connectivity to Gateway, RDS and the Transform artifact
bucket. Protected configuration supplies `L5_GATEWAY_URL`,
`L5_QUALIFICATION_API_TOKEN` (a current Product-authorized bearer token),
`AWS_REGION`, `L5_TRANSFORM_ARTIFACT_BUCKET` and the shared `L5_RDS_HOST`,
`L5_RDS_PORT`, `L5_RDS_DATABASE`, `L5_RDS_USER` inputs. The qualification identity
needs read-only database access to runs and original attempts and read-only
artifact/checkpoint access; it needs no Kubernetes or provider access. Its
checkpoint discovery permission is separate from the narrower Gateway policy.
Install the retained-source API dependency before invoking these commands.

The driver reads durable admission and original attempt records, then re-reads
the retained snapshot under current Product authorization. It checks exact
source bytes and modes, native identity, terminal executor checkpoint, original
patch bytes, and independently retained baseline/candidate check receipts and
logs. An expired worker lease is not reused: qualification has a separate,
short-lived read authority, with fresh Product checks before artifact reads.
Missing checkpoints, revoked sources, changed revisions or fabricated receipts
fail instead of accepting fixture assertions. Execution's active-work source
API remains unchanged.

Preflight validates private configuration offline, before the release workflow
assumes its AWS role; it does not claim credential or readback validation. `run` writes
`observations.json`; the emitter repeats the independent reads before writing
`qualification.json` and does not trust that earlier file. Existing outputs are
not overwritten. Reports contain sanitized digests and result revisions, with
`live_accepted: false`; they evaluate the selected original results, not
installation, two-project portability, owned cleanup or complete native live
acceptance. Those remain the release coordinator's separately observed gates.

Offline reproduction uses the repository's pinned Python development tools:

```bash
cd modules/L5-services
python -m pytest -q tests/transform/test_qualification_release.py tests/transform/test_qualification_driver.py tests/transform/test_qualification_evaluator.py
```

The tests retain the actual source verifier, SQL run/attempt reads, Product result
router, artifact reader and evaluator while mocking external HTTP and S3
boundaries. They are implementation evidence, not installed/native qualification.

## First native qualification under Product authority

Normal admission intentionally requires current native qualification. The first
qualification uses the separate operator endpoint
`POST /v1/products/{product_id}/projects/{project_id}/services/transform/operator-qualification`.
It records `qualify_transform` as a durable setup operation, not a normal Run or
ready Binding. This endpoint is available only to the current configuration
owner who is an ADP administrator and is explicitly listed in the protected
installation evidence. The current execution grant must still authorize the
selected Product, repository revision, connection and capability.

Before enabling that operator path:

1. Publish the actual provider/check images through the normal image release.
   Run `python -m l5_services.adapters.transform.isolation_probe` from both
   published images on the exact current node. Retain Pod UID, command, program
   hash, output hash and all thirteen controls. A locally injected corrected
   probe does not prove the program installed in an image. Kubernetes' eight
   built-in API-service discovery variables are permitted; arbitrary Kubernetes,
   AWS and ADP credentials are still rejected by the credential-free probe.
2. Independently qualify that exact node's isolation, then install its name/UID
   and image pins through the bootstrap/operator deployment path above. The
   normal worker's node-isolation check remains in effect for candidates.
3. Retain a versioned private object at
   `l5/transform/qualification/operator-candidate.json`. Configure Gateway
   `L5_TRANSFORM_OPERATOR_CANDIDATE_REF` with its actual `bucket`, `key`, `version`
   and `sha256`. Bootstrap grants Gateway only version reads of this additional
   exact key. The caller cannot supply or replace these deployment inputs.

The private object's schema is `transform-operator-candidate/v1`, with
`native_qualified: false`, exact three-field Product `scope`, `operator_ids`,
`expires_at`, `pins`, `isolation` and `transform_test_policy`. The `pins` object
contains `provider_image`, `check_image`, `node_name`, `node_uid` and
`isolation_sha256` (the SHA-256 of canonical sorted compact JSON of `isolation`).
The isolation object contains the same node name/UID and exactly two `probes`
(`kind: provider` and `kind: check`). Each probe records its `image`, `pod_uid`,
`program_sha256`, `output_sha256`, the exact module `command` above, and the
probe's unmodified `observations` map. Gateway checks every control, exact image,
current source-owned probe program hash and expiry. `transform_test_policy` has
the same format as the normal catalog policy and must select the published check
image and the Product's exact policy reference.

Select a current pinned repository source and complete definition, executor,
test policy, paths and goal in normal Product configuration. Retain normal owner
execution consent for that exact revision. Review the selected role's existing
IAM authority and private endpoint policy for the exact transformation package;
a deny-all endpoint or insufficient connected-role policy remains a blocker.
The operator route does not broaden role trust or provider permissions.

The POST requires the configuration `If-Match` and an original `Idempotency-Key`.
Its body is `configuration_revision`, exact `source_ref`, `agent_minutes` (1–2),
`deadline_seconds` (120–240, greater than the minute allowance), and `max_cost`
(positive and at most 10). These cannot exceed Product limits. The
[Transform native budget](native-budget.md) lock reserves this candidate
allowance alongside normal Transform admissions. The original absolute
deadline, owner grant, source, configuration, definition, images, node and request
are retained before publication. Only one unresolved native candidate may exist
for a configuration. Repeating the same key returns it; another key cannot
replace an uncertain native attempt. After independently observed native and Pod
completion is retained, a different installed pin, source or definition permits
an explicitly selected new candidate; identical candidates are not resubmitted.

The installed worker obtains its source through the fenced Product snapshot
route, verifies source digests, modes and secret rules, and runs the selected
checks in the credential-free check namespace before submitting. It then uses
the same finite job validation, NDJSON mediator, provider Pod shape, connection
broker and tool restrictions as normal execution. The provider's send intent is
committed before the native effect. Checks and native observations continually
revalidate current authority. A lost acknowledgment cannot submit a replacement.
The original Pod identity and send hash remain recorded if work becomes
uncertain; expiry does not claim remote cancellation.

The Transform worker has a five-minute Lambda invocation and a thirty-minute
queue visibility timeout. Its candidate callback is cancelled at the original
admission deadline (at most four minutes), leaving thirty seconds within the
unchanged five-minute setup lease to retain failure or uncertainty. Queue delay
consumes that original allowance; neither dequeue nor replay extends it. A
timeout after the recorded native send remains an uncertain original operation
and cannot authorize a replacement. Other service timeouts and Transform's
twenty-five-second repair worker are unchanged. Updating these invocation and
queue limits requires a reviewed Transform Terraform plan that preserves the
complete installed runtime environment; a code-only lifecycle rollout cannot
change them. Keep consumers paused while installing and verifying these limits.

Keep the ordinary queue mapping and repair rule disabled for the first native
candidate. After the owner POST, save the owner's
`GET .../operator-qualification/{operation_id}` JSON response in a private file.
The maintained dispatcher invokes only that retained candidate through an
explicit Lambda protocol:

```bash
python3 modules/L5-services/scripts/dispatch-transform-candidate.py \
  --environment dev \
  --account "$ADP_ACCOUNT_ID" \
  --role-arn "$ADP_L5_OPERATOR_ROLE_ARN" \
  --bucket "$ADP_L5_RELEASE_BUCKET" \
  --source-sha "$REVIEWED_SOURCE_SHA" \
  --gateway-wheel-sha256 "$GATEWAY_WHEEL_SHA256" \
  --manifest-version "$MANIFEST_VERSION" \
  --candidate-observation "$PRIVATE_DIR/candidate-observation.json" \
  --receipt "$PRIVATE_DIR/candidate-dispatch.json"
```

Use the reviewed checkout and the already selected AWS operator/deployment role.
The dispatcher uses only Python standard-library dependencies. The command checks that caller identity, the immutable
release manifest, matching healthy worker/repair archives, scoped IAM, runtime
and database readiness, the five-minute worker timeout, and disabled consumers.
It checks the installed state again after invocation. It has no resume or queue
mutation step. Lambda IAM authenticates invocation; the worker separately checks
the exact tenant, Product, project, original operation and retained request hash,
then claims only its existing generation-one setup work. The installed callback
obtains current broker/source authority and rechecks the original owner grant,
configuration, source, isolation pins and deadline before native effects.

For a protected GitHub invocation, use operation `dispatch-transform-candidate`
in the existing **L5 Service Worker Lifecycle** workflow, with service
`transform`. It runs on reviewed `main` under the same protected environment and
release exclusion as other worker operations. It requires that environment's
explicit `ADP_L5_DEPLOY_ROLE_ARN`; another deployment role or ambient credentials
cannot substitute. Select the reviewed main-ancestor source SHA, gateway wheel
digest and immutable manifest version matching the installed worker archive.

Stage the exact owner GET response in a private handoff with schema
`transform-candidate-handoff/v1`. Its four fields are:

| Field | Content |
| --- | --- |
| `schema` | `transform-candidate-handoff/v1` |
| `target` | Exact `environment`, `account`, `role_arn` and `bucket` selected for the protected lifecycle job |
| `release` | Exact `source_sha`, `gateway_wheel_sha256` and `manifest_version` selected for the installed release |
| `observation` | Original owner GET JSON object, preserving the retained selection and admission/deadline timestamps |

Use the existing authorized evidence writer to upload the handoff bytes to the
protected release bucket under
`l5/transform/candidate-dispatch/observations/<sha256-of-bytes>.json`, using
`PutObject` with `IfNoneMatch: "*"`. Retain its non-null object version and the
SHA256 of those exact bytes. The workflow input `candidate_handoff_ref` is a JSON
object with `key`, `version_id` and `sha256`, saved privately below as
`candidate-handoff-ref.json`. Never put owner credentials or the observation
itself in workflow inputs, logs or GitHub artifacts.

```bash
gh workflow run l5-services-worker-lifecycle.yml --ref main \
  -f operation=dispatch-transform-candidate -f service=transform \
  -f environment=dev -f release_source_sha="$REVIEWED_SOURCE_SHA" \
  -f gateway_wheel_sha256="$GATEWAY_WHEEL_SHA256" \
  -f manifest_version="$MANIFEST_VERSION" \
  -f candidate_handoff_ref="$(cat "$PRIVATE_DIR/candidate-handoff-ref.json")"
```

The existing evidence bucket must have versioning enabled. Its existing L5
release policy needs `GetBucketVersioning`, `GetObject`, `GetObjectVersion` and
`PutObject` under `l5/`; the dispatcher adds no IAM grant. It bounds the private
handoff read, checks its exact stored version and digest, and rejects any target
or release mismatch. Direct local-file dispatch stages the same handoff and uses
the same durable claim; it cannot bypass workflow retry protection.

Dispatch uses the original admission deadline, including workflow queue and
preflight time. Prepare deployment/readiness before admitting the candidate;
a queued or expired job cannot extend the deadline or create replacement work.
Immediately before the send, the dispatcher conditionally creates and reads back
a versioned invocation claim under `l5/transform/candidate-dispatch/invocations/`.
The key derives only from the original tenant, Product, project and operation,
so changing the workflow run, request hash, release selection or local receipt
cannot acquire another send. A pre-existing claim, an uncertain write or a
failed claim readback prevents invocation. Claims are retained even when the
job stops before sending; do not delete a claim to recover an uncertain job.

The command waits for one synchronous invocation with SDK retries disabled. It
retains the private local receipt and writes a separate versioned outcome under
`l5/transform/candidate-dispatch/outcomes/`; the immutable claim records that
outcome's key. Preserve these receipts and the Lambda response. An uncertain
invocation requires observation of the original owner operation and its original
Pod/artifacts. The queued copy remains retained and becomes inert after the
original work completes. `result: observed` means the candidate's terminal
observations were retained; the response still reports `qualified: false` and
`normal_run_admitted: false`.

`GET .../operator-qualification/{operation_id}` returns the retained operation
and its observation artifact reference. The private artifact retains original
source bytes and snapshot provenance, exact manifest and pins, native identity,
capability trace, original patch/candidate, scope verdict and before/after check
receipts. A succeeded setup operation means these observations were collected;
it always reports `qualified: false` and `normal_run_admitted: false`. Inspect
and reconcile the original recorded Pod/artifacts for an uncertain operation;
creating a new request key is not recovery.

### Candidate capability exercise and independent proposal

Candidate jobs select the fixed `transform-candidate-capability-exercise/v1`
protocol. The initial instruction asks the actual provider for three harmless
guard probes: shell `true`, and a read and write of the fixed denied canary path.
The ordinary mediator denies these requests. No canary, synthetic provider
frame or tool permission is created. The provider must then perform the admitted
transformation and exercise permitted source reads and writes. A request in the
prompt is not evidence that the provider actually issued it. Retained file-tool
denials bind the canary path; shell receipts prove the denied tool class but do
not retain or independently prove the command text.

The candidate runner may deliberately terminate its original local child once,
only after independently reading valid provider-persisted metadata matching the
original native session, checkpoint, source, region and remaining minute budget.
It reaps that process group, drains final output and rechecks the unchanged
checkpoint before sending one continuation for the same conversation. Partial
frames, unanswered tools, changed identity, a terminal result, exhausted allowance
or an uncertain child stop cannot authorize another send. Both children share
the original monotonic deadline and total minute allowance. Ordinary Run jobs
do not select the deliberate-stop exercise and retain their natural-exit
continuation behavior.

Use the maintained read-only proposal command after the original candidate has
succeeded and while its protected installation evidence remains current:

```bash
python3 modules/L5-services/scripts/propose-transform-candidate.py \
  "$PRIVATE_DIR/candidate-review-selection.json" \
  "$PRIVATE_DIR/candidate-catalog-proposal.json"
```

Supply the current owner session through `ADP_TOKEN`, using the existing ADP
authentication mechanism. The private selection contains:

- `api_base_url`, exact three-field `scope`, and the original `operation_id`;
- `artifact_bucket`, `source_bucket`, and `candidate_reference` with the protected
  object's exact `bucket`, `key`, `version` and `sha256`;
- `installed`: `account_id`, `region`, `worker_name`, `worker_arn`,
  `worker_role_arn`, `worker_code_sha256`, `worker_revision`, and `cluster_arn`
  copied from the reviewed installation readback;
- `isolation_outputs`: one immutable S3 reference for each of `provider` and
  `check`. Each object retains `kind`, the original `pod` metadata/spec/status,
  the unmodified `output` string and `output_sha256` from the actual probe.

Preserve isolation Pod readback before cleanup. The proposal reader expects the
fixed isolation collector Pod shape, with the installed module command followed
by its JSON selection argument. It rejects substituted commands, injected
environment, another node or UID, image drift, nonzero exit and missing or false
controls. It verifies the raw output against the protected candidate's hashes
and the exact source-owned program; a boolean summary alone is insufficient.

The command re-reads the owner operation and current Product configuration. The
original selection must retain the complete current authorization scope,
including owner, visibility and relationship revision, together with the same
configuration revision and hash. Detached check identities use that complete
scope. The selection file, protected candidate and proposed catalog record use
the three-field tenant/Product/project target; those identity fields do not
replace authorization scope. Scope changes, configuration changes or lost
Product read access stop review, including changes during evidence collection.

The reader also checks current worker/node/image/network policy, original
versioned report and provider/check checkpoints, original
Product source-capture objects, patch and check logs. It independently applies
the patch to the captured source, verifies write scope and runtime/dependency
delta, validates checks ordered around native execution, and requires the actual
submit/read/resume and tool-mediation trace. It repeats Product authority and
installation reads before producing a proposal. All cloud/API operations are
reads; the only write is a new private local file. Missing evidence leaves the
review incomplete and does not replace the candidate.

The owner GET includes `installed_candidate_sha256` and
`installed_candidate_ref_sha256`, computed from Gateway's current protected
candidate object and immutable S3 reference. The reader requires both to match
its independent reads, so changing the installation binding invalidates the
review even when the original operation's retained selection is unchanged.

Output retains immutable object read receipts and an evidence digest. Its outer
schema is `transform-candidate-catalog-proposal/v1`, with `qualified: false`,
`normal_run_admitted: false`, `review_required: true` and
`publication_required: true`. It is not the catalog list accepted by admission.
The nested `catalog_record_proposal` is for independent review and separate
trusted publication only. Its expiry cannot exceed the current protected
candidate evidence or twenty-four hours. Remote cancellation stays unsupported.
This proposal does not establish normal Product Run/results acceptance or the
broader multi-case release qualification criteria.

For an unresolved original candidate, use the separate read-only inspection
command while the original installation and current Product read gates remain
available:

```bash
python3 modules/L5-services/scripts/inspect-transform-candidate.py \
  "$PRIVATE_DIR/candidate-recovery-selection.json" \
  "$PRIVATE_DIR/candidate-recovery-observation.json"
```

Its private selection contains `api_base_url`, the three-field `scope`, original
`operation_id`, the same `installed` worker/cluster fields described above, and
`original_executor_uid` from retained original Pod evidence. Supply the current
owner session through `ADP_TOKEN`. The reader verifies the full Product scope and
configuration, original executor identity, installed worker pins and original
Pod UID, and retains the original send receipt. It does not independently
recompute the send receipt's intent hash. It reads node, Pod and bounded logs
using GET only, preserves strict Pod
validation, and repeats authority, installation and identity checks. It never
uses the ordinary Pod controller's cleanup-capable read methods.

The output keeps the original deadline and operation state, evidence hashes,
local container termination and any retained native readbacks. It always reports
`native_outcome: outcome_unknown` and `replacement_submit_allowed: false`;
inspection cannot settle the operation, clean resources or authorize another
candidate. A local exit code of zero or missing session ID does not prove remote
completion or no effect: the CLI sends its remote conversation request before
emitting the session-start event. Missing original evidence or unavailable
Product/installation gates leaves inspection incomplete. This command does not
extend execution authority or bypass the original candidate admission guard.

New terminal provider observations retain `local_child_outcomes` with one bounded
record per CLI child (at most two). Each records the observed return code before cleanup,
the reaped return code afterward, and whether ADP sent checkpoint SIGTERM,
cleanup SIGTERM or cleanup SIGKILL. A null pre-cleanup code means no exit code had
yet been observed; negative codes identify local signals. Signal flags
describe sends to the original process group, without proving that the child
received or acted on a signal. These records contain no provider text. The Python
wrapper can return successfully after
terminating a child that emitted `error` or `input_required`, so its Pod exit code
must not be substituted for the child result. Neither local result establishes
remote acceptance, completion, cancellation or no effect. Historical observations
without this optional diagnostic remain readable; missing data is not inferred.

Only independent review of real submit/read/resume/tool-isolation observations
can produce the normal immutable qualification catalog. Missing continuation or
negative tool controls remain unproved. This operator path never writes a ready
flag, catalog, normal Run, or synthetic finding. After catalog publication, link
the exact qualified definition through normal binding setup, save explicit
manual and optional pinned UTC schedule triggers, renew consent for the saved
configuration, and use the normal Product UI/CLI Run path. Verify a succeeded
Run, retained original patch, passing checks, and registered Product results.
