# Native GPU node image producer

`producer.py` builds the #5927 native node runtime from a published NVIDIA EKS root
snapshot and pinned upstream artifacts. Packer boots a separate ordinary helper;
the target root never boots during preparation. The helper attaches an encrypted
clone, refuses existing enrollment state, masks automatic nodeadm startup offline,
installs the maintained wrappers and generated runtime, and produces hashes from
the completed filesystem. See [PRODUCER-DESIGN.md](PRODUCER-DESIGN.md).

This is source implementation pending remote fixture and actual AMI acceptance.
No published AMI, validated ABI combination, dedicated deployed build project or
live GPU acceptance is supplied here. Source merge does not authorize cloud builds.
`build.py` retains the earlier prepared-input consumer and shared lifecycle helpers;
it is not the new buildspec entry point.

## Reviewed inputs

Closed producer plan versions 1 and 2 are enforced by `producer.validate_plan`.
New multi-image CNI inputs use version 2; archived version-1 plans keep their
original one-image schema and canonical bytes:

| Field | Required value/evidence |
| --- | --- |
| `version` | Integer 2 for explicit CNI source collections; archived version 1 remains supported. |
| `source_revision`, `source_attestation_sha256`, `source_files` | Full Git revision, external source attestation SHA256, and maintained launcher/runner SHA256 map. |
| `account_id`, `region` | Explicit approved build scope; live STS must agree. |
| `helper` | Pinned ordinary helper `ami_id` and `owner_id`. |
| `target` | Published `ami_id`, `owner_id`, `snapshot_id`, `root_device_name`, explicit `boot_mode` and `ena_support`. |
| `builder` | Existing private subnet, security group, helper instance profile, SSH username, instance type, regional/account KMS ARN and target volume size. |
| `tools` | Packer and Amazon plugin versions and executable SHA256; plugin is fixed to 1.8.2. |
| `upstream` | Digest-verified Python, nodeadm source and crictl archives with explicit prefixes; digest-pinned Go image; version 2+ `cni_sources` is a list of one or two `{image, files}` maps, each image digest-pinned and each map containing 1–64 explicit source/destination paths. Version 1 retains `cni_image` and `cni_files`. Version 3 additionally requires a fixed hybrid source archive, a digest-pinned offline Go module-proxy archive and compiler image, plus an approved SHA256 for the binary built from those inputs. Destination basenames and archive filenames must be unique. |
| `runtime` | Actual maintained runtime manifest fields except generated artifact hash. |
| `extra_runtime_files` | Explicit runtime/dlopen/config closure paths beyond mechanically discovered ELF dependencies. |
| `build_timeout_minutes`, `budget_approval_reference` | Approved bounded runtime (10–120 minutes) and actual budget authorization reference. |

The test fixture is not an execution plan. Upstream versions and all final ABI,
GPU driver/kernel, CNI and cluster compatibility still require real review/build
acceptance. ELF discovery cannot infer every dynamically constructed dlopen path
or all runtime configuration; the explicit extra paths and base provenance matter.

Producer version 3 builds the approved hybrid binary and stages its maintained wrappers
alongside native artifacts. The installer measures its exact executable, AWS CLI,
systemd-run and dependent files into the root manifest; it checks those hashes and
imports the hybrid wrapper without starting target init or reading activation
secrets. The binary is compiled from the pinned source and Go modules without
network access inside the pinned compiler image and must match the approved output
digest. An unreviewed module archive or compiler image cannot be used as a
substitute for the approved inputs. The upstream
CLI parser fixture can be run offline with `check_hybrid_upstream.py --source
<reviewed-archive> --go <go-1.26-binary>` after supplying
the pinned source and compatible Go toolchain with cached modules. It compiles
the CLI offline from that source; CLI help and the
config-provider parser and a mocked SSM enable/restart/status sequence are checked.
Version-3 images must include the root-owned upstream installation tracker,
credential helpers, SSM config and kubelet unit in the measured closure; without
the tracker upstream init can exit successfully without joining. A tracker and
file inventory alone do not prove a genuine upstream install or a functioning
systemd service; actual init, SSM restart, installed components,
regional manifest and private-path compatibility remain unverified. Never promote
the produced AMI on these source fixtures alone.

