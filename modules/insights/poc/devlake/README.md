# Optional DevLake artifact finalization

The POC publisher accepts only a pre-registered, exact image intent in a protected
DynamoDB ledger outside the removable cell. Neither pull requests nor ordinary
ADP deployments create this ledger, select a module, or publish images. The
scheduled and manually dispatched finalizer workflow records independent recent
probes. Publication and its checks refuse to proceed without both probes and a
matching digest, repository and pinned finalizer revision. A probe tests scoped
ECR read access and simulates the cleanup policy; it does **not** perform or
prove a live deletion. Artifact retirement and independently verified cleanup
receipts are separate work; do not treat a probe as live acceptance.

Before creating any POC-owned resource, an authorized operator must establish a
private, non-cell DynamoDB table with `pilot_id` as its sole string partition
key, active server-side encryption and point-in-time recovery. Its IAM policy
must allow only the chosen finalizer role to write pilot records and the chosen
publisher role to read them. The finalizer role additionally needs scoped ECR
read and image-deletion authority and IAM policy-simulation permission. Restrict
both GitHub environments to the default branch; allow the scheduled workflow to
run without a human approval wait, while preserving the separate manual path.
Provisioning these resources is an operator action, not a prerequisite for
running offline tests. Never commit the real registration or workflow bindings.

The operator configures `ADP_DEVLAKE_PILOT_ID`, `ADP_DEVLAKE_LEDGER_TABLE`,
`ADP_DEVLAKE_ACCOUNT`, `ADP_DEVLAKE_REGION`, `ADP_DEVLAKE_FINALIZE_ROLE`,
`ADP_DEVLAKE_PUBLISH_ROLE` and `ADP_DEVLAKE_FINALIZER_REVISION` in the protected
workflow environments. The finalizer checkout is pinned to that exact approved
commit so expiry cleanup can continue after the default branch advances. Configure
`ADP_DEVLAKE_CONNECTION_LABEL` with the selected publisher connection in
`adp-devlake-publisher` and with the selected finalizer connection (from
`ADP_DEVLAKE_FINALIZE_CONNECTION_LABEL`) in `adp-devlake-finalizer`. Set these
same environment variables for the private operator registration command.
Credentials must come from the selected `adp-cred` broker connection; ambient
AWS credentials are not used. The broker must return the exact account and role.

For example, the **private** registration JSON for one component has this
shape (replace all fictional values, revision, digest and future expiry after
building the pinned source; the pilot ID is `devlake-` plus the pinned revision):

```json
{
  "pilot_id": "devlake-aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa", "account": "123456789012", "region": "us-east-1",
  "operator": "example-operator", "finalizer_revision": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "expires_at": "2030-01-01T00:00:00Z", "poll_seconds": 3600,
  "deadline_seconds": 7200, "probes": {},
  "artifacts": {
    "api": {
      "repository_uri": "123456789012.dkr.ecr.us-east-1.amazonaws.com/devlake-poc/api",
      "digest": "sha256:bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
      "tag": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa-api", "state": "registered"
    }
  }
}
```

From a private operator workstation checked out at the pinned revision, with
configured connection and ledger variables, run
`python3 modules/insights/poc/devlake/finalize.py --register /private/pilot.json`.
Registration is conditional: it refuses an existing pilot, forged probes, or
an ECR tag already present from a previous accepted publication.
The operator then dispatches `Insights POC artifact finalizer` manually and
verifies the hourly scheduled run on the default branch before selecting manual
publication. Check the ledger for both current probe records and the exact
resource intent. A new revision needs a newly registered pilot and both probes.
If either job, role, policy simulation, ledger protection, expiry or digest
check fails, no publication receipt is issued. Live registry readback and actual
cleanup authority still require the authorized deployment owner to verify them.

The same protected workflow accepts a manual `abort` or `failure` action by the
registered operator; its hourly schedule requests finalization on expiry, even
when delivery stopped. A manual `hold` names only a component already in the
ledger and requires a successful image readback before recording operator
approval. Terminal requests fence new publication checks. The worker acquires
an expiring per-image lease, tries each owned tag at most three times, and
records a private absence or retention receipt only after separate ECR
`batch-get-image` and `list-images` checks. A lost deletion response can be
reconciled on retry; a wrong digest, held image loss, authority loss or exhausted
attempts stays incomplete and requires operator investigation. A missed
polling or terminal-cleanup deadline is recorded and escalates to the registered
operator; a manual resume does not reset the attempt limit. If the protected
publisher job fails, a separate protected finalizer job requests failure
cleanup. The actor dispatching publication must be the registered operator;
otherwise that request is refused and the operator must resume it manually.
Old accepted
images with other tags and shared resources are never deletion targets. The
ledger retains the original request, attempt count and any remaining held
artifact cost; a completed receipt is not evidence of a live run unless its
record is independently checked under the authorized account and role.

## Shared CLI merge ordering

A POC PR that edits the shared CLI capability contract runs
`modules/insights/poc/devlake/scripts/verify-poc.sh` (or its `--preflight-only`
entry point in `DevLake POC / verify`) against the PR's checked head. It must
find independently reviewed Security PR #9132 merged into the **current** main,
with successful `L5 contract and module tests`, `Lint` and `Test` check runs
from GitHub Actions and no other failed or unfinished predecessor checks. The
PR head must contain that merge and current main, and the checked-out tree must
be the same candidate. Unchanged PRs do not need this cross-flow check. An
unmerged predecessor, stale branch, missing review, skipped required check or
inaccessible GitHub evidence refuses verification; no build or publication
rights are inferred. PR validation only reads GitHub; the required-check list
is pinned to this reviewed predecessor contract rather than guessed from
unreadable branch-protection settings.
