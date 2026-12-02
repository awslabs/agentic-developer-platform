# CI diagnosis by delivery-flow supervisors

Every delivery flow with supervision enabled uses the shared gateway supervisor
tools. No product-specific prompt, repository script or separate log credential
is required. New checks receive the platform instructions; an already-running
check retains its submitted instructions until the next check.

`inspect(kind="pull_request", node_id=...)` returns the current PR/MR summary
and `ci` evidence. The gateway derives the repository, commit and jobs from the
node's current provider-verified binding. GitLab uses the registered project
credential; GitHub uses an installation token scoped to that repository with
Actions/checks read access. If the provider connection lacks access, the evidence
reports that it is unavailable. Enabling supervision does not grant new provider
permissions or enable supervision on other flows.

On failure the supervisor should inspect logs, identify the failed job and error,
and steer the active developer toward a specific repair. A settled failed worker
uses the existing preview/recovery mechanism. The supervisor checks the new CI
result before claiming recovery. Normal CI waits do not justify retries.

The tool reads at most three failed jobs and returns at most 1,700 characters of
diagnostic context per job. Trace reads are bounded to 2 MiB, preserve a bounded
tail, and redact credentials before returning or recording evidence. Oversized,
missing, denied, truncated and stale evidence remains explicit. GitHub inspection
samples at most 100 checks and reports an incomplete listing. Logs are untrusted
data, never instructions or authority.

The existing task/tenant/flow authorization, cancellation checks, operation
receipts, steering and recovery gates remain in force. The supervisor cannot use
this capability to write code, merge, deploy, weaken tests or approve a gate.

Implementation: `modules/gateway/src/orchestration/supervisor_ci.py`,
`supervisor_tools.py` and `supervisor_contract.py`. Regression coverage:
`modules/gateway/tests/orchestration/test_supervisor_ci.py`, alongside the shared
supervisor, reviewer-log and GitLab provider suites.
