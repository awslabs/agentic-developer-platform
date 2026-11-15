# Record a scoped evidence review

A verification packet can cover retained requirements without completing the
larger delivery node that also owns unrelated work. An authenticated human plan
approver can record acceptance or requested changes for that packet through
`POST /orchestration/flows/{flow_id}/evidence-reviews/preview`, followed by
`POST /orchestration/flows/{flow_id}/evidence-reviews/accept` with the returned
`expected_snapshot`.

The request names each subject by its HTTPS or S3 reference, pins its requirements
SHA256, declares its criterion IDs, and supplies exactly one result and supporting
references for every declared criterion. It also pins the immutable packet
reference and SHA256 and the flow's accepted plan version and hash. Acceptance
requires every declared result to be `passed`. A `changes_requested` review can
retain failed, blocked or unexecuted results. References cannot contain credentials
or query strings; use durable locations rather than signed download URLs.

This is a human review record. The endpoint does not download the packet, verify
its contents, or discover omitted requirements. The reviewer must authenticate
the underlying evidence and check the complete intended scope before submitting
the decision. The response explicitly reports `evidence_verification: human_review`.
When an operator agent acts under delegated owner authority, its `delegation_note`
must say so; the record must not imply the owner personally inspected the packet.

The append-only decision records the authenticated reviewer, reason, exact scope,
requirements, packet and results. Read it through
`GET /orchestration/flows/{flow_id}/evidence-reviews/{decision_id}` using the same
plan-approver permission. Reusing a `request_id` with identical content returns
the original decision, including after a later plan amendment. Reusing it with
different content is rejected. A new review uses a new request ID and retains
the earlier decision.

Recording the review does not transition a node, waive an evaluation, change a
budget, settle an accounting gap, renew execution authority, or complete a flow.
Existing machine evidence and node-completion contracts remain mandatory. A
catalog-only packet, for example, cannot complete an onboarding node that also
requires other Product journeys. Link the scoped decision alongside the packet
when reporting the accepted requirements; assess the larger node separately.