The optional **negative/prerequisite diagnostic**
`check_hybrid_isolated.py --nodeadm-sha256 <approved-output-sha256>
--descriptor <reviewed-descriptor.json> --descriptor-sha256 <approved-descriptor-sha256>`
must run **inside** a disposable, network-disabled Docker image with systemd as
PID 1, the approved built binary and measured runtime installed at their guest
paths, plus installed containerd and SSM service units. The caller must supply
the immutable image digest and approved binary and descriptor digests from the
reviewed private build. Mount the producer's `descriptor.json` read-only into the
container; no image or production digest is published here. The diagnostic
rechecks the entire installed runtime closure and tracker against that descriptor,
then executes real `nodeadm init` with an invalid config
(which must fail at strict parsing *after* the upstream tracker and containerd
unit preflight), and restarts the installed SSM agent under isolated systemd,
requiring an active process running the measured agent binary afterward. It
does not enroll the node; the container must be network-disabled and have no
cloud credentials. Passing this check does **not** prove that an SSM command
survives its own agent restart, positive joining or Kubernetes node identity.
The coordinator's disposable systemd container must receive only the verified
producer image by immutable digest, the producer's `descriptor.json` mounted at
`/run/superplane/descriptor.json`, and this script mounted at
`/run/superplane/check_hybrid_isolated.py`; it must have no host systemd socket,
credentials or network. Invoke inside that container as follows, substituting
the independently approved hashes, not values copied from untrusted image files:

```bash
python3 -B /run/superplane/check_hybrid_isolated.py \
  --nodeadm-sha256 "$APPROVED_BINARY_SHA256" \
  --descriptor /run/superplane/descriptor.json \
  --descriptor-sha256 "$APPROVED_DESCRIPTOR_SHA256"
```

An image built merely by copying a tracker or the existing builder staging tree
does not meet this prerequisite: upstream `nodeadm install --private-mode`
requires reviewed regional artifacts and a signed SSM installer. Pinned copies
of the public upstream manifest and signed installer have been supplied for
offline preparation, but a genuine installed image and test-only SSM/provider
transport are still needed to exercise positive joining without cloud calls.

The separate positive offline diagnostic `check_hybrid_positive_isolated.py`
requires a reviewed disposable image by immutable digest, independently
approved nodeadm binary and image descriptor hashes, a hash-pinned local
regional installation manifest, a hash-pinned test-only NodeConfig, and a
reviewed executable test transport with its own hash. The image must have been
prepared by genuine upstream `nodeadm install --credential-provider ssm
--private-mode --manifest-override file://...` using reviewed regional
artifacts and the signed SSM setup CLI, not a fabricated installation tracker.
Its systemd/containerd/SSM/kubelet components and test-only transport must be
installed. The transport's `begin <config-sha256>` must start a local synthetic
SSM command and return its UUID. After init, `finish <uuid>` must independently
observe completion and the original fake Kubernetes node, returning JSON with
exactly `command_id`, `agent_pid`, `node_uid` and `result`
(`completed-after-restart`). Review the transport's implementation and binding
to the test cluster before accepting that receipt; a fabricated receipt is not
execution evidence. Neither transport may call a real cloud endpoint.

Start the reviewed image with Docker network `none` and systemd as PID 1 on an
isolated coordinator. Mount the descriptor, manifest, NodeConfig, fixture
executable and both scripts read-only; never mount the host systemd socket,
credentials or production secrets. If systemd cannot start with the isolated
host's supported cgroup delegation, stop rather than granting broad host
access. From inside that container, with the mounted inputs at the paths
shown, run (all values are placeholders requiring independent approval):

```bash
python3 -B /run/superplane/check_hybrid_positive_isolated.py \
  --nodeadm-sha256 "$APPROVED_BINARY_SHA256" \
  --descriptor /run/superplane/descriptor.json \
  --descriptor-sha256 "$APPROVED_DESCRIPTOR_SHA256" \
  --manifest /run/superplane/regional-manifest.yaml \
  --manifest-sha256 "$APPROVED_MANIFEST_SHA256" \
  --config /run/superplane/test-nodeconfig.json \
  --config-sha256 "$APPROVED_CONFIG_SHA256" \
  --fixture /run/superplane/test-ssm-transport \
  --fixture-sha256 "$APPROVED_FIXTURE_SHA256" \
  --expected-node-uid "$APPROVED_TEST_NODE_UID"
```

