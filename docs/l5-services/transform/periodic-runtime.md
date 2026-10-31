# Periodic runtime status

The installed minute repair worker produces opt-in Transform schedule occurrences
through the shared bounded schedule cursor. The producer initializes each current
configuration revision at the present time; enabling a schedule does not run old
occurrences. Numeric five-field UTC cron expressions are supported. A missed
occurrence older than five minutes is recorded as rejected, and the cursor moves
forward without historical catch-up.

For `source_policy: pinned`, the worker sends only the durable receipt key to
`POST /internal/v1/l5/transform/schedule-admissions`. Gateway resolves the current
configuration owner, scoped consent, Product sources, binding, selected provider,
immutable executor qualification and test policy before common budget and source
admission. The authenticated caller and retained run remain service-attributed.
Repair can call only its own schedule admission endpoint, and cannot obtain
provider credentials. The existing Transform broker policy retains its exact
selected package, region and time limit.

Duplicate occurrences retain the first source and run identity. Admission replay
rechecks current authority and does not capture sources or dispatch another run.
Schedule admission creates no Context/Insights contribution, PR, merge or deploy;
result publication remains separate durable work with its own authority.

## Required remaining branch work

The original [architecture](architecture.md#events-publication-and-reuse) and
[TF06](stories/TF06.md) require resolving a configured branch to an immutable source
once per occurrence and retaining that source on retries. This requirement remains
incomplete in the installed runtime. The existing lower-level receiver can freeze
a source supplied by an authorized resolver and preserves it on replay, but the
installed owner-consent and Product capture contracts authorize exact configured
commits. They do not grant access to future commits on a branch.

A configured branch schedule therefore records `source_resolution_unavailable`
without starting work. A branch receipt sent directly to schedule admission is
denied with `branch_schedule_authority_unavailable`. To use the supported path,
select a pinned commit, review the changed configuration and authorize its exact
source scope. Retrying an unsupported branch schedule cannot complete it.

Completing branch execution requires an explicit owner-consent contract for the
selected repository and branch, a Product-owned resolver that freezes and retains
one commit per UTC occurrence, and a work grant restricted to that occurrence's
commit. Resolution must recheck current consent and source rights before and after
readback; concurrent delivery and recovery must retain the first committed freeze.
It must not expand existing exact-commit grants or repin an admitted occurrence.
TF06 owns this contract and TF07 owns installed end-to-end evidence.

Offline factory-to-Gateway tests verify the pinned path, revocation and drift
denials, source capture and duplicate suppression. They are not native periodic
acceptance evidence. The TF06/TF07 periodic acceptance rows remain incomplete until
required branch behavior and installed live evidence are verified.
