# Release verification: standalone Release testing and migration

## Check capability availability first

As rechecked on **2026-11-23**, the [Release testing guide][testing] announces
removal on **December 2, 2026**, including deprecation of its GitHub Action;
historical reports remain available. The [Region table][regions] instead says
**December 1, 2026** and lists `us-east-1` only. Report this one-day conflict,
recheck the live service before any new execution, and do not promise continued
availability from either date onward. Do not rewrite the date as an agreed
deadline or silently erase historical setup/results.

AWS recommends [automatic verification testing][reviews] for validating code
changes before deployment. That builds/tests a change in an AWS-managed review
environment. It does not reproduce standalone exploratory testing against an
existing application URL. Explain that difference when recommending migration;
do not silently reinterpret ADP's `release_verification` selection as a review.
For new setup, surface the retirement and proposed supported path before
recommending investment in a new standalone test profile or CI action.

## Identify the deployed application

For existing standalone testing or an explicitly retained use before retirement:

1. Identify the selected Product repository, exact candidate SHA, AWS account
   and Region. Resolve the application deployment and its running revision from
   scoped deployment evidence. An account, cluster name, pipeline declaration
   or repository SHA alone does not identify what is deployed.
2. Select the actual staging/test URL and test intent. AWS supports web UI and
   REST API testing. It sends real requests, including POST, PUT and DELETE;
   the selected application and credentials must permit the requested tests.
   A URL containing `staging` is not proof of environment isolation.
3. Read existing native test profiles in the selected Agent Space and match
   their target and type. Reuse an appropriate profile when its identity and
   settings match; do not use the first profile or invent a version.

## Prepare the AWS test profile

The [AWS guide][testing] documents **Release Manager → Test profiles → Add test
profile** with name, target URL, **UI testing** or **API testing**, and optional
**Application is in a VPC**. These are the native concepts an ADP adapter must
populate and read back. The console procedure is not evidence of a supported
ADP API or a reason to hand-configure the user's deployment.

For a private application, first establish a Release Management environment
with a private connection and a runtime role that trusts AWS DevOps Agent and
has `AIDevOpsReleaseManagementVPCPolicy`. Select that environment on the profile.
AWS explicitly says the test agent can reach every host allowed by its security
group and may follow links beyond the starting URL; verify the intended target
IP/port scope. Do not guess VPC/subnet/security-group IDs from repository names.

If authentication is needed, native profiles store credentials encrypted.
Select the existing approved credential reference; never put passwords, TOTP
seeds, webhook secrets, or tokens into JSON setup output or progress messages.
AWS supports:

- No 2FA for username/password login.
- TOTP for UI and API profiles.
- Email 2FA for UI profiles only. This requires a mailbox rule forwarding codes
  to the address returned by the native profile. Do not invent that address or
  claim the mailbox rule can be derived from the Product profile.

## Trigger and observe only through a qualified integration

AWS documents **Start testing** on a profile with optional **Test intent**, chat
invocation of a chosen profile, and a GitHub Action after deployment. The CI
path requires the existing profile, Agent Space webhook, signed requests and
repository secret references. The guide's prose names
`aws-actions/devops-agent-release-testing@v1`, while its example uses
`aws-actions/devops-agent-qa@v1`. Treat that as another documentation conflict;
verify an actual supported action/revision before generating any workflow.
Both paths remain subject to the retirement notice.

The [generic task API][create] lists `RELEASE_TESTING`; it does not document a
typed test-profile creation schema or the full release-testing description
payload. A generic Asset API and local metadata guesses do not establish which
profile version native execution consumes. Report unverified
`testProfileId`/description envelopes as adapter qualification work rather than
passing them off as a documented request. The standalone guide shows tests
generating their own plan: repository scenario files are optional intent
evidence, not a universal AWS prerequisite.

Read the actual native task and its detailed results: status, duration, source,
failures, reproduction steps and UI screenshots where available. Reconcile the
original task on uncertain submission; do not launch another test to determine
whether the first completed. Preserve historical reports through migration.

## Map into today's ADP setup contract

Fill evidenced `branch`, `head_revision`, `deployment_target`, `target_url`,
`test_profile_id`, `test_profile_version`, `credential_reference`, and optional
`scenario_paths`. Preserve missing values when the host has not observed them.
The existing ADP contract has no typed test-mode, VPC, auth-method or migration
field; place proposals and the retirement notice in notes.

`verification_executor_unavailable`, `test_profile_schema_unqualified`, and
`deployment_evidence_producer_required` are ADP implementation gaps. Describe
the missing adapter/read and its needed evidence. Do not tell users that AWS
requires ADP's signed S3/KMS deployment envelope, an exact profile version API,
or repository test files that the AWS guide does not require.

[testing]: https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-release-testing.html
[regions]: https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-supported-regions.html
[reviews]: https://docs.aws.amazon.com/devopsagent/latest/userguide/code-change-risk-analysis-reviewing-code-changes.html#automatic-verification-testing
[create]: https://docs.aws.amazon.com/devopsagent/latest/APIReference/API_CreateBacklogTask.html
