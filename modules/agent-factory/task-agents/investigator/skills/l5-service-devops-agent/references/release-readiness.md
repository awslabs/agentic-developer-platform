# Release readiness: Code Change Risk Analysis

Capability guide rechecked against AWS on 2026-11-29. The pinned sample below
establishes only the particular API behavior described, not all console fields.

AWS renamed release readiness code review to **Code Change Risk Analysis**.
The [capability overview][overview] and [review procedure][reviews] describe
standards, dependency, access-control and production-risk analysis. The current
[Region table][regions] lists this preview in all supported commercial Regions;
do not carry forward the older blanket `us-east-1` restriction.

## Prepare the selected repository

1. Read the selected Agent Space and its repository associations through ADP's
   bound connection. Match provider, repository native identity and host. AWS
   [GitHub][github] and [GitLab][gitlab] setup separates provider registration
   from associating repositories with a space. An ADP source binding alone
   does not prove the AWS association exists.
2. Establish the requested mode: on-demand branch/commit/PR/MR review or
   automatic PR/MR review. AWS restricts automatic PR/MR triggers to private
   repositories. Public repositories can use the documented on-demand chat or
   coding integrations. GitHub PAT registration lacks webhooks; App registration
   supports them. Read-only GitHub access cannot post comments or run workflows.
3. Read both repository switches: **Auto trigger change review** and **Automatic
   verification testing**. They are independent and enabled by default when
   connecting repositories according to the guide. Configure the selected mode
   explicitly through an implemented ADP setup operation and verify readback;
   connecting a repository must not silently opt a Product into both features.
4. Resolve the selected branch and full candidate SHA from current source reads.
   For a PR/MR, obtain its actual source and target revisions. For a branch or
   commit review, retain the explicitly selected comparison base if available.
   A default branch or saved inventory SHA does not establish a deployed base.

## Select review depth and evidence

AWS documents two depths: `static-analysis` and `verification-testing`.
Static analysis does not build or run the change. Verification depth additionally
requires the repository's Automatic verification testing switch. If the switch
is off, AWS falls back to static analysis and explains why in the report.

Read `.aws-code-review.yaml` from the correct revision:

- For PR/MR review, AWS uses the **target branch's** file. A file changed by the
  candidate does not control that candidate's review.
- For chat review of a branch/commit, it uses the named base branch, or the
  reviewed branch/commit when no base is named.
- A depth in an on-demand chat/MCP request overrides the file. Otherwise the
  first matching override wins, then the default. Without a usable selection,
  AWS chooses the depth; absence does not guarantee static-only execution.

The documented file shape is:

```yaml
version: 1
reviews:
  default:
    review_depth: static-analysis
  overrides:
    - when:
        target_branch: main
      review_depth: verification-testing
```

Depth-file branch patterns follow GitHub Actions glob syntax; automatic trigger
filters instead use regular expressions. Keep those two matching rules separate.
Read the actual base-side file before explaining effective depth. If ADP has
not collected it, identify the missing repository read instead of assuming it.

Inspect repository build/test commands and dependencies. AWS runs verification
in its managed environment, without a customer target URL or standalone profile.
Private dependencies may need an associated Release Management environment with
private connection and a role trusting DevOps Agent with
`AIDevOpsReleaseManagementVPCPolicy` ([procedure][reviews]). Use actual routing;
README/AGENTS.md links do not authorize this Task to access additional sources.

## Native API and completion evidence

The [AWS-published sample][sample] demonstrates a concrete PR/MR path. Its
`CreateBacklogTask` uses `taskType: RELEASE_READINESS_REVIEW` and a JSON-encoded
`description` containing one of these payloads:

```json
{"agentInput":{"content":{"githubPrContent":[{"repository":"example/service","prNumber":"42"}]}}}
```

```json
{"agentInput":{"content":{"gitlabMrContent":[{"repository":"example/service","mergeRequestIid":"42"}]}}}
```

The sample adds `hostname` for non-default enterprise hosts, polls
`GetBacklogTask`, obtains its `executionId`, then reads `ListJournalRecords`
with `recordType: release_analysis_report` and parses the record's `report`.
Use this as implementation evidence. Do not execute the sample as an ADP setup
shortcut or copy its automatic space selection, error policy, or first-record
selection into ADP.

The current [CreateBacklogTask reference][create] also lists
`CODE_CHANGE_RISK_ANALYSIS`, alongside the older task type, and documents
`clientToken`, `priority`, `title`, and a description limit of 10,000 characters.
It does not specify the meaning of arbitrary JSON placed in `description`.
The pinned sample does not establish a `reviewDepth` API field, immutable
base/head consumption, or the new task type's complete payload. Qualify those
specific semantics before replacing the existing adapter; adding guessed fields
or merely renaming the enum does not complete the integration.

For acceptance, bind the native task/execution and report to the selected source
change and actual review depth. Preserve findings, recommended action and
critical gaps. The [review guide][reviews] documents `BLOCK`, `Deploy with
Caution`, `Standard Deployment`, `Request Permissions`, and `Insufficient Data`.
Its commit status is now `aws-devops-agent/code-change-risk-analysis`; older
reviews used `aws-devops-agent/release-readiness-review`. A green status alone
does not prove a complete review: AWS says failed, canceled and timed-out reviews
can pass the status with a manual-review comment. Read the task and full report.

## ADP merge-request review

Typed `code_review` selects an open MR with exact base/head and depth. ADP checks
the target branch's policy, native association and verification switch; candidate
deployment is unnecessary. Preserve sibling investigation/alarm selections.

[GitLabDetails][gitlab-api] accepts only an HTTPS origin. A relative-path portal
requires its verified root integration endpoint; never strip the path or invent
a host. Use the dedicated Product repository credential, not user OAuth or the
ADP developer token. Reconcile uncertain registration/association through the
original journal; never repeat creates.

Retain native task/execution, report, comparison, policy and findings. The sample
does not define consumed-source or executed-test evidence. Until qualified,
report partial/unverified coverage, even on `Standard Deployment` or green
commit status. Keep risky and fixed-head reviews as separate runs of the same MR.

## Map into today's ADP setup contract

Populate `branch`, `head_revision`, evidenced `base_revision`, selected `pipeline`
and evidenced `deployment_target`. Keep mode, depth, native association and
trigger-filter proposals in notes until typed settings exist. A pipeline name
does not prove deployment success. The current
`release_readiness_provider_contract_unqualified` stop belongs to ADP's adapter
qualification; it is not a field for the user to fill or an AWS subscription gate.

[overview]: https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-code-change-risk-analysis-index.html
[reviews]: https://docs.aws.amazon.com/devopsagent/latest/userguide/code-change-risk-analysis-reviewing-code-changes.html
[regions]: https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-supported-regions.html
[github]: https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-github.html
[gitlab]: https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-gitlab.html
[create]: https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_CreateBacklogTask.html
[sample]: https://github.com/aws-samples/aws-transform-custom-samples/blob/e96bc8bf01ad3ab08c0aa6a007dad9ec662fad65/client-side-skills/devops-agent-release-readiness-code-review/scripts/run_release_readiness_review.sh

[gitlab-api]: https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_GitLabDetails.html
