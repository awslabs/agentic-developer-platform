# Story-card task progress and failure diagnostics

Story cards reuse the task board from Live Agent Activity. They show a collapsed
completed/total count, blocked count and progress bar. Expanding the card displays
the same checklist component, including parent steps and task filters. Claude
TodoWrite checklists and Codex boards retain their existing formats.

The shared `ExplanationEvents` publisher saves its latest sanitized assignment
plan to a run-local file. The Python worker reports changed snapshots every ten
seconds and flushes once before terminal reporting. Gateway stores the snapshot
on the authenticated run assignment. Visible story cards read it in the existing
activity batches on the graph refresh cadence (normally thirty seconds). No model call or persistent live
stream is opened by a story card.

The current attempt's newest assignment is selected before its board is read.
A newer run without a board does not inherit an older run's apparent activity.
Run identity, persona, attempt and observation time remain visible. A stopped
run's board remains available; tasks last reported in progress are not described
as currently running. Task counts are agent reports, never proof of review,
deployment or story acceptance. Removed tasks are not counted as completed.

Failure diagnosis is separate from the engine's current scheduling decision.
Cards show the recorded failure category, responsible role, recommended next
step and a link to that exact run. Known operations runtime diagnostics such as
turn limits, context limits and transport interruptions retain their meaning.
Unclassified failures explicitly say that the cause is unavailable. An operations
failure report can be expanded in the card after the existing evidence redactor
is applied. No report text authorizes a retry or overrides a hold.

Task text and operations report text are visible only to the dispatched run's
owner or a caller with tenant-wide activity access. Other flow readers receive
bounded diagnostic descriptions and an explicit restricted-board message.
The snapshot write uses the existing run reporting capability and requires an
active, started assignment. Out-of-order updates cannot roll the board back;
terminal assignments reject further snapshots.

## Rollout and limits

Apply migration `172_story_task_board` and deploy Gateway before deploying the
shared `adp-agent-runtime` image for Claude and Codex story agents, then the
frontend. Deployments with separate worker images must rebuild each image. Follow the platform's canonical deployment guide
for account selection and authorization. This change does not deploy itself.

The publisher is shared by Claude and Codex controls and benefits every persona
that emits an assignment plan through that existing feed. It requires live
explanations and run reporting to be enabled. A persona that has not emitted a
board displays an explicit missing-snapshot message. Older runs are not
backfilled; their retained transcripts remain the source for old checklists.

An abrupt worker loss can leave up to one reporting interval of progress
unrecorded. The card displays the observation time rather than asserting current
liveness. If a live preview was truncated or a checklist format is unfamiliar,
the original text remains readable but no partial completion total is shown.
