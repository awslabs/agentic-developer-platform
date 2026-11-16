# agent-codex-reviewer

An authenticated human PR-comment request can inspect an already merged PR or a
same-repository branch outside `agent/issue-*`. These requests use source-only
review: the worker checks out the exact PR head without recreating its branch,
runs offline inspection and regression tests, and submits the actual verdict
through the reviewer identity. It does not repair, push, reopen or merge that PR.
Repository, head, base and merge identity are checked again before publication;
a fallback comment or unknown publication outcome is not approval. Ordinary
open-agent PR reviews retain their existing repair and merge behavior.

`agent-codex-reviewer` is a Codex SDK execution adapter packaged inside the
standard `adp-agent-runtime` image. It has no image, queue, KEDA job, service
account, or IAM role of its own.

The shared worker consumes the normal agent envelope and selects this adapter
from the persona name. Existing personas continue through the Claude worker;
names under `agent-codex-*` select a packaged Codex adapter. The reviewer is the
first implementation of that convention.

```text
authenticated GitHub webhook
  -> agent-submit FIFO
  -> agent-scaledjob / adp-agent-runtime
  -> Python entrypoint persona router
  -> agent-codex-reviewer / Codex SDK
```

The reviewer owns **review → fix → test → merge**. Invoke it on a PR and it
repairs issues within the story, runs focused tests, pushes the fixes, waits for
CI when present, and merges the reviewed PR. CI failures return to the same
reviewer for repair. There is no developer handoff or extra approval stage.
It stops for a genuine blocker, a changed PR, or an existing repository merge
requirement. Source repairs are not restricted to “mechanical” findings.

PR mentions and engine review assignments prepare full base history and the
authorized repository's sibling branch histories before model execution. This
makes pinned release baselines and cross-story contract commits available to the
network-disabled reviewer without changing its assigned head.
For a PR mention, the triggering human comment is preserved as contextual review
scope; automatic PR events without a comment retain their existing behavior.
That context is not design approval and does not waive code findings, authorization,
current-head/base checks, required CI, or repository merge rules.

Issue-only mentions remain read-only issue-readiness reviews. The shared worker
owns authentication, checkout and queue delivery. Both PR mentions and engine
assignments reuse one review/repair loop; their existing publication transports
remain internal implementation details.

## Gateway-only model access

Engine review and repair continuations select `agent-codex-reviewer` and use the
protected `review_cycle_input`, without requiring a webhook payload or an
`agent/issue-N` branch. Both protected and shared-worker flows default to reviewer-owned
delivery. Assignments with repair permission let the reviewer
fix concrete defects in the accepted PR scope, then verify the repaired descendant commit
before an exact-lease push. Reviews with no repair permission remain read-only.
There is no mechanical file/line limit in this story repair path.

Assignments with `reviewer_owned_delivery` keep the same controller and review/
repair threads alive after each inspected push. The host polls the gateway's
canonical merge-check policy every minute. An empty provider check list does not
prove that no CI applies. GitHub branch requirements are authoritative when
declared; otherwise the gateway resolves workflows from immutable target/head
configuration, target/source branches and the full PR diff (including renames).
It waits for each expected workflow on the final head, even before jobs exist.
GitLab uses its native pipeline/job results and checks for configured CI before
accepting an empty pipeline list. Required pending or missing checks wait; failing applicable checks
feed provider evidence to the retained repair thread. Optional checks remain
optional under the existing repository policy. The controller never turns an
unavailable observation into success.

Both delivery-flow agents inspect provider CI configuration and run applicable
local lint, format, type, build and test commands with pinned tools on the final
tree. CI-only checks remain the retained reviewer's responsibility. Expected CI
is re-evaluated after repairs and target changes; no story CI list is frozen at
flow creation and no repository-specific check names live in platform code.

Before allowing a flow reviewer to merge, the gateway records its CI observation
in the existing execution ledger, bound to the assignment, provider, PR/MR,
review artifact, source commit and target revision. The worker requires the
receipt. On completion, the engine verifies the actual merge identity and reuses
that evidence instead of rediscovering requirements against a later target tip.
Merges without a matching receipt retain the existing external-merge verification.
No new database schema is required. Deploy the gateway before the new worker;
an older gateway cannot supply the required receipt.

Resolution is deliberately bounded: unsupported GitHub filter syntax and
`pull_request_target` workflows that need a separate PR-head attestation hold
with `ci_requirements_unresolved`. GitLab rules/includes are evaluated by GitLab;
a configured but absent pipeline stays pending, including when native rules
suppress pipeline creation. A provider outage never establishes a no-CI exemption.
Explicitly declared optional checks keep their existing repository policy.

CI polling does not consume `CODEX_REVIEWER_TURN_TIMEOUT_MS`: that allowance covers
cumulative model execution across retained review, repair and verification turns
and defaults to six hours (21,600,000 ms). The CI/merge delivery allowance also
defaults to six hours. The shared worker caps the entire developer or reviewer
process at six hours of wall time, including CI waits, with 30 seconds to exit
before killing remaining descendants. These allowances do not add together.
Explicit model-time overrides remain supported; cancellation, turn limits and
other policy controls can still end a run earlier.
The gateway still enforces the flow's policy window, spend and claim on every
observation and model call. A repair that makes no progress returns its real
findings rather than repeating model calls on the same head.

