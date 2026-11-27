# Installed native node transport

These are fixed SSM Command documents for the opt-in native bootstrap contract.
The Contract parameter uses SSM's `minChars=1` and `maxChars=16384` with a
base64-character allowlist. SSM rejects a counted regex repetition of 16384;
the separate length fields preserve the same bound using supported syntax.
See the [SSM parameter schema](https://docs.aws.amazon.com/systems-manager/latest/userguide/documents-syntax-data-elements-parameters.html).
`bootstrap-document.json` is SuperplaneNativeBootstrapV1, version 1 (SHA256
`713251aa8f03460574adb4b714ffad49257647ba9f8f4a5a64d20c7ace2103c5`).
`probe-document.json` is SuperplaneNodeProbeV1, version 1 (SHA256
`f2ac395dc4b1d64cf3b4b52a829a4f68dc1f6c58909028d1e08e1e62ad8cd3fe`).
The cross-region `hybrid-bootstrap-document-v2.json` is
SuperplaneHybridBootstrapV2, version 1 (SHA256
`36a0e401175a04a25458adba47c9c58bf7d3359b00e1859ce38465406704136e`).
The earlier V1 document is not selected: synchronous SSM execution can be
interrupted when hybrid nodeadm restarts the SSM agent. V2 starts a bounded
transient systemd unit on the original node and returns after queueing it; the
command journal never retries an ambiguous send, and only observed node readiness
constitutes success. The unit survives an SSM-agent restart, not a host reboot.
Preserve their exact bytes. No generic shell document or supplied executable is
accepted. The bootstrap command permits three preflight attempts inside 60 seconds,
then one nodeadm invocation with AWS_MAX_ATTEMPTS=3, all within the original
runtime deadline and the 290-second wrapper limit. The probe has a 40-second limit.

The image build must install the fixed launchers in `/opt/superplane/bin/`, copy
`node_runner.py`, `node_bootstrap_runner.py`, and `node_probe_runner.py` from the
executor package into `/opt/superplane/node-runtime/`, and install a complete
private Python standard-library/runtime closure there, including `bin/python3`.
Launchers clear the environment and run that interpreter with `-I -B -S`. The
runtime tree must contain regular files/directories (no symlinks), owned by root
and not writable by group/other. The system binaries, CNI binaries and all dynamic
loader/library dependencies must also be recorded by the reviewed image manifest.
All installed paths and their ancestors are checked. This intentionally requires
a prepared image; arbitrary AMIs cannot opt in by supplying a hash.

The hybrid image additionally needs `hybrid-bootstrap-v1`,
`hybrid_bootstrap_runner.py`, `hybrid_secret_reader.py`,
`hybrid_secret_contract.py`, and a root-owned regular `/usr/bin/aws` with its
complete dependencies and hash in the approved manifest. The native
`/usr/bin/nodeadm` cannot register hybrid nodes. Prepare a separate root-owned
`/usr/bin/superplane-hybrid-nodeadm` from the reviewed `aws/eks-hybrid` commit
`ab5348b9ea98bb07f93097f07b9db48688486713`, include it in the installed
file closure and bind its exact SHA256 and source commit in the approved hybrid
descriptor. The runner refuses an absent or changed binary before reading the
activation secret. Producer plan version 3 compiles and installs the hybrid
binary and wrappers, includes `/usr/bin/aws` and `/usr/bin/systemd-run` in the
measured closure and refuses either if absent. The compiler image, offline Go
modules and built binary SHA256 are bound to the approved producer plan.
The upstream hybrid init also checks installed components and resolves a regional
artifact manifest. A reviewed image must pin those artifacts and prove the
private-region bootstrap path before the remote-launch refusal can be removed.
No runtime `latest` download or package installation is permitted. The fixed
hybrid runner checks
the original instance, retrieves only its operation-owned SecureString from the
target EKS region using its EC2 instance profile, and runs nodeadm with the
activation code in a private memory-only file descriptor. Neither the SkyPilot
task, command contract, invocation output nor journal contains the code.
Effective IAM must restrict the instance role to its exact parameter prefix and
KMS key; do not enable remote execution without checking these prerequisites.
This source and offline fixtures do not establish a prepared live image, effective
IAM, or successful remote GPU joining.

The canonical root-owned `/opt/superplane/node-runtime/manifest.json` has exactly
`version: 1`, `runtime`, `files`, and `trees`. `runtime` is the approved descriptor's
`runtime_manifest` without `artifact_sha256`. `files` maps absolute regular-file
paths to SHA256, including all required system executables and both launchers.
`trees` maps absolute directories to the SHA256 of canonical JSON mapping every
relative regular-file path to its SHA256, excluding only this manifest file.
It must include the entire private runtime and `/opt/cni/bin`. Record the complete
executable dependency closure; the independently reviewed build manifest establishes
its completeness. There are no sample hashes or publishable AMI IDs in this tree.

Compute `artifact_sha256` over the exact canonical manifest bytes. Compute each
wrapper hash over the corresponding installed runner module bytes. The external
approval binds those hashes, image ID, nodeadm commit, architecture and exact
runtime/CNI/GPU versions. Actual installed bytes are independently checked before
node-side effects. A matching EC2 tag alone is not execution provenance. A missing
manifest, mutable file, unsupported version or unresolved digest refuses execution.
This source implementation is not live image or GPU compatibility acceptance.

Before the first boot, the image must mask `nodeadm-config.service` and
`nodeadm-run.service` and ensure their processes/config caches are absent. Preserve
separately required native networking boot hooks. Prepare root-owned `/var/lib/superplane`
and `/etc/eks`; the wrapper creates only its fixed private state/config children.
It refuses an existing kubelet bootstrap identity/config, upstream run-start marker,
extra NodeConfig drop-ins, or a running nodeadm. It never stops competing services,
erases state, enrolls SSM, installs CNI, changes IAM, or repairs a foreign runtime.

`/var/lib/superplane/node-bootstrap/<instance-id>.started` is created exclusively,
fsynced before init, and never removed. Even an empty or interrupted latch blocks
re-entry. It survives reboot; `/run/nodeadm/init` is only an upstream start marker.
Successful nodeadm exit is a bootstrap execution receipt, not Node/GPU readiness.
The executor separately verifies readiness and packet/workload evidence.

The post-join probe also requires the approved device-plugin image to be running
locally in `kube-system`. Install the reviewed `/usr/bin/crictl` binary and include
it and its dependencies in the artifact manifest. The fixed probe uses only
`unix:///run/containerd/containerd.sock` for runtime and image APIs, with an empty
configuration and cleared environment. Its socket and parent directories must be
root-owned; the socket must be a real root-group Unix socket with no other-user
permissions. No Kubernetes observer credentials or permissions are added.

For this prepared containerd runtime, CRI `imageRef` must be a SHA256 image/config
ID. The probe resolves that exact ID with ImageStatus, requires an approved
platform-specific manifest digest in `repoDigests`, then rechecks the same running
container's ID, imageRef and namespace. Supply the platform-specific device-plugin
manifest digest as `device_plugin_image`, and verify that the prepared runtime
reports that repository digest. An image/config ID or manifest-list digest is not
the approved manifest digest. JSON reads, container/image counts and elapsed time
are bounded. This check runs only after join; bootstrap does not require a plugin
that has not yet been scheduled. Node GPU readiness remains a separate check.

A killed nodeadm may already have queued a systemd restart. Timeout, lost response,
or partial execution therefore retains uncertainty and original allocation exposure.
Only bounded preflight retry is supported; repeated full init requires separately
reviewed interruption/re-entry evidence for the same prepared image. The wrapper
emits bounded success receipts only, never NodeConfig, native output, IMDS tokens,
credentials, or provider-selected error text.
