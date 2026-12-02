# Task boards and incremental evidence

A Task can start from an immutable work plan attached as a JSON artifact. The
selected agent reads the plan, retrieves the evidence needed for each item, and
records progress. Task details and Product repair views show the same live board.
The caller still selects a registered persona; the board grants no permissions,
changes no budget, and does not replace the persona's completion checks.

## Submit a board

1. Upload evidence through `POST /v1/task-artifacts`. Retain each returned artifact
   ID, version and SHA-256.
2. Create a JSON board with `schema_version: "1.0"`, `kind: "task_board"`, a
   `title`, shared `acceptance_criteria`, and `items`. Each item has a stable `id`,
   `title`, optional `description`, `dependencies`, `input_refs`, and nonempty
   `acceptance_criteria`. Dependencies must identify items in the same board and
   form an acyclic graph.
3. Each input reference contains `artifact_id`, `content_sha256`, and an optional
   RFC 6901 `pointer` selecting a JSON value. Use an empty pointer to reference
   the entire artifact. Shared constraints can be referenced by several items.
4. Upload the board as `application/json` through the same artifact endpoint.
5. Submit the ordinary `POST /v1/tasks` request. Include the evidence and board
   IDs in `artifact_ids`, and identify the board through
   `inputs.task_board: {artifact_id, version: 1, content_sha256}`. Preserve the
   same request and idempotency key when recovering an ambiguous submission.

The complete definition is in
[task-board.schema.json](contracts/v1/schemas/task-board.schema.json). Existing
requests without `inputs.task_board` keep their current behavior. The initial
release accepts caller-supplied boards; it does not create a board automatically
for an unstructured Task.

## Agent execution and progress

The agent starts with an evidence inventory and instructions to read its board.
It can use four tools bound to its admitted Task:

| Tool | Purpose |
|---|---|
| `task_board.read` | Page through the immutable plan and its recorded progress. |
| `task_artifacts.list` | List attached artifact metadata. |
| `task_artifacts.read` | Read a bounded UTF-8 portion of an artifact or selected JSON value. |
| `task_board.update` | Record statuses, activities and evidence for a batch of items using the expected board revision. |

Reads include immutable digests and an explicit next offset. An agent must
continue reading when evidence remains; receiving a digest or the first page is
not proof that it reviewed the whole item. All calls use the existing
authenticated tool receipts and current Task authority.

Item states are `pending`, `in_progress`, `validating`, `done`, and `blocked`.
Updates preserve the item definition. A done item requires result-artifact
references and completed dependencies. These states describe agent progress;
the existing independent validation and publication checks still decide whether
a developer Task can complete. A developer Task cannot complete with unfinished
board items. Other report-producing personas can report blocked items honestly.

An update supplies `expected_revision` and `updates`, containing 1–32 distinct
items with `item_id`, `status`, `activity`, and `evidence_refs`. The batch commits
atomically as one revision. Invalid transitions, evidence or dependencies refuse
the whole batch. Group updates keep progress reporting from consuming a model
turn for every individual card transition.

For an admitted board Task, `repository.write` and `repository.commit` require
at least one explicitly reported `in_progress` item. `validation.run` requires
an explicitly reported `validating` item. The trusted host reads the current
board before these operations. When a milestone is missing, it records a
confirmed tool error with `task_board_update_required` and
`operation_started: false`; the agent can update the relevant items and make a
new tool call within its existing allowance. Replaying the refused call retains
that result and performs no operation. Artifact and repository reads remain
available so the agent can investigate before deciding which items to work on.

The host never selects item IDs or moves cards from a tool name or changed file.
These milestones ensure progress is reported; they do not prove that each
finding is covered. The agent must relate its updates to the actual work and
evidence. After failed checks it should return affected items to `in_progress`
or mark them `blocked`, preserving the normal transition and dependency rules.
Task events report `implementation`, `validation`, and `publication` for the
corresponding tool activity. Those stages identify work in progress and do not
certify that checks passed, a vulnerability is resolved, or delivery completed.

