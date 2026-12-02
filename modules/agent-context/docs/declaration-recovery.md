# Continue a failed engine declaration

Use `agent-context-declaration-recovery.yml` only when a grouped deployment's
`Deploy Services` job succeeded and its only failure was the Gateway engine
declaration. The original failed run and immutable release receipt stay intact.
This workflow never deploys Context services or runs migrations.

A continuation is a protected `product-context-declaration-recovery/v1` JSON
receipt under the existing `product-context/release/` evidence prefix. It names
its reviewed helper source, the original release digest/run/attempt, the current
Gateway signed release and schema, the original qualified parser, and an active
Gateway release reservation. Review the complete original-to-current Gateway
source diff and record its SHA-256, review reference and compatibility rationale.
For new receipts, set `compatibility.gateway_diff_format` to
`git-tree-changes/v1` and hash the bytes returned by
`gateway_change_manifest(old_gateway_revision, current_gateway_revision)` in
`product-context-declaration-recovery.py`. Review the source changes normally,
and retain this manifest with that review. It binds every changed path, file
mode and Git object ID, including additions, deletions, symlinks and submodules.
Unlike rendered patches, its bytes do not depend on diff settings, attributes,
rename heuristics or binary compression. Receipts without the format field
retain their original patch-hash verification; they are never reinterpreted.
Existing Gateway migrations cannot change; the current migration heads must
match the released source. Other component identities and the Context schema
are inherited unchanged from the original receipt.

Publish the receipt to the existing deployment-evidence bucket at
`product-context/release/continuations/<recovery_sha256>.json`, using
`If-None-Match: *` and server-side encryption. Compute the digest from the exact
published bytes; never replace the original receipt. Each phase derives this
S3 location from the protected deployment account/environment and the dispatch
digest, then verifies the bytes, encryption and object version under its existing
AWS role. The digest selects evidence; it does not grant permission to publish it.
No new GitHub environment variable or Environments API permission is needed.
Existing release, parser, engine and activation-ledger bindings remain protected
workflow inputs and are checked during execution. Operators do not need to read
those variables through the GitHub API to dispatch this continuation.

If the original parser qualification has expired, perform a fresh qualification
of the **same image, source revision and cluster**. Preserve the original receipt
and protected URI/digest. Publish the new receipt immutably at
`product-context/parser/qualifications/<sha256>.json` in the same evidence bucket,
and add `renewal_sha256` to the continuation's `parser` object. Recovery reads
both receipts, requires the same protected identity and a newer completion time,
then runs all normal freshness, isolation, fixture and cleanup checks against
the new evidence. A renewal cannot select a different parser build or remove a
verification requirement. No GitHub variable needs to change for this renewal.

Dispatch on main with the reviewed `source_revision`, receipt `recovery_sha256`,
and environment. Reserve `gateway-release-dev` through the
existing maintenance workflow before preparing the receipt, and keep that
reservation active until the continuation has terminated. The continuation
holds `agent-context-deploy` throughout its three jobs.

1. Gateway authority reads the real parser receipt, verifies its isolation and
   freshness, the current signed Gateway release, all registered writers, both
   schemas, and installed Context images.
2. Context authority verifies the original successful service attempt against
   the existing activation ledger, then reserves **one additional recovery
   attempt** using the existing conditional-write budget mechanism.
3. Gateway authority repeats the live checks and declares the engines. It
   verifies the configuration and actual environment on every writer replica.

Each phase retains a private proof with the effective principal, S3 request IDs,
object versions and exact hashes. A failed preflight consumes no activation.
A failure after reservation remains counted. Rerunning completed jobs is refused;
reconcile the retained operation before preparing any new approved continuation.
IAM and Terraform state are not changed by this workflow. Reconcile any external
IAM fix into its original Terraform state before a later infrastructure apply.

The Gateway deployment identity also needs the dedicated
`adp:<environment>:context-release-observer` Kubernetes group. The automation
Terraform root assigns it when Context deployment is enabled; the Context root's
`release-observer.tf` prepares its RBAC with the isolated parser. It grants only
the verifier's named Context workload/configuration reads, Context pod inventory,
parser NetworkPolicy inventory, the Kubernetes API Service and the named parser
NodePool/NodeClass. It grants no secrets, exec, log or mutation access.
Do not substitute the shared `adp:trusted-deployment` group or cluster-wide View.
Apply this prerequisite through the normal reviewed infrastructure gate and
reconcile both original states before a later apply. The recovery itself never
grants access, changes parser isolation, or enables a Product to bypass admission.

If the current Gateway deployed successfully but its only failed job is
`Verify and activate daily pricing`, use `gateway-pricing-recovery.yml` for that
original run and deployed source. It runs the release's canonical finalizer
under Gateway authority and the release lane; it does not redeploy services or
repeat migrations. Partial refresh remains an explicit, default-off choice
after reviewing the source gaps. Retained rates stay stale, and freshness
alarms, transport checks, coverage checks and source verification remain active.

After successful recovery, add `pricing_recovery` to the continuation's
`gateway` object with its `run_id`, `attempt` (1) and `workflow_revision`.
Context verifies the signed S3 recovery archive, the exact original release
receipt, image and source, the original successful prerequisite jobs, and the
successful recovery run. The original failed run stays failed. Any other failed
Gateway job, incomplete inventory, changed attempt, missing signature or
unsuccessful recovery still blocks activation. Without this explicit reference,
the existing successful-Gateway-run requirement remains unchanged.
