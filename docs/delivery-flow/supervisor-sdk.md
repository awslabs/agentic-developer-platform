# Delivery Flow Supervisor runtime

The optional flow supervisor uses Claude Agent SDK through ADP's authenticated
Task host. One engine-created Task performs each check, with at most one active
check per flow. The owner selects a compatible Claude model in the existing
persona/model mapping screen; the default remains Opus 5.5.

The SDK has five custom tools: `inspect`, `steer`, `preview`, `recover`, and
`submit_report`. There are no shell, filesystem, git, deployment, merge, approval
or implementation tools. It does not launch subordinate agents. Model calls use
the existing Task gateway, frozen model binding, pricing, turn limits and budget
reservations. Neither provider credentials nor worker control credentials enter
the SDK process.

## Investigation and guidance

The supervisor can request fresh flow and node evidence, accepted prerequisites,
worker activity, current bound GitHub/GitLab PR status, and branch checkpoints.
Reads are bounded and always resolve through the Task's engine-created check;
the model cannot select a tenant, another flow, an arbitrary repository or URL.

Activity inspection also reads the current worker's retained assignment plan
and five recent authored explanations through its existing authenticated live
feed, even before a PR exists. It excludes raw tool activity and rechecks the
registered worker after reading. A four-second deadline and frame, byte and
event limits bound this optional evidence. Missing feeds and truncated history
are explicit limitations, not evidence that the worker is on track.

Steering is an advisory command addressed to a verified active worker and its
current attempt. The existing signed control channel checks authority again at
physical handoff. Commands may be queued while the SDK continues investigating.
Cancellation, disabling supervision, an owner/plan change or a different worker
attempt revoke outstanding authority. A queued command is not evidence of
delivery; delivery is not evidence that work succeeded.

The SDK emits distinct investigation and report-preparation progress updates
before finalizing its Task. Queued guidance remains eligible if that Task has
successfully finalized but the engine has not yet projected its valid report
onto the check. Failed, cancelled or invalid reports grant no such authority;
the flow, plan, owner, setting and worker-attempt checks still apply at handoff.

Workers retain context on their existing issue branches at
`.adp/supervisor/<flow-id>/<node-id>.md`. The supervisor reads those checkpoints
but cannot write or commit them.

## Recovery

The supervisor first obtains a two-minute preview bound to the current node
attempt, execution revision, claim generation, accepted plan and supervisor
setting revision. A recovery request must match that preview. The engine then
does one of the following:

- For a failed developer, run the existing automatic recovery eligibility
  checks. These verify the settled failure, failure category, backoff, budget,
  attempt limits, accepted repair permission and owner recovery preference.
  Eligible work becomes available for ordinary engine dispatch.
- For an existing nonterminal execution, request another normal reconciliation
  through the canonical execution store. The existing block, deadline, phase,
  status, claim and pending-action protections remain intact.

This does not implement a generic privileged resume. Human halts, approval gates,
disabled automatic recovery, exhausted allowances and unverifiable ownership
remain refusals. Platform defects and missing credentials must be reported.
Normal dependency, queue, CI and review waits are not failures.

Operation receipts are durable, attributed service decisions. Repeating the same
operation identifier returns its receipt; changing its payload is rejected.
Stale previews cannot move an execution. The SDK also retains failed/unknown
mutation requests so it does not blindly send them again. Each check allows at
most 24 tool operations and eight model turns, within the owner's tighter limits
and the existing USD10 per-check reservation ceiling. Actual model usage settles
through the existing Task ledger. The accepted flow budget is not enlarged.

An HTTP 409 from a supervisor tool is returned to the SDK as a rejected tool
result, so a conflict does not kill the check. Only the gateway's explicit
engine-lock rollback permits another identical mutation after a successful
fresh inspection. Other conflicts and unknown outcomes retain their original
receipt; authorization failures and server/transport failures still stop the
Task. Refusals are not presented as confirmed tool artifacts or successful work.

## Scheduling and visibility

The existing model-probe CronJob checks configured supervisor Task profiles as well as
ordinary SDK profiles. Both use the same dedicated identity, model allowlist,
daily slot/spend limits and real provider receipts. Proven evidence becomes
eligible for renewal before expiry (75% of its TTL, capped at 30 hours ahead);
failed evidence keeps its original cooldown. Renewal never extends proof
without another successful provider invocation.
Supervisor probes cover the platform default and explicit human supervisor
preferences, so unused compatible models do not consume ordinary agents' slots.

New installations retain the daily schedule and remain disabled until explicitly
configured. The default proof TTL is 48 hours, matching the existing dev setting,
so daily renewal has headroom. Custom intervals must be shorter than the renewal
window and evidence TTL. The daily cycle permits at most one attempt per profile;
a TTL of 24 hours or less cannot guarantee continuous coverage.
Insufficient probe budgets or provider failures can still prevent renewal.

If model verification is unavailable, the card shows **Supervisor needs
attention** with the reason. The existing check retries admission after proof
recovers, retaining its idempotency key and reservation. It does not restart the
delivery flow, bypass verification or create another paid check.

Enabling supervision makes a check eligible immediately. The scheduler examines
eligibility approximately every 30 seconds, normally schedules another paid
check ten minutes after completion, and wakes sooner for a new engine stall.
Normal waits with no active worker avoid paid advice. Disabled, paused, archived
and completed flows do not admit new checks.

The Supervisor card retains check summaries, guidance delivery/progress,
investigation and recovery receipts, and last/upcoming check-ins. Tool evidence
is also retained as Task output artifacts. Human evaluation gates remain owned
by the operator; the supervisor cannot accept them.

## Deployment compatibility

The supervisor persona now uses harness contract
`task-supervisor-sdk-messages-v2`. Its readiness probe requires a tool call using
automatic tool selection, because Opus 5.5 rejects forced tool choices. Final
report turns also use automatic selection and still require `submit_report`;
the prior text-only probe is not sufficient. Deploy gateway and worker images
through the environment's existing native release path, then verify fresh
readiness for the selected persona/model. The SDK driver ships in the standard
worker image independently of optional Cyber tools. No new IAM permissions or
database migration are required.
