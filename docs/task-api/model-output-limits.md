# Incomplete model output during a Task

A Responses provider can return `status=incomplete` with
`incomplete_details.reason=max_output_tokens`. This is a known billed outcome
when its usage is valid and the measured output equals the admitted request cap.
ADP records the usage through the normal Task accounting path and retains a
digest of the original response. Pricing uncertainty retains the existing hold.

The gateway discards every output item from that response, including partial
tool arguments and opaque reasoning. None may execute or enter tool history.
The worker and SDK proxy accept only an empty incomplete response with the exact
reason and matching usage. Completed responses retain their strict contract.

The Task harness can continue the same SDK thread and workspace at most twice,
asking for smaller calls. Each continuation rechecks authority and consumes the
existing model-call, tool-call and deadline allowances. Unknown provider or tool
outcomes, malformed usage, cancellation, progress failures and other incomplete
reasons remain terminal. A failed historical Task is not reopened by this fix;
its outcome and accounting require separate evidence-based reconciliation.

The local `codex-harness/test/sdk-token-limit.mjs` fixture exercises the pinned
SDK against the real session, proxy and MCP transport without external inference.
It verifies retained history, no repeated tools, bounded continuation and stops
on exhausted allowance, revocation, cancellation and unknown output.
