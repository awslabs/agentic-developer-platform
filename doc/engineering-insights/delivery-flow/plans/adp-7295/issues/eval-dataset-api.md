> First pipeline-history release under https://github.com/aws-e/adp/issues/7295.
> Run after W2 stories reach their named merge/deployment boundary.
> Run-only evaluation; the Product owner accepts the result.

## Description

Independently evaluate [#10159](https://github.com/aws-e/adp/issues/10159), pipeline-history-api. The implementation stories must
first deliver and run the named checks at a pinned revision. This issue does not
build a harness, provision fixtures, expand scope or dispatch an agent.
Evaluation acceptance is **human**, not a claim of a verified machine harness.

## Checks

Run the story-delivered command:

```sh
python3 modules/insights/scripts/verify_pipeline_release.py --stage dataset --config PRIVATE_CONFIG --output PRIVATE_DIR
```

This command is a **planned deliverable** at backlog authoring time. The owning
story must replace the planned reference with its actual implementation revision
and provide the accepted private configuration before evaluation runs. Do not
interpret an absent command/fixture as a pass.

1. A completed real collection triggers source-owned export and pipeline publication without a manual second command; source/batch/Parquet/manifest rows and checksums reconcile.
2. The real pipeline-history endpoint returns the requested Product, Project, window and dataset with exactly the independent expected row set; following pagination neither duplicates nor loses rows.
3. Implemented publication interruption and replay checks preserve the prior or exact new dataset and cannot replace a newer source generation with an older one.
4. Foreign Project/cursor, revoked source authority and corrupt/unlisted objects return the specified denial/incomplete outcome with no protected rows.
5. Invalid SQL/path/window/oversized requests exercise the implemented reader bounds; no arbitrary fetch or unbounded query is possible.
6. Refresh preparation exposes only authorized choices and current grants; absent/revoked consent cannot be silently granted. Empty, unavailable and failed-refresh states remain distinct; existing business-context results regressions pass.

Expected command outcome: exit 0, every required check assessed pass, no required
failed/blocked/not-run/skipped check, and complete cleanup/readback. Live source
oracles and actual endpoint/browser observations remain distinct from mocked
tests. Archive private output with source/schema/requirements revisions and
checksums; the public report contains only sanitized observations.

## Readiness and authority

The owner accepts the wave's readiness checkpoint before its operational stories.
Use only that accepted target, native scopes and cost limits. The evaluation
cannot supply missing real login, widen consent, apply IAM changes or approve its
own gate. If a prerequisite is absent, report the exact check, owner and next
action. Existing native data and unrelated work remain outside its authority.

## Defect protocol

1. Record the failing action, expected/observed result, tested revision and owning
   story. Identify the concrete user effect and any safe independent checks.
2. Route an in-scope finding to its original story's named delivery owner through
   the flow's existing repair process and accepted limits. Preserve stable AC and
   scenario IDs. Do not create duplicate replacement stories or a general repair
   campaign.
3. A distinct newly discovered defect must be explicitly described and linked to
   its owner; filing alone is not execution authority. No dispatch labels or
   agent mentions are used by this evaluation.
4. Rerun the affected checks and required integrated stage against compatible
   repaired revisions. Reuse existing runtime and verified release receipts;
   add a rollout only when a changed component needs it.
5. Close only after all required checks and cleanup pass in one compatible
   evaluation run and the human acceptance decision is recorded.

## Evaluation report

Lead with whether this wave's capability meets its named boundary. List
passed/failed/blocked/skipped/not-run counts and the exact owner/action for gaps.
Map contributing story ACs to check/scenario, attempt, result, evidence digest and
tested revision. Keep operation results separate from acceptance decisions.
Completion of this release subset does not close the wider #7295 epic.