The proposed diagnostic refuses external network interfaces and AWS environment
variables, checks the measured runtime closure, installed tracker, parser and
actual SSM service first, then starts the test command and calls the pinned
nodeadm `init` using a private file descriptor. Upstream private-mode init also
requires a manifest override, which the current production wrapper does not
pass. This draft does not prove production parity, even if its synthetic test
passes. A real local SSM transport, original-node observation and actual
isolated execution are still required before a positive result is credible;
none of these are provided by the synthetic harness test. It does not establish
production network reachability, IAM, EKS readiness or cleanup.
The pinned public manifest and signed SSM installer can be retrieved with
`fetch_hybrid_public_inputs.py` and verified against
`hybrid-public-inputs.json`; they are not an installed image, an offline Go
module archive or an independently reviewed local command transport. The
GitHub archive is pinned to the producer's reviewed source bytes and prefix;
it does not contain the separately required offline Go module proxy. Build and
approve the complete installed image before using these public inputs to enable
provisioning. The upstream public SSM URL uses mutable
`latest`; reachability or a downloaded copy without signed-version/hash review
does not satisfy these inputs. Do not lift the cross-region launch refusal
because the source fixture or this harness passes.

## Source archive delivery

On the trusted dispatcher, invoke `python3 -B images/native-node/source_provenance.py`
from the appropriate app path with `--checkout`, `--revision` and an `--output`
outside the checkout. It requires a clean exact Git checkout, measures each tracked
blob and mode, and reconstructs the Git tree. Approve the emitted attestation digest
in the plan. Deliver that exact revision's archive and attestation independently.
The builder verifies all extracted file bytes, executable/symlink modes, exact file
inventory and reconstructed tree without `.git`; run Python with `-B` to avoid cache
files contaminating the source inventory. Source, plan and attestation integrity
ultimately depend on the trusted dispatcher and immutable input IAM scopes.

## Remote execution and evidence

`releases/buildspecs/native-node.yml` expects `NATIVE_IMAGE_PLAN`,
`NATIVE_SOURCE_ATTESTATION`, `NATIVE_UPSTREAM_INPUTS`, `NATIVE_PACKER_BINARY`,
`NATIVE_AMAZON_PLUGIN_BINARY`, and `NATIVE_IMAGE_OUTPUT`. Inputs are staged reviewed
files; output must be new and outside source. The build host needs Python, AWS CLI,
Docker and private SSH reachability. The pinned helper needs the reviewed offline
inspection/mount tools and AWS API reachability. A dedicated native project/role/
network/artifact lane is required; the existing executor OCI role is insufficient
and must not be widened as a shortcut.

The producer validates archive hashes before extraction/build commands; expands
internal links with emitted-byte/file limits; compiles vendored nodeadm without
network access; and extracts CNI files from an unstarted pinned container. It binds
the target volume to source snapshot, encryption key, original build tags, helper
instance attachment and Linux EBS serial. Initial filesystem probes disable journal
replay. It never starts the target, erases enrollment state or executes target init.

The completed root is validated by the actual maintained installation verifier via
an isolated import-only private Python invocation. Generated manifest/descriptor,
upstream/source provenance, base metadata, state, Packer logs and cleanup inventory
are retained. Atomic state writes precede launch. Timeout interrupts Packer, permits
bounded cleanup and then reconciles resources. Unavailable inventory or leftover
resources cannot produce success. Registration-before-tagging is also reconciled by
unique owned AMI name. Final retained snapshots must match exactly and identify the
observed target volume. Images/snapshots remain explicit cost obligations; there is
no automatic promotion, cross-region copy or artifact deletion.

## Acceptance

Remote executor fixtures exercise real runner validators and hostile input/failure
boundaries. They do not prove a bootable image. After an authorized real build,
verify native SSM, private EKS API networking, original node join, GPU device plugin,
a governed workload and recovery under the tenant/workspace/cluster scope. Promote
only the exact resulting AMI and descriptor after review. `result.json` deliberately
keeps live GPU acceptance pending.

## Complete CNI installer inputs

The published EKS VPC CNI `v1.22.4-eksbuild.3` daemon and init images contain
different files. Source inspection of upstream v1.22.4 identifies two daemon
plugin files (`/app/aws-cni`, `/app/egress-cni`) and the init image's regular `/init`
files except its own `aws-vpc-cni-init` executable. The measured public build3
images contain a combined 21-file candidate overlay. Actual installed-cluster
image digests and EKS-build installer behavior still require evidence; matching a
public tag to an addon version does not establish that equivalence.

Version 2 can pin both images and copy their independently reviewed file maps into
one staging directory. It rejects duplicate global destinations before commands,
never starts the source containers, removes each created container on copy failure
and records image/path/file-hash provenance for each source. No approved plan is
rewritten during normalization. Final offline installation and the maintained
full-tree runtime verifier are unchanged; an addon installing different bytes after
join still causes a drift refusal. Original base extras are retained by the overlay
and must also be reviewed; the source does not pretend every target starts empty.
