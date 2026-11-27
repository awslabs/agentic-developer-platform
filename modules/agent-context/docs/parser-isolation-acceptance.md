# Parser isolation: interim source boundary and remaining acceptance

## Structural engine declaration

The existing grouped release may declare `scip-v1` only with a retained
`product-parser-qualification/v1` receipt from real Kubernetes fixture Jobs.
Set protected `ADP_PRODUCT_PARSER_QUALIFICATION_URI` and
`ADP_PRODUCT_PARSER_QUALIFICATION_SHA256` to its exact evidence object and digest;
the object must be below `product-context/parser/` in the selected release
receipt bucket. A flag alone cannot enable the engine.

Qualification must be less than 24 hours old, bind the parser digest to the
selected ingestion source revision and target registry/cluster, and demonstrate
Python and TypeScript fixture facts, hard deadline enforcement and deletion of
all original Jobs. It must retain process and network denial observations and
UID/spec digests of the deny-all policy and dedicated NodeClass/NodePool. The
release verifier compares those bindings with live isolation and checks Door,
ingestion and Gateway images/schema before writing the engine ConfigMap. All
serving Gateway writers must read back the qualified parser image.

Runtime qualification is preparation, not Product indexing acceptance. Native
configuration/indexing admission and budget gates still apply. Full publication
requires successful outputs for every detected supported language family;
a crashed language indexer cannot be hidden by another language's success.
Source-only external references and dynamic calls retain explicit uncertainty.
The inline publication limit is 2,048 records; larger repositories use bounded
partitioning and [paged publication](paged-structure-publication.md). A successful
full publication is still required for repository acceptance.

## Product structural runtime

Product ingestion has a separate, disabled-by-default Kubernetes backend in
`product_parser_backend.py`. Its callback checks the current native indexing
operation, Product configuration revision, source grant and ingestion attempt.
The Gateway reserves the Job in the attempt metadata before creating it. An
uncertain creation can be observed on retry; it cannot create another Job.

The prepared parser namespace denies all ingress and egress. Source bytes pass
through a fixed API exec command to a staging init container. The parser init
container receives read-only source/input mounts and no tokens, credentials or
shared volumes. Output export begins after the parser container terminates.
Image, Pod ownership, mounts, permissions and resource bounds are checked on
every transfer. Cleanup deletes only the original Job UID; its hard deadline
also covers an interrupted worker. Cleanup can finish after source revocation
without authorizing another parse or releasing any source/result bytes.

This backend indexes Python and TypeScript/JavaScript source without downloading
dependencies. Unresolved external and dynamic calls remain unknown. Inline
publication retains its 4 MiB evidence and 2,048-record limits. Larger results
use the bounded page protocol; callback requests and displayed neighborhoods
remain bounded independently of the complete publication. Map display remains bounded to 200 components and reports truncation.
The connected Coach revision measured 1,307 records, 354 known calls, 261,751
source-evidence bytes and approximately 1.94 MB of qualified record JSON.
These offline measurements establish sizing only, not live acceptance.
A repository exceeding the paged protocol bounds must fail explicitly; it must
not be reported as fully indexed.

Preparation uses `product_structure_parser_prepared`, which defaults to false.
Jobs select dedicated `adp.io/product-parser=isolated-v1` capacity. For EKS,
`product_parser_nodes` creates a separate, tainted NodeClass/NodePool with
`DefaultDeny`, network-policy logs and a process limit, using an existing node
role. It scales down when empty. The namespace admits at most two parser Pods.
This label describes prepared capacity, not completed runtime qualification;
the release check must verify the actual node and network denial. No shared
validation or transformation pool is relabeled or reused.
The parser image uses the existing ingestion builder/repository with a distinct
`parser-<source revision>` tag. It never replaces a serving ingestion tag.
Preparation and merged source are not engine activation. Before declaring
`scip-v1`, verify the built image, real Kubernetes transfer, enforced network
denial, absence of credentials, timeout cleanup, and the admission contracts.
Then verify native publication for the selected Product as the final acceptance
step. The engine release allowlist remains closed until runtime qualification
is supplied.

## Historical legacy boundary

PR #6069 is an interim fail-closed repair for #6059. It does not complete #6059
or authorize deployment. Production has no canonical grant issuer and refuses
structural parsing. Even with injected test grants, ingestion refuses external
publication until server-owned asset and graph authority are integrated. It
never falls back to parsing in the credential-bearing ingestion process.

The ingestion source is a fresh private clone per invocation, removed on every
return path. No persistent source-reader snapshot is published by this path;
existing readers must not interpret this as a refreshed persistent checkout.
Validated parser output is frozen before handing it to a consumer. Validation
alone does not confer S3 or Neptune write authority.

Docker requires an immutable image identifier, no network, a read-only root and
source, non-root identity, dropped capabilities, bounded memory/processes/tmpfs,
and forced container removal on completion and timeout. The subprocess backend
is an explicit test seam, unavailable through the production selector. A local
Docker test does not establish Kubernetes CNI or production workload isolation.

Before production activation or issue closure, the owning stories must supply:

- A09/S12: canonical server-verified run, tenant, asset, attempt and source-commit
  bindings. The current `ProductionAuthorizer` denies all requests. Test grants
  are synthetic and must never become a production fallback.
- Fetch authority: approved exact source/registry destinations, immutable source
  revision, expiry and cancellation, transport-level byte/deadline limits and
  redirect enforcement. Current dependency preparation has post-fetch size
  checks, not a transport-level byte quota. npm/Go client behavior alone is not
  sufficient evidence for that boundary.
- Offline dependency handoff: demonstrate TypeScript and Go indexers consume
  prepared artifacts without resolver downloads or repository-controlled
  configuration. The current `/deps` mount is not yet wired into those indexers.
- Publication authority: exact server-approved S3 objects and a graph-specific
  Neptune mutation contract, replay protection and conditional commit. The
  prototype publish grant is insufficient for ambient graph writes. The legacy
  ingestion writer must remain unreachable from this path until replaced.
- Source-reader handoff: scoped publication of the verified fresh source for
  downstream readers, plus explicit legacy persistent-data disposition.
- Runtime acceptance: actual job creation/staging, immutable image admission,
  absence of tokens/credentials/shared platform mounts, enforced CNI denial
  including metadata, resource exhaustion/timeout cleanup, and successful
  allowed parsing/publication under canonical grants.

Track each acceptance item on #6059 and its A09/S12 dependencies. Do not close
#6059 based on merged source, mocked backend tests, or synthetic grant success.

## Local review evidence (2026-09-25)

The reviewer built the parser image locally and exercised the real Docker
backend with a fresh Python fixture and synthetic three-stage grants. The
indexer produced a nonempty SCIP file; the normal output validator accepted its
size/digest/bindings. Checks inside the running container confirmed UID 1001,
no AWS/GitHub environment credentials or service-account token, denied writes
to source/root, and denied connections to an external address and EC2 metadata.
The container was removed and the caller's source stayed unchanged.

This test exposed and repaired inherited source-directory permissions,
`scip-python`'s dependency on Git version metadata, and Docker archive copying
of tmpfs output. Output now uses a bounded regular-file archive export;
container removal precedes validation/consumption. No ECR image was pushed,
no Kubernetes job deployed, and no canonical production grant was issued.
