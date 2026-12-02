# Orchestrator Issue Template

> Per-wave mini-orchestrator for the autonomous delivery loop.
> Body MUST stay under 2KB — detail lives in child stories, not here.
> Reference: `docs/orchestration-issue-guide.md`

---

```markdown
## Description
[WAVE_LABEL] orchestration — drive these stories to merge in order, run the
wave evaluation after deploy, loop on defects until green.

## Progress reports
Report changed readiness, blockers or decisions with the next owner/action.
Distinguish merged, deployed and accepted; coordination ending is not completion.

## Stories (dependency order)
1. [STORY_1_URL] — [one-line summary] (no dependency)
2. [STORY_2_URL] — [one-line summary] (after [DEPENDENCY_URL])
3. [STORY_N_URL] — [one-line summary] (after [DEPENDENCY_URL])

## Deployment target
All deploys target account **[ACCOUNT_ID]** ([account-alias], [env]) via
`adp-cred assume --service aws --label [CREDENTIAL_LABEL]`.
[DEPLOY_WORKFLOW_REF — e.g. `gh workflow run <name>.yml -f account_id=...`]

## Evaluation
After ALL wave stories are merged + deployed, trigger #[EVAL_ISSUE_NUMBER] with
`adp-trigger --repo [PLANNING_REPO] --persona operations --issue [EVAL_ISSUE_NUMBER] --reason "run wave eval"`.
Dispatch defects with their explicit repository; never re-dispatch merged stories.
Re-run eval after fixes merge + deploy. Advance only after eval closes green.

## How to run
For each story in order:
1. Dispatch the story to the developer persona with:
   `adp-trigger --repo <STORY_REPO> --persona developer --issue <STORY_NUMBER> --reason "wave <N> story"`.
   Take repository and number from that story's URL in the accepted plan.
2. Wait for PR open -> CI green -> merge.
3. Post one-line status here (prose only — status, not a trigger).

## Guards
- Dispatch ONLY via `adp-trigger`; status comments are prose, never agent mentions.
- No agent/issue-[THIS_NUMBER] work branch may exist on this issue.
- Check the receipt and worker status before retrying the identical dispatch command.
```

---

## Emitter instructions

When generating an orchestrator issue from a delivery plan:

1. **One orchestrator per wave** (not one mega-issue for all waves).
2. **Title format**: `ORCH: [Intent-slug] Wave [N] — [scope summary]`
3. **Label**: `orchestrator` (do not add `epic` or `story`).
4. **Body must be < 2048 bytes** — if it exceeds, trim story summaries.
5. **Link to the phase EPIC** via native sub-issue (same as story linking).
6. **Deployment target**: extract account ID + credential label from the delivery
   plan's deployment section. If missing, FAIL lint and do not emit.
7. **Evaluation reference**: at draft time (Step 7c) use the placeholder
   `#[EVAL_WAVE_<K>]`; the real eval issue number is substituted at
   materialization (Step 8), after the wave's evaluation issue is created.
8. **Repository routing**: fill `PLANNING_REPO` from the accepted origin; each
   story/defect dispatch must explicitly name its owning repository. The planning
   repository need not contain implementation stories. Next-wave orchestrators
   and evaluations use their own qualified issue references too.
