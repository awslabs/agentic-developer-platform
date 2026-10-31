# Bounded human observations for L5 release evidence

The gateway can record what a selected signed-in human saw in a Product view.
These records provide attributable partial evidence. They do not complete a
release check, qualify a native provider, approve a flow, or replace machine
collectors. Every response and observation retains
`release_check_completed: false` and `native_qualified: false`.

## API

All paths are relative to the gateway's operator API:

| Method | Path | Purpose |
| --- | --- | --- |
| POST | `/orchestration/flows/{flow_id}/l5-observations/prepare` | Prepare one bounded observation. |
| GET | `/orchestration/flows/{flow_id}/l5-observations/{challenge_id}` | Revalidate and read the observation and sanitized launch progress. |
| POST | `/orchestration/flows/{flow_id}/l5-observations/{challenge_id}/observe` | Record the selected human's displayed facts or mismatch. |

These routes require an access JWT for a current human workspace member,
`PLAN_APPROVE`, and a successful logout-revocation check. Preparation additionally
requires platform administrator authority. The preparer must remain the
original release policy owner and the selected Product/configuration owner.
Service/IAM actors and caller-supplied identity claims cannot record observations.

Preparation selects the node, expected plan version/hash/attempt, verified
workflow action, Product/project/service/binding, original required check,
observer, subject, optional exact result, and reason. The strict request model
is `PrepareObservation` in `l5_observation_contract.py`.

The server reconstructs the accepted contract, current execution claim, verified
correlated workflow receipt, effective release revisions, current Product and
team visibility, relationship/configuration/binding revisions, and selected result.
It also verifies the locally installed L5 wheel/schema identity. Full deployed
gateway/frontend/worker identity remains independent machine evidence.

Supported subjects are configuration display and result display for Security,
DevOps, FinOps, Well-Architected, and Transform. DevOps additionally supports
native UI display and native access denial. A check must occur in the original
accepted delivery contract; the endpoint's allowlist does not add checks.

Challenges expire at the earliest of 30 minutes, the preparer's session expiry,
policy expiry, and workflow receipt validity. The selected human records the
snapshot hash and only the displayed revision, result identity, or native
hostname appropriate to that subject. Arbitrary evidence URLs, pass flags,
source revisions, and actor IDs are rejected. Repeating the same recorded body
is idempotent; changing an existing observation is refused.

Records use the existing append-only `OrchestrationDecision` log. They do not
alter flow state, attempts, retry caps, release checks, browser policy, or native
resources. A selected negative-access observer receives no foreign Product
snapshot.

## DevOps launch receipts

The existing browser-launch route accepts the optional
`X-ADP-Observation-ID` header. This binds a manually requested launch to the exact
human, target binding, and configuration revision in a prepared challenge. No
automation is started by preparing or reading an observation.

The server commits `prepared` before entering the launch path and commits
`provider_started` after fresh scope validation immediately before requesting a
provider session. It then records `issued`, `denied`, or `unknown`. These separate
transactions survive rollback of the original HTTP request. A challenge permits
at most one launch, including lost-response retries. Read the `launch_attempt`
receipts to investigate an uncertain outcome instead of repeating federation.

A denial can report `provider_session_calls: 0` only before the provider marker.
After that boundary the count is unknown, never an invented zero. Denials retain
a bounded error code and HTTP status. Receipts retain no federation URL, token,
ticket, or credential. A human's native display/denial observation must reference
the exact server-owned receipt chain; reads revalidate that chain.

## Integration still required

Static display evidence does not establish configuration changes, check/replay
effects, successful native jobs, independent artifacts, or full UI/CLI/MCP parity.
Each original release criterion still requires its own complete evidence.

This foundation provides no service-authenticated driver retrieval/export route.
Copied response JSON, screenshots, and browser state must not be treated as
verified release success. A future read-only adapter should:

1. Authenticate the existing protected execution identity or verified workflow
   OIDC identity, then derive its release authority without accepting a human
   identity from the caller.
2. Revalidate the stored observation against the exact source/definition,
   workflow run and attempt, correlation, original delivery contract digest,
   Product scope, fixture, result, and check selected by the driver.
3. Return the verified partial observation and immutable decision references,
   keeping native facts and machine evidence separate.
4. Publish the complete result through the existing OIDC evidence publisher
   only after every original criterion is satisfied.

That integration requires separate review; no new signing service or key is
introduced here.
