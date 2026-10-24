# Shared tool-adapter foundation

This package is the separate service foundation for story #8447. It installs
`adp-tool-adapters` and the existing `adp-tools-shared` library, without the core
gateway distribution, SQL clients, application secrets or vendor execution.
The [approved service design](../../../docs/tools/atlassian-mcp/adapter-service.md)
defines the later authority, provider and release integration.

The foundation exposes `/healthz`, `/contract` and `/readyz`. These return only
operational status and the shared wire-schema version/digest. Readiness requires
valid deployment-owned configuration matching the image's baked source revision.
It explicitly reports `execution_enabled: false`. All internal routes reject
requests before consuming their payloads. There is no provider catalogue,
general proxy, consent implementation or credential lookup in this service yet.

## Package and image verification

Run from this directory with Python 3.12 or 3.13 and the lock-compatible uv:

```bash
uv run --frozen --group dev ruff check tool_adapters tests k8s scripts ../adp_tools/adapter_contracts.py
uv run --frozen --group dev pytest -q
```

The Docker check is intentionally explicit; a skipped `test_package.py` check is
not image qualification. For a committed, clean source checkout with a Docker
daemon, run from the repository root:

```bash
python3 modules/tools/adapters/scripts/image_smoke.py \
  --source-revision "$(git rev-parse HEAD)" \
  --evidence-dir /tmp/adp-tool-adapters-image-evidence
```

The harness builds the actual locked image, then boots it with no network,
a read-only root, a nonroot UID, no capabilities and bounded resources. It checks
health/readiness/contract responses, rejects forged internal requests, inventories
Python and Debian dependencies, checks forbidden core/SQL imports, and scans
the exported filesystem and logs for injected secret fixtures. It removes only
its uniquely named container and image tag. The evidence includes the source
file hashes, a CycloneDX inventory, the image ID, Docker-reported image size,
startup time and cleanup result. A private build log is kept for diagnostics.

`codebuild/bs-tool-adapters-smoke.yml` provides the same nonpublishing check for
the existing CodeBuild action's verified source archive. The invoking workflow
must use the existing restricted PR build role and supply `ADP_SOURCE_SHA`.
CI wiring and release integration are owned by the native #8447 release slice.
The local image ID is used only as the smoke configuration's digest; deployment
requires the published ECR manifest digest.

## Deployment contract

`k8s/render.py` emits a private Service, two-replica Deployment, dedicated service
account, nonsecret configuration and disruption budget. It requires an ECR image
pinned by digest, a same-account role ARN and a configuration whose source and
image identify the intended release. A configuration checksum rolls pods when
deployment-owned settings change.

The pod template also opts this workload out of operator auto-instrumentation
for the java, python, dotnet and nodejs runtimes
(`instrumentation.opentelemetry.io/inject-<runtime>: "false"`). The cluster
instrumentation operator otherwise injects language runtime init containers,
which the isolated namespace's restricted PodSecurity policy rejects and which
the runtime verifier refuses because the foundation admits exactly one container
and no init container. The opt-out is per-workload and changes nothing
cluster-wide; pod logs and container metrics are retained unchanged. Re-enabling
any of the four on the observed Deployment, ReplicaSet or Pod fails readback with
`adapter_deployment_mismatch`, `adapter_replicaset_mismatch` or
`adapter_pod_owner_mismatch`.

With the package installed, invoke the renderer from this directory:

```bash
uv run --frozen python k8s/render.py \
  --image "$ADP_ADAPTER_IMAGE" --namespace "$ADP_ADAPTER_NAMESPACE" \
  --role-arn "$ADP_ADAPTER_ROLE_ARN" --config "$ADP_ADAPTER_CONFIG_FILE" \
  --output "$ADP_ADAPTER_MANIFEST_FILE"
```

Configuration is JSON validated by `tool_adapters.config.AdapterConfiguration`:
`schema_version` is `1.0`, `mode` is `foundation`, and `release` is the shared
`AdapterRelease` wire type. Never place credentials in this file. Unknown fields,
duplicate keys and oversized files fail readiness without echoing their values.

The deployment entry point requires a signed, current native release-job decision.
`ADP_TOOLS_ADAPTER_CONNECTION_ROLE_ARN` names the registered deployment connection,
while `ADP_TOOLS_DEPLOY_ROLE_ARN` names the distinct, reviewed workflow mutation
role. Both must be bound to the target account by the native job; neither is the
adapter pod's service-account role. The deployment entry point
rechecks authority before source upload, build start, Kubernetes apply, and
writing stage evidence; owner loss during build polling attempts to stop the
build. CodeBuild qualification produces an immutable artifact; the guarded
native publisher owns registry mutation. The unresolved adapter manifest entry
must remain disabled until operations configures the reviewed target and deploys
the core guards and native gateway endpoint.

The renderer does not provision IAM, network policy or private-edge authority,
apply the manifest or prove the deployed target. The native release integration
owns those operations and their readback. Story #8448 adds authenticated core
admission and adapter observation; #8449 and #8450 add vendor execution; #8453
owns the full coordinated handoff, isolation/load qualification and rollback.
`docker_reported_image_size_bytes` records `docker image inspect .Size`, not
compressed registry bytes or a comparable uncompressed image size across Docker
storage drivers. Earlier raw evidence retains its original field and should be
read with this limitation. Compressed registry size and production capacity remain
live release measurements owned by #8453.

## Controlled foundation qualification

