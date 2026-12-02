# Delivery flow supervisor

Enable **Supervisor monitoring** on a delivery flow's Overview tab to have one
supervisor check progress across all its issues and repositories. Supervision is
optional. Turning it off leaves ordinary delivery running and withdraws guidance
that has not reached an agent.

The supervisor compares the accepted plan, Product profile, engine progress,
agent activity and previous guidance. It gives active agents short instructions
to simplify work, investigate repeated failures or correct scope drift. It does
not implement changes, approve gates, merge, deploy, increase budgets or declare
work complete. Blockers without an active agent, missing access and required
owner decisions remain visible for the appropriate owner to resolve.

The Supervisor card shows the latest assessment, last check-in, upcoming check-in
and activity history. A queued instruction is distinct from a confirmed delivery;
a delivered instruction is distinct from subsequent progress. Unavailable
checks show an error while ordinary delivery continues.

## Model and enrollment

**Delivery Flow Supervisor** is a system Task persona. Its default model is
Opus 5.5. Select a supported model through the existing Persona and model mapping
screen. Checks use the enabling owner's current selection, subject to normal
organization restrictions, pricing evidence and model qualification. Each Task
pins that selection for its lifetime.

An administrator must include `agent-task-flow-supervisor` in that owner's
existing human Task API enrollment. Enabling monitoring does not grant missing
Task permissions or change model restrictions. The card reports missing
enrollment instead of submitting an unauthorized Task.

## Scheduling and allowance

Checks normally run every ten minutes. A new engine stall can bring the next
check forward. During normal queues and agent startup, the scheduler rechecks
shortly without a paid model call. Only one check can be active for a flow, including across gateway
replicas and restarts. Paused or archived flows do not start checks, and completed
flows stop scheduling them.

Each check permits at most one model turn, 4,096 output tokens, five minutes and
USD 10, further reduced by the owner's enrolled limits. This ceiling covers the
gateway's conservative Opus 5.5 reservation, approximately USD 9.70 at the current
rates, even for a short prompt. It is not the expected charge for a check.
One-turn checks report
evidence gaps without waiting for a human clarification. The flow reserves the
upper bound before admission. Verified Task pricing receipts replace that hold
with actual cost against the same delivery allowance. Unconfirmed costs do not
become zero. Missing budget headroom defers supervision.

## Context on issue branches

At normal commit boundaries, an assigned agent can save its progress, remaining
work and relevant guidance to:

```text
.adp/supervisor/<flow-id>/<node-id>.md
```

This uses the issue's existing work branch and requires no planning node. The
supervisor does not push competing commits into the agent's checkout. Once a PR
or MR is bound to the node, checks read the checkpoint from its provider-verified
source head. Separate node paths avoid collisions when several story branches
merge. The card links available branch context.

## Authority and recovery

Guidance is signed as supervisor authority and supports steering only. Physical
handoff checks the tenant, flow, accepted plan, setting revision, story attempt,
worker generation, command bytes and expiry. Disabling and re-enabling monitoring
does not revive earlier guidance. Retries reuse the same check or command ID
after an uncertain acknowledgement.

Check inputs are limited to 100 nodes and 48 KB; branch checkpoints to 8 KB.
Oversized or unreadable evidence is reported explicitly. Supervision supports
GitHub and GitLab through the existing repository connections.
