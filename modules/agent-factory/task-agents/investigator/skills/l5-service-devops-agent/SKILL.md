---
name: l5-service-devops-agent
description: Investigate AWS DevOps Agent setup using the selected Product repository, connected AWS deployment and capability-specific AWS documentation. Prepare evidenced incident or release settings and identify actual setup gaps.
---

# AWS DevOps Agent setup

Use this skill for the selected DevOps capability, alongside the host's typed
`l5-setup` contract. Ground the procedure in AWS documentation; ground actual
field values in the selected Product's evidence. Documentation examples never
establish this Product's account, repository, deployment or credentials.

## Select the documented capability

| ADP selection | AWS capability | Procedure |
| --- | --- | --- |
| `investigation` | **Autonomous incident response**, started from a manual incident description | [Incident response](references/incident-response.md) |
| `release_readiness` | **Code Change Risk Analysis**, previously release readiness code review; static analysis or optional automatic verification testing | [Release readiness](references/release-readiness.md) |
| `release_verification` | Existing ADP fields describe standalone **Release testing** against a deployed application; AWS has announced its retirement | [Release verification and migration](references/release-verification.md) |

Read only the selected procedure. The Task host loads it with this skill. Keep
these workflows distinct: automatic verification builds/tests the change in an
AWS-managed environment; standalone Release testing uses an application test
profile and target URL. A test-profile ID is not a verification environment ID.

## Work from the selected Product

1. Keep the Product, Project, repository binding, AWS environment binding and
   requested capability from `inputs.l5_setup`. Resolve multiple choices from
   the user's selection. A shared AWS account does not identify a deployment.
2. Match each field to current evidence: repository branch/commit, pipeline,
   actual deployment target, and capability-specific native association or
   profile. Use the capability procedure to identify which observations matter.
3. Fill supported, evidenced values and preserve user edits. Report what each
   missing field needs and whether an ADP read, native setup operation, or user
   choice supplies it. Do not ask users to look up information that a supported
   Product/connection read can supply.
4. Distinguish **missing Product evidence**, **AWS prerequisites**, and **ADP
   integration gaps** in concise notes. An unavailable ADP executor, absent
   discovery adapter, or unqualified report reader is implementation work; a
   user entering another value cannot repair it. AWS does not require ADP's
   internal signed-deployment envelope or typed-draft schema.
5. Return the ordinary `setup-autofill.json` document with evidence IDs in
   `sources`. Keep documentation URLs in explanatory notes where helpful.
   Unsupported proposed settings, such as review depth, belong in notes until
   ADP exposes a typed field; never put them in an unrelated field.

## Task and execution boundaries

For incident setup with `discovery.version=1`, the host exposes
`l5_setup.inspect`: repository directories/files at the selected commit, live
Lambda/ECS deployment metadata and alarms on selected workload metrics. Choose
the reads that resolve the setup question; follow repository references and
compare code with live evidence. Read the incident procedure for query shapes
and coverage limits. Credentials stay in Gateway, which checks the original
prepared request and current Product/connection access on every read.

Older incident Tasks and release Tasks receive a bounded evidence packet only.
Check the supplied contract before claiming a tool is available. Shell, general
AWS calls, setup writes and unrestricted web research are not exposed here.
Identify a missing adapter precisely when it prevents a necessary observation.

Use existing ADP APIs when implementing the missing host adapters. The UI/CLI
must share that path. Saving a draft, configuring AWS, and starting a native
review/test are separate operations under existing authorization. Continue
updates and follow-up instructions on the same Task. Do not create additional
agents, automatically rerun reviews, or alter budgets as part of setup.

Mark populated fields as populated. Describe complete setup only after the
required native associations/settings have been read back. Describe successful
execution only after the selected native job and its actual report are verified.

## Documentation currency

The procedures were checked on **2026-11-22** with ADP Web Search and Web Answer,
then against the linked English AWS pages and a pinned AWS sample. The direct
sources take precedence over stale search excerpts or synthesized answers.
Refresh capability names, Region support, retirement notices and API examples
when implementing or enabling native execution. Preserve documented conflicts
instead of treating a sample or generic API shape as a missing specification.