The reviewer fixes concrete current-PR defects in one batch, runs relevant tests,
and independently inspects the fixes and affected behavior before publishing.
Only unresolved defects, new regressions, failed required checks or merge conflicts
can trigger further repair, with a maximum of three retries. Evidence notes in
`validationGaps`, repair outcome labels and unfinished task-board entries cannot
independently block approval or schedule another repair. Incomplete functional or
security inspection still prevents merge; current-head CI and authorization are
checked independently by the controller. Passing CI does not repeat an already
completed source inspection unless the base changed or a concrete finding remains.

The existing board in `.adp/tasks/<issue>.json` or the PR body remains a progress
report. The reviewer preserves unfinished entries and records actual completed
work and commits without inferring that story acceptance or live qualification
passed. The former milestone batching knob is no longer used; every source repair
batch is inspected before the controller decides whether more code work is needed.

The TypeScript reviewer publishes its exact-head verdict through the existing
Python evidence adapter, then checks current merge permission and repository
rules. It calls GitHub with the reviewed SHA and the allowed merge method (or
joins the required merge queue). It observes an actual merge before finishing;
a lost response is reconciled before retrying. New CI failures or base changes
return to the same retained repair thread.

The engine observes the merged PR, validates the accepted review evidence and
completes the story. It does not perform a competing merge for these assignments.
A missing worker terminal report after merge does not require another review.
Both terminal APIs refuse successful delivery before the provider confirms merge.
Finalization failures report failure rather than leaving an exited worker live.
Explicit blockers stop delivery; they do not dispatch another paid agent.

For shared-worker reporting, completed review bytes are retained in the existing S3 spool
before upload and merge. Reporting retries reuse those bytes and never start a
model. Legacy assignments retain their original single-pass behavior. Review
reports stay outside implementation commits.

Codex uses the same loopback SigV4 proxy as every other hosted agent. Its SDK
base URL is `http://127.0.0.1:9090/openai/v1`; the proxy signs and forwards
`POST /openai/v1/responses` to the ADP gateway `/agent` route. The shared
entrypoint rejects any `ADP_BEDROCK_VIA` value other than `gateway`, so this
adapter has no direct-Bedrock fallback.

The Kubernetes worker pod is also the execution security boundary. The adapter
uses Codex `danger-full-access` mode because the pod intentionally does not
grant the user-namespace capability required by Codex's nested Linux sandbox.
This does not make the pod privileged: the filtered child environment,
gateway-only model path, pod filesystem/network controls, and controller-side
Git and bounded-fix checks remain in force.

## Feature controls

- `@agent-codex-reviewer` issue mentions and eligible pull-request events both
  select `agent-codex-reviewer` through the existing persona intent mapping;
  there is no separate reviewer routing flag or message shape.
- `CODEX_REVIEWER_APPLY_FIXES` defaults to `true`; an explicit `false` requests review without repairs.
- `CODEX_REVIEWER_MERGE_ENABLED` defaults to `true`; set it to `false` to stop
  after approval instead of squash-merging the current, successfully checked
  head.
- `CODEX_REVIEWER_MODEL` selects the model identifier. `ADP_MODEL_RESOLVED` takes
  precedence; the fallback is `openai.gpt-5.6-sol`, with high reasoning.

## Adding another Codex persona

Keep transport unchanged. Register the persona name through the existing
catalogue, package its adapter in `adp-agent-runtime`, and extend the shared
entrypoint's persona-to-command allow-list. For example,
`agent-codex-architect` should select its adapter from `persona`; it must not
add an engine field, queue, webhook dispatcher, or GitHub identity.

## Local verification

```bash
npm ci
npm test
```
# Reviewer reliability

