# Executor kubectl dependency rebuild

This rebuild retains the Kubernetes v1.31.4 command source at commit
`a78aa47129b8539636eb86a9d00e31b2720fe06b`, while replacing vulnerable Go and
library dependencies. `dependencies.patch` contains the complete reviewed module
change; the build never runs `go get` or resolves floating versions. The binary
reports `v1.31.4+adp.security.3` and a modified tree. The second downstream
revision pins `golang.org/x/oauth2` v0.27.0, including the upstream fix for
CVE-2025-22868. The module and checksum changes are retained in the patch.

The image retains this client for Kubernetes 1.31 and 1.32. It also builds
Kubernetes v1.34.13 at commit `5bafe0f04b114c29e7bda3bd2d08919a8457b8d7`
for Kubernetes 1.33 through 1.35. Both selections obey Kubernetes' supported
client/server skew of at most one minor. Preserving the old executable does not
extend upstream support for Kubernetes 1.31.

Source archive: https://github.com/kubernetes/kubernetes/archive/refs/tags/v1.31.4.tar.gz
SHA-256: `ff3a2e9cae3b4734be4a6cdfeb933830c63219eaeda05cc4e59b7559fcde52b0`.
The final image retains upstream license notices alongside this build description.

The third downstream revision uses Go 1.26.9, x/net v0.60.0 and x/text v0.42.0
to fix the October 8 Go advisories GO-2026-6603 through GO-2026-6613 and
GO-2026-6629. The Kubernetes command source and supported minor stay unchanged.

The 1.34 source archive is
https://github.com/kubernetes/kubernetes/archive/refs/tags/v1.34.13.tar.gz,
SHA-256 `20d62028fd9d2c05549d34aaefcc840d6f6a9b94aea4cfe75c366f9c5a4067b3`.
`dependencies-1.34.patch` raises its Go module selections to the same reviewed
Go 1.26.9/x/net/x/text repair, while retaining its already-fixed oauth2,
spdystream and newer upstream websocket dependency. `build-1.34.sh` reports
`v1.34.13+adp.security.1`, the original commit and the modified tree truthfully.
Dependency download is separate from readonly, network-disabled compilation.
Both clients and their upstream licenses are retained in the runtime image.

The reviewed `kubectl` executable is a small selector. Its ordinary local
`version --client -o json` response preserves the original client's provenance
and advertises the supported server minors. Bootstrap selects the client using
the version in its freshly verified AWS cluster identity, before Kubernetes
network I/O. It never infers a target from ambient configuration or downloads
a client at runtime. Without a selection, only local config, client-version
and help commands are available. An explicit unsupported version refuses;
there is no fallback. Selected invocations replace the selector process, keeping
the existing operation checks, process-group deadlines, credentials and output
bounds. A standalone upstream client is accepted by bootstrap only when its
reported version is within one minor of the verified server.
