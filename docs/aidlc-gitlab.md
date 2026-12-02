# AI-DLC on GitLab

AI-DLC can plan a change from a GitLab issue, publish stories across the Product's
GitLab repositories, and register an inert delivery-flow draft for owner acceptance.
GitHub's existing AI-DLC path is unchanged.

## Setup and use

The Product must have a ready GitLab home and active ADP Project binding. Enable
**AI-DLC** in the Product's GitLab agent settings. New automation configurations
include it by default; existing selections are preserved. Enable **Developer**
on repositories intended to receive executable stories. The launching human
must have current Product developer membership. Repositories must belong to the
same Product, ADP Project and GitLab instance. Each uses its own registered project
bot credential; the planning worker receives only the launch repository's token.

Mention `@agent-aidlc` on an open issue in the planning repository. The agent saves
its work on `agent/aidlc-issue-<IID>` and posts a review link and copyable command.
There are four reviews: intent capture, requirements analysis (including existing
source analysis), delivery planning, and the published delivery-flow proposal.

Approve using the exact command from the gate:

```text
@agent-aidlc approve <stage> <artifact-digest>
```

Supply answers or request changes using:

```text
@agent-aidlc revise <stage> <artifact-digest> <answers or changes>
```

The host verifies the actual triggering GitLab note's human author. Plain mentions,
quoted approvals, bot notes and stale artifact digests cannot advance a review.
Outstanding prerequisite questions require a revision. Planning uses current Product
profile facts and Project budget; assumptions are shown for review.

Every planning artifact and review note includes the proposed spend cap and exact
UTC expiry. Explicit intent limits take precedence over suggested defaults (up to
USD 600 of available Project headroom and 14 days). Ordinary approvals and retries
preserve those reviewed values. An expired expiry or insufficient current headroom
requires a revision and fresh review; ADP does not silently renew or rewrite them.

After delivery-planning approval, the host publishes an issue representing the epic
in the planning repository, stories in their target repositories, and a human
evaluation issue bound to the planning repository. The evaluation links the immutable
approved plan and story issues. Epic notes
link the fully qualified story URLs; these are references, not GitLab epic hierarchy.
The final proposal includes provider/project identities, dependencies, code-only
executors, finite policy limits and human evaluation. Static prerequisites and the
live gateway preview must pass before the final review is opened.

Final approval registers the exact reviewed proposal. A matching engine receipt is
required before the agent reports registration. The draft remains inert until the
Product owner accepts it in ADP. Engine GitLab delivery also requires the deployment's
existing `ADP_GITLAB_FLOW_ENABLED` feature flag.

## Recovery and current boundaries

Each stage is committed and pushed before its gate is posted. Retry the latest exact
approval or revision after a transient failure; an unchanged final approval retries
the same document and flow slug. Publication markers reuse unchanged GitLab issues.
Edited publication bodies or duplicate markers require reconciliation rather than
silently overwriting human changes. Do not delete the markers during planning.
Older committed artifacts without structured spend/expiry bounds remain intact;
use the displayed exact `revise` command to add bounds and review the new artifact.
Concurrent invocations cannot force-push over each other's saved stages.

The GitLab host currently emits development stories ending at verified code merges,
with human evaluation. GitLab deployment and machine evaluation are outside this
path. Planning sees a bounded snapshot of the planning repository and Product facts;
it does not clone sibling repositories or delegate to other planning agents. It
must surface material missing source facts rather than claiming they were inspected.

Gateway and worker changes must be deployed together before enabling AI-DLC on an
existing Product. No database migration or broader GitLab token is required.
