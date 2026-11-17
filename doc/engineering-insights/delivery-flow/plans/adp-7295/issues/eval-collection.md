> First pipeline-history release under https://github.com/aws-e/adp/issues/7295.
> Run after W1 stories reach their named merge/deployment boundary.
> Run-only evaluation; the Product owner accepts the result.

## Description

Independently evaluate [#9910](https://github.com/aws-e/adp/issues/9910), [#10157](https://github.com/aws-e/adp/issues/10157), optional-collection-runtime. The implementation stories must
first deliver and run the named checks at a pinned revision. This issue does not
build a harness, provision fixtures, expand scope or dispatch an agent.
Evaluation acceptance is **human**, not a claim of a verified machine harness.

## Checks

Run the story-delivered command:

```sh
python3 modules/insights/scripts/verify_pipeline_release.py --stage collection --config PRIVATE_CONFIG --output PRIVATE_DIR
```

This command is a **planned deliverable** at backlog authoring time. The owning
story must replace the planned reference with its actual implementation revision
and provide the accepted private configuration before evaluation runs. Do not
interpret an absent command/fixture as a pass.

1. Current compatible Gateway/worker revisions and schema are recorded; the credential-defect AC-01..03 integration report passes without changing shared credentials.
2. Real public grant/admission requests use the existing managed GitLab connection and selected Jenkins credential; the job reaches a terminal state through automatic pickup, with no per-job shell launch.
3. Independently read selected provider records and compare their identities, normalized/original status and timestamps to committed DevLake rows. Expected and observed sets match for the complete accepted window.
4. Repeat the same request and exercise the implemented restart/acknowledgment-loss check: logical record counts and sealed batch identity remain stable.
5. Run implemented current-authority, flag-off, foreign-cell and renewable IAM/TLS checks: zero unauthorized rows or source payloads, no password fallback, stable callback access after pod replacement.
6. Verify capped/failed collection did not advance the checkpoint or publish a false complete result; record all setup/cleanup dispositions.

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