The dev-only `adapter-foundation` job in `tools-platform-deploy.yml` runs
`deploy.sh foundation` after service readback and before publishing its native
release documents. This is part of the same guarded release, not a second
workflow dispatch. Do not invoke it with ambient credentials outside that job.

Before enabling the stage, operations must provision the separate
`adp-tools-<environment>-adapters-foundation-check` CodeBuild project and its
read-only runtime-image permissions, versioned source/result storage and pinned
PostgreSQL image. The workflow mutation role also needs the reviewed project
dispatch/result permissions and read access to the gateway deployment in the
selected cluster. Set `ADP_TOOLS_FOUNDATION_GATEWAY_REVISION` in private deployment
configuration to the reviewed, deployed gateway commit. The registered
connection, physical target, adapter image and native lease remain required;
the qualifier does not create or replace any of them.

`foundation_release.py` reads the running gateway and adapter images, checks
their source bindings, and supplies the exact digest references to CodeBuild.
`foundation_runtime.py` pulls those images without rebuilding them. It mounts
only test fixtures into the gateway, installs locked test dependencies in
gateway-only executable temporary storage for native PostgreSQL drivers, and
keeps `/tmp` non-executable. It uses a uniquely named internal Docker network and
ephemeral PostgreSQL database. Provider and Identity transport are substituted;
no live user tokens, database credentials or provider access enter these tests.

Four real test cases emit measured registration counts, role/policy responses,
packaged-worker restart state, competing-lease outcomes and distinct fixture
identities. Adapter probes verify contract/readiness endpoints and reject forged
internal requests. The runner checks packaged source hashes and forbidden
imports, compares database names before/after, removes its own containers and
network, and independently reads back cleanup. Failed or skipped tests, missing
measurements, leaked resources and changed runtime bindings cannot produce a
passing summary. Failed attempts retain their bounded result when available.

The native job verifies the version and checksum of the CodeBuild result, checks
the lease throughout the wait, and repeats runtime readback before producing
`atlassian-stage-summary.json`. The summary states `controlled_integration`,
`fixture_source: generated` and `provider_live_attestation: false`. Publication
signs it as `atlassian-foundation` for the exact repository, workflow and original
run attempt. An evaluator must bind the same operations predecessor and workflow,
require the `adapter-foundation` job, and request logical artifact
`tools-live-evaluation-{run_id}-{run_attempt}` at `atlassian-stage-summary.json`.
Its storage target comes from the verified deployment receipt, not the artifact.
The flow owner must update an older `tools-live-evaluation.yml` binding before
using this same-run transport.

Run the contract/driver tests from this directory with
`uv run --frozen --group dev pytest -q tests/test_foundation.py`. They substitute
Docker/AWS command responses and are not evidence of a deployed image run.
After merge and prerequisite integration, w03b operations owns the actual
protected-stage execution and cleanup evidence. Coordinated cutover and final
provider-live acceptance remain with #8453 and #8454 respectively.

### Identity stage handoff (#8723)

The proposed repository target `tool-adapters-identity` is an accepted-plan
`operational_release_binding` with a [generic v2 delivery contract](../../../docs/delivery-flow/generic-delivery-contract.md),
not a new infrastructure account or a second provider proxy. Set its workflow to
`.github/workflows/tools-platform-deploy.yml`, required jobs to `guard` and
`adapter-identity`, and business inputs to `mode=identity`, `stage=tool-adapters`,
`environment=dev`. The gateway revision comes from the same approved
`adp_source_revision` used for the adapter; no separate gateway input exists.
Select the **same reviewed source revision** for the native gateway operations
release and Identity adapter release. The guard checks the reviewed source
against main ancestry; the driver compares its ECR source tag with the
running gateway image digest and pod image IDs. Do not select the old mutable
foundation gateway variable. Set `resource_kind=eks-namespace` and
`resource_id=<cluster>/<adapter namespace>` in the accepted delivery contract.
The existing protected cluster and namespace settings supply the runtime values;
the reader compares them with native readback. Do not place their real identities
in this public document.

Set `required_checks` to `8448.AC-01`, `8448.AC-02`, `8448.AC-03`, `8448.AC-04`
and `identity-fixtures-clean`; set `cleanup_required=true`,
`evidence_artifact=delivery-evidence`, and pin the accepted contract's
`baseline_revision` and `definition_revision`. The engine supplies
`adp_contract_digest`, correlation and source/definition transport inputs.
The protected Identity job publishes a signed original-dispatch context before
publishing or applying images, so a terminal failed attempt can be reconciled
without accepting its unqualified result. The reviewed definition input can
precede the running main commit only when the workflow bytes are identical.
Successful protected runs publish the independent list-style four-row summary
as `atlassian-identity-<run_id>-<attempt>/atlassian-stage-summary.json`, the
generic `delivery-evidence-<attempt>/delivery.json`, and a separately signed
private `atlassian-identity` repository artifact. The repository evaluator must
require the Identity job, artifact and provenance; it must not treat the old
foundation archive as Identity proof. The existing generic job guard needs a
v2-aware server-side authorization for the selected release and held lease before
Identity can dispatch; never remove the client guard to work around it.
`uv run --frozen --group dev pytest -q tests/test_identity.py tests/test_identity_dispatch_context.py` checks the reader and dispatch context
without cloud access; only operations can run the protected image qualification,
and the coordinator owns correlated w04 evaluation after the enabling merge.