`GET /v1/tasks/{task_id}` includes `task_board` when present. Durable
`board.item.updated` events carry `board_revision` and `board_items`. The UI
reconciles these with snapshots, ignores older replayed revisions and refreshes
after a sequence or revision gap. Failed or cancelled Tasks keep their last
recorded card states; terminal state never marks unfinished cards done. The
ordinary CLI `task status --json` and `task monitor --json` expose the same data.

The original board artifact is never overwritten. Board activity records and
result artifacts provide the history of work. A completed card cannot reopen a
terminal Task, authorize a new scan, or bypass a merge gate.

## Limits and transport

Repository tools support digest-bound pages for source files up to 256 KiB.
Use `repository.read` with `offset=0`, `limit=8192`, then follow `next_offset`
with the returned `expected_sha256`. Offsets count characters; each page stays
within 8 KiB of UTF-8. Small `repository.write` replacements use the full file
digest and an exactly matching `old_text`; whole-file writes remain limited to
32 KiB. A stale digest refuses the edit without changing the file.

A board uses one of the existing four input-artifact slots. Individual inputs
remain limited to 256 KiB and all inputs together to 1 MiB. A board definition
has at most 32 items and is limited to 32 KiB; its projected progress snapshot
is separately bounded. Evidence reads return at most 12 KiB of UTF-8 content.

Board Tasks require the explicitly qualified
`task-codex-sdk-serial-tools-v4` model-input contract. The harness transfers the
complete logical model request in bounded chunks; physical IPC frames stay
within 64 KiB. The new logical request bound is 1 MiB, including the complete
authenticated tool history. The gateway verifies the complete request before
pricing and model dispatch and checks the model's published context capacity.
Existing contracts retain their previous input bounds.

Developer persona revision 3 declares an optional `taskBoardMaxTurns` ceiling of
100. It applies only to admitted board Tasks and is capped by both existing
service-policy turn limits. Ordinary developer Tasks retain their 20-turn persona
ceiling. The v4 transcript permits up to 256 ordered input entries; byte,
provider-context and spend limits still apply. This change does not update any
deployed service policy or budget. Admission rejects a turn allowance below the
minimum board-read/progress/report overhead; that minimum is not a prediction of
the work needed to complete a particular Task.

This transport does not provide unlimited model context or silently summarize
history. If the admitted context, turn, time or spend limit is reached, execution
stops with the existing Task failure semantics. No evidence, prior tool result,
or acceptance criterion is dropped to force a request through.

Deploy matching gateway, worker, harness and frontend support, then qualify the
new model-input profile before accepting board work. An older model probe does
not qualify the new transport. Installation and offline tests are distinct from
a successful live Task; check the actual Task result and validation evidence.

Use the dedicated `persona-model-probe` identity and the same immutable worker
image that will run the Task. Select the board profile on its probe Job with
`ADP_TASK_PROBE_PERSONA=agent-task-gpt-developer` and
`ADP_TASK_INPUT_TRANSPORT=chunked-v1`. The Gateway checks the matching request
digest and records evidence for the v4 profile. Existing probe enablement,
model allowlists, daily slots and spend admission still apply; selecting this
profile does not reset or increase that allowance. The ordinary worker image
rollout does not update the separate probe CronJob, so verify its image before
using its template for qualification.

## Continuum as a producer

The Security workflow translates selected findings into this generic board.
The CLI and Product UI request board mode for new repairs, upload the complete
original proposals and finding context as JSON evidence, then upload the board.
Related findings identify overlapping proposed changes and contribute to one
combined validated change. Shared files alone do not create prerequisite edges;
the agent can work on the related fixes together. Shared checks run against the
final combined revision.

The producer reserves three artifacts for evidence and one for the board. It
packs complete JSON documents so references remain readable independently. An
individual finding that cannot fit one evidence artifact, or a collection that
exceeds the remaining slots, produces an explicit delivery-limit stop. It never
truncates the selected findings.

Retained repairs preserve their original input mode, evidence, Task identity and
scan intent. Installing board support does not replace a failed Task. Optional
rescans and automatic merge remain Security workflow decisions governed by the
saved Product settings and existing native gates.
