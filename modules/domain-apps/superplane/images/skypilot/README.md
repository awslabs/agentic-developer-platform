# SkyPilot API security overlay

The Dockerfile starts from the published S03 SkyPilot 0.12.3 image, preserving
its setuptools repair and provider support, then installs the pinned SkyPilot
0.14.3 runtime and retained-request-state protection. It applies Debian updates, pinned
compatible Python dependency fixes, official CPython 3.10.22 on the same Trixie
ABI, and checksum-pinned kubectl 1.35.9 (compatible with EKS 1.35).
The official Python stage excludes site-packages; existing cp310 provider
wheels remain installed and `pip check` must pass. The complete old stdlib is
removed before copying the replacement, avoiding obsolete modules/bytecode.
After the maintained security layers, the candidate installs the hash-verified
SkyPilot 0.14.3 wheel without changing provider dependencies. The build stops
if the resulting dependency graph is incompatible; it does not silently replace
security fixes or update the published image lock. The wheel checksum is the
PyPI 0.14.3 artifact SHA-256, not a registry image digest.

Build from this directory using an existing ECR-authenticated Docker config:

```sh
docker build -t skypilot-security:candidate .
python verify_container.py skypilot-security:candidate
```

The test needs PyYAML, Docker, and access to the pinned private base images on
the host. It starts the actual manifest command with UID 1000, a temporary retained
HOME volume and the manifest's USER, with network
access disabled and no cloud credentials. It checks health, retained-request restart, task
parsing, client/API status round trips, Python native-library imports,
`pip check`, the maintained offline security-runtime regressions, and kubectl.
SQLite is used only for this isolated test; deployment
still requires its existing Postgres secret, cloud identity and acceptance.

Automatic releases require an existing bound ReadWriteOnce or ReadWriteOncePod
volume declared by `skypilot_request_state: {claim: <existing-pvc>, uid: <pvc-uid>}`
in private installation configuration. The installer validates the actual PVC
identity, mounts it at `/home/sky`, and retains it under its external owner. The
single-writer supervisor checks the PostgreSQL/volume pair, preserves completed
requests across restart, and marks interrupted requests outcome-unknown without
replay. Unsupported old stores, missing request artifacts and ownership loss
refuse startup; automatic release never resets the store or deletes the volume.
Same-version upgrades verify the existing state before mutation and the exact
candidate after rollout. Fixtures and offline image checks do not prove live
deployment or authorize an old-store conversion.

Before an upgrade rehearsal, make a consistent backup of the **existing**
SkyPilot-owned PostgreSQL database and persisted SkyPilot home/volume, and record
the full request IDs of outstanding operations. Restore that backup into an
isolated PostgreSQL database and volume; point only the candidate at the clone.
Start the candidate with the existing private authentication transport and
provider restrictions, then compare request IDs, status, and task constraints
before and after a restart. A fresh, empty state must be exercised separately.
SkyPilot 0.14.3 stores asynchronous request IDs in a local SQLite database under
`~/.sky/api_server/requests.db`, independently of its PostgreSQL cluster and
configuration tables. The maintained manifest mounts `~/.sky` on an `emptyDir`,
so a pod replacement discards these requests even when PostgreSQL is retained.
Native 0.14.3 startup also resets that SQLite database on the same volume.
The candidate replaces that destructive reset with native storage initialization.
A versioned marker pairs the retained HOME with its PostgreSQL schema. Fresh
startup requires an empty schema; subsequent same-version starts require the same
store. Missing or replaced storage, an unmarked old database and unsupported
versions refuse before serving requests. Do not remove markers to bypass refusal.

The maintained installer accepts an externally retained, already-bound filesystem
claim in the SkyPilot namespace. The claim's name and UID are checked during
preflight; the manifest mounts it at `/home/sky`, preserving SQLite, request logs,
provisioning logs and file-mount blobs together. The installer references the claim
but never creates or includes it in its deletion inventory. Candidate installations
must supply this binding; published release selection remains unchanged:

```json
{"skypilot_request_state": {
  "claim": "retained-skypilot-requests",
  "uid": "12345678-1234-1234-1234-1234567890ab"
}}
```

Replace the fictional UID with that of the retained claim. Its storage owner must
provide capacity, backup and retention; the supported access modes are
`ReadWriteOnce` and `ReadWriteOncePod`. Existing 0.12.x installation inputs remain
compatible and are not silently moved to different storage.

A supervisor holds a schema-scoped PostgreSQL advisory lock and a volume lock for
the server's lifetime. A second writer refuses; loss of the PostgreSQL session
stops the server process group. Parent-death signals also stop the API and native
executors when their owning process dies. Recreate deployment and one replica
remain required.

Completed request IDs and results remain available. Interrupted `PENDING`,
`WAITING` and `RUNNING` user requests become failed **transport requests** with an
explicit `ADP_INTERRUPTED: provider outcome unknown` error and retries disabled.
This is not a claim that allocation failed or succeeded. The existing executor
retains the original operation, request handle and budget exposure; its authorized
workspace recovery path still requires native inventory and cannot replay launch
from this error. Uncertain requests have no completion timestamp, so normal
request/log retention does not erase them; their file-mount blobs remain referenced.
Those artifacts remain retained pending explicit operation-owned reconciliation,
not automatic garbage collection. Account for this when sizing the retained volume.

Old-version migration, actual CSI volume reattachment and the packaged private-base
image still require their respective validation. The source tests below exercise
native API processes and isolated storage, not a deployment or image promotion.

The offline native-wheel regression uses a disposable `pgserver` database and
tests fresh startup, exact completed results after restart/reattachment, interrupted
requests without replay, concurrent-writer refusal, ownership loss, missing storage,
old-schema refusal and artifact retention. Reproduce it with
Python 3.12 and `skypilot==0.14.3`, `pgserver>=0.1.4`, `pytest`, and `pytest-socket`:

```sh
SKYPILOT_DISABLE_USAGE_COLLECTION=1 python -m pytest -c /dev/null --noconftest \
  --disable-socket --allow-unix-socket -q ../../tests/_skypilot_task_schema_check.py
```

This source-level check is not a private-base candidate image or full API proof.
If migration or startup refuses the old state, or any request or constraint is
missing, stop the candidate and retain the untouched backup. Reverting the image
against a migrated database is **not** a supported rollback: restore the old
database and volume together before starting the old image. These steps are
recovery guidance, not evidence that the 0.14.3 state migration has passed.

`USER=sky` in the manifest is required because UID 1000 is absent from the
upstream passwd database: HOME resolves paths, but does not satisfy
`getpass.getuser()` during SkyPilot import.

Cryptography/pyOpenSSL and Pillow remain pinned by upstream provider SDKs
(VastAI, RunPod, OCI and MSAL). Installing their independently fixed versions
causes `pip check` failures; do not override those constraints or remove a
supported provider to obtain a smaller scan count. These findings remain open.
Curl, rsync, OpenSSH and other remaining findings also require further work.

The S03 `build_oci.py` remains the historical reproducible base builder. This
Dockerfile is the maintained overlay. See the dated candidate/publication
receipts under `docs/security/runs/2026-09-27` for exact identities and remaining
matches. A clean build/test is not evidence of live rollout.
