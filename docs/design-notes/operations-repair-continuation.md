# Continuing a retained operations repair

An operations worker can finish unsuccessfully after publishing a valid repair
PR, for example while its required checks are still pending. Refusing deployment
of an unmerged repair prevents an incorrect release, but does not complete that
delivery. The engine now continues that published repair on its scheduled ticks.

The controller verifies the accepted operations, merge and deployment authority,
the original protected assignment and terminal report, and the released work
claim. It records a service continuation decision and transfers the same claim
to a new generation. The node keeps its original attempt number and the failed
worker report remains unchanged. No new agent is dispatched. Flow pauses, halts,
revoked authority, policy limits and unresolved provider effects prevent transfer.

The continuation uses the existing repair qualification and merge implementation.
Pending checks remain an automatically scheduled wait. A qualified merge produces
the normal repair merge receipt, which advances the source and workflow pins.
Only then can the existing Actions dispatch implementation launch the accepted
workflow with its reviewed inputs. The runner reserves each merge or deployment
effect before provider I/O and reconciles an uncertain response before retrying.
Repeated observations do not consume worker attempts or deployment allowances.

Completion requires the correlated signed workflow context and independent runtime
verification against the accepted target. A successful Actions run alone cannot
pass the node. The controller records its own completion and releases its claim;
it never manufactures a successful worker report or accepts a human evidence gate.
The flow UI shows the engine's continuation status and next scheduled check.

The first version supports a single accepted deployment workflow and target per
operations story. A failed deployment remains visible with its actual outcome;
this continuation does not grant additional code repair attempts. Missing or
ambiguous provider evidence remains a scheduled observation or an explicit block.

Regression coverage includes a three-attempt terminal failure, changed and revoked
authority, pending checks, a provider-accepted dispatch whose response was lost,
process restart, source pin advancement, signed receipt settlement and unchanged
historical worker outcomes. The existing repair and runtime verification suites
continue to cover the provider and target evidence boundaries.