Engine repair assignments act on their supplied findings before verification.
For a conflicting PR, or for a head that no longer contains the current base
(a branch behind main, which GitHub still reports as mergeable when nothing
conflicts), the controller fetches and prepares the assigned base merge before
any repair batch (#9702); Codex resolves the files, and the controller verifies
and publishes the reviewed tree with the original head as its first parent.
Failures that newer base commits explain are therefore resolved by the merge,
not by patching tests. A repair that edits pre-existing files outside the
story's own files and the assigned findings is reported as an out-of-scope
change in the review's evidence notes. Review and repair use
separate retained conversations. Each pass publishes inspected progress before
waiting for CI; subsequent failures stay in those same conversations.

An interrupted SDK response stream may resume once on its existing thread and
working tree, within the original configured deadline. Missing terminal events
cannot count as success. Provider safety refusals, authorization failures,
invalid verdicts and expired deadlines do not trigger transport recovery.

## Codex developer

`agent-codex-developer` runs the official Codex SDK using the same checkout,
branch, shell tools, GitHub credential renewal and model proxy as the existing
worker. Mention `@agent-codex-developer` after deploying the updated worker and
persona registry and selecting a compatible model. It implements the issue,
runs tests locally, commits, pushes, and opens a ready PR. The adapter verifies
that the open PR contains the final local commit and substantive changes.
The developer hands that PR back after implementation and local validation;
pending repository CI, review and merge stay with the native delivery stage.
They are reported in the handoff, not modeled as unfinished developer tasks.
The reviewer still enforces the repository's required checks before merge.
It does not depend on the Task API validation service. The embedded entrypoint
requires scoped GitHub token mode; mediated GitHub tool support is not yet wired.

For a standalone run using your existing `gh` authentication:

```bash
npm ci
npm run build
# Set OPENAI_BASE_URL and OPENAI_API_KEY for your authorized model endpoint.
# For ADP use https://YOUR_GATEWAY/api/openai/v1 and your access token.
CODEX_DEVELOPER_MODEL=openai.gpt-6-sol node dist/developer-entry.js \
  --repo owner/repository --issue 123 --workspace /tmp/new-developer-checkout
```

The workspace must be a new path; the runner clones the repository there.
Use `--base branch-name` to develop against a specific base branch. Run the
standalone command inside an environment where the agent is authorized to use
the available shell credentials. It has full shell and network access, matching
the worker's execution model.

The developer owns the story: its first turn returns a code/test/infra task board,
and every later turn takes the next open task to done (code together with the
test that covers it), commits with the task id, pushes and keeps one ready PR
current. Turns end in a structured `complete | checkpoint | blocked` outcome; a
checkpoint continues the same SDK thread, so the run stops only on completion,
a concrete blocker, or the allowance. `CODEX_DEVELOPER_TURN_TIMEOUT_MS` defaults
to 360 minutes of cumulative model execution. There is no default turn-count
cutoff; operators can explicitly set `CODEX_DEVELOPER_MAX_TURNS` to a positive
integer for an additional limit. Hosted wall-time, spend and cancellation
controls still apply. A PR is reported only with the honest outcome: a
`checkpoint` or exhausted run returns `pr_created` with `completion` and
`remainingWork` so the reviewer finishes from the published board; a `complete`
claim with open or uncovered tasks is rejected and sent back for correction.
Controller checks steer rather than fail: a malformed or dishonest outcome is
corrected to the nearest honest shape (a `complete` with open tasks becomes a
checkpoint; a prose reply gets one request to restate, then the last board is
kept), the corrections are fed back on the next turn, and a run that ends with an
uncommitted tree or no ready PR gets one short finishing turn before the result is
judged.

Boards follow the shared rule `rules/phases/construction/task-breakdown.md`,
projected into both the developer and reviewer instructions (and the Claude
worker's phase rules): one code task and one covering test task per acceptance
ID from the issue, a negative test per impact-analysis failure row, an explicit
wiring task for cross-component rows, and `deployed-target:` blocked tasks for
live evidence. The controller checks a returned board against the issue's
acceptance IDs and reports gaps as notes on the next turn — never as failures —
and surfaces a size signal (more than twelve code tasks, or more than two
criteria needing a deployed target) so the owner can split the story.

The board's home is the story branch: `.adp/tasks/<issue>.json`, written and
committed only by the controller (`chore(#<issue>): task board after turn N`), so
the branch history carries the task state next to the code. Whichever process
comes online next — a restarted developer or the reviewer — reads that file and
resumes at the first open task instead of re-planning; a file that fails
validation is reported and rebuilt, never trusted. The PR body carries only the
rendered board and the issue checklist mirrors it. The controller also maps
commits to tasks from Git after each turn: a commit whose subject names task ids
is attributed to them, otherwise to the tasks that became done in that turn; the
short SHAs appear on each task row. The file stays on the default branch after
merge as the story's delivery record.

### Hosted progress reporting

The embedded Codex developer consumes SDK events as they arrive and forwards
intentional explanations and command/file activity to the same reporting
components as the Claude developer. It posts and edits a live comment on the
tagged issue, streams the GitHub check run, saves the final transcript and SDK
session ID for the worker, and serves the authenticated Agent Activity explanation
stream. Completion includes the verified PR URL; failures publish a failure report.
Reasoning items and raw tool output are not published.

Agent Activity records come from the normal webhook invocation and worker
lifecycle. A standalone run does not create those records and is not a hosted
reporting qualification. The native adapter currently exposes the explanation
stream without advertising Claude-specific pause/resume/steer support.

### Delivery task checklists

Developers and reviewers use the native plan tool to publish logical tasks for
the whole assignment and update them as work progresses. The current checklist
and completed-item count remain visible in the existing live issue comment and
Agent Activity, separately from tool activity. Claude TodoWrite uses the same
display. Lists remain in the final comment if execution ends or fails; reviewer
retries read recent persisted lists as untrusted context and verify them against
the saved branch. This is agent-reported progress, not acceptance evidence or a
time estimate. Normal review, CI, merge and spending controls still apply.
