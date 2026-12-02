# Remaining High Dependabot remediation — 20 November 2026

The starting GitHub snapshot contained **26 open High alerts and no Critical
alerts**. Two new containerd alerts were added after the 19 November review.
The Forge and SkyPilot groups were already resolved by PRs #10220 and #10223.
The complete alert-to-manifest mapping is in `alert-resolution.json`.

## Priority and scope

| Priority | Group | High alerts | Reason |
|---|---|---:|---|
| First | Python API and Kubernetes-client dependencies | 8 | Patch the shared API dependency paths and enforce the same floors in pip image builds. |
| Next | Syft, Trivy and Zoekt dependencies | 6 | These tools handle externally supplied artifacts; preserve source revisions and index compatibility while updating dependencies. |
| Next | Cyber Task SDK parser dependency | 1 | Remove the vulnerable HTTP parser while retaining the SDK and the existing host-mediated Task protocol. |
| Maintenance | Go test utilities and DevLake OCI helper | 11 | Nine occurrences are in infrastructure/CEL test modules; the Docker CLI issue concerns Windows, while the OCI helper builds Linux images. |

This ordering is a maintenance decision. It is not evidence that every advisory
is exploitable in the deployed application. The earlier review found no OAuthlib
authorization-server implementation or exposed Cyber body-parser HTTP endpoint.
The CEL utility compiles manifests rather than serving gRPC. The containerd CRI
checkpoint issue concerns daemon behavior, not the mere presence of its client
libraries in a scanner. The dependencies are patched without dismissing alerts.

| Package | Alerts | Selected fix |
|---|---:|---|
| dnspython | 4 | 2.9.2 |
| oauthlib | 4 | 4.0.1 |
| body-parser | 1 | 2.4.0 |
| klauspost/compress | 4 | 1.18.7 |
| go-jose/v4 | 3 | 4.1.6 |
| gRPC-Go | 3 | 1.83.2 |
| OpenTelemetry / SDK | 3 | 1.44.0 |
| Docker CLI | 1 | 29.2.0 |
| containerd/v2 | 3 | 2.3.7 |

The new binary scan also identified CVE-2026-111943 and CVE-2026-97054 in the
previous Go runtime, and CVE-2026-78661 in x/net/html. The Syft, Trivy and Zoekt
builds now use Go 1.26.11 and x/net 0.62.0. The other tools in the shared donor
retain their previously tested versions; this is not a claim that the entire
ingestion image has no findings.

## Compatibility and build integrity

Gateway and Superplane install with pip, so their patched Python requirements
are declared in `pyproject.toml` as well as resolved in `uv.lock`. Agent-context's
OAuthlib floor belongs to the Kubernetes `live` and `all` extras. No application
authorization logic, MFA policy or external Task API grant behavior is changed.

The scanner source revisions and Zoekt shard-format revision are preserved.
Scanner lock hashes and the DevLake OCI packager's source-lock hashes are
refreshed alongside the dependency files. The checked build rejects a mismatch.
Published artifact digests are consumed by the ingestion recipes; shared parser
inputs move together with the maintained tool artifact.

Local validation includes 97 gateway authentication tests, 273 Superplane tests
using the repository's CI constraints, 43 Cyber tests including the built
entrypoint and real SDK exchange, and 18 CEL admission-policy checks. Offline
checks cover email validation, DNS wire parsing, Kubernetes imports, OAuth
authorization, token refresh and bearer attachment. All three installed Python
environments pass dependency compatibility checks. Cyber's audit reports zero
High/Critical findings and four Moderate findings.

The DevLake source/publication contract suite passes 116 tests with two opt-in
source-build tests skipped locally; CI runs those source-build tests. The Go
helper, both gateway infrastructure test modules and the CEL utility compile,
and their modules verify. The additional legacy gateway Terraform assertions
have 91 identical failures on the base and patched revisions because they refer
to removed `modules/gateway/infra/modules` paths. They are not a new regression.

The first local Superplane run used a virtual environment inside the repository,
which a source-origin test classified as repository code. Moving the environment
outside the checkout resolved that failure. Five route-introspection failures
also reproduced with the old security dependencies under the already documented
newer FastAPI behavior. The repository's CI constraints resolve them; the 273
tests then pass with the new security dependencies.

Zoekt verification exercises both directions of old/new shard compatibility,
nonroot image readiness, unauthenticated rejection and authenticated search.
The final scan recognizes all four Go binaries and reports zero High/Critical
findings. Build, scan and publication records are retained separately from
deployment evidence. No workload rollout or live provisioning is performed by
this remediation.

## Published build inputs

| Artifact | Immutable digest |
|---|---|
| Zoekt | `sha256:300851a81193a685c0b7dd43f4d0f14d6fc8d8d21a764804205ef21ad9035be8` |
| Shared maintenance tools | `sha256:0623b0090781399f623eefe3fa7d61b6a247b30d928dc7846e8e7f688e5eb398` |

Registry manifest bytes and image configuration digests were verified against the
local artifacts. The shared artifact changes only Syft and Trivy among its tool
binaries and packages: the other eight files are byte-identical to the preceding
artifact. Updated source and module notices accompany the new binaries.

All six rebuilt binaries (Syft, Trivy and the four Zoekt executables) have zero
High/Critical matches using Trivy 0.76.2 and the database updated on 20 November.
The rebuilt Syft catalogs an installed Python package fixture. The rebuilt Trivy
scans the four Zoekt binaries with the local database. These checks use actual
executables; the image export verifies that the published scanners have the
same bytes as the scanned executables. See `scan-summary.json`,
`scanner-binaries.json`, `tools-acceptance.json` and the publication receipts.
