---
name: l5-service-devops-agent
description: Investigate AWS DevOps Agent setup using selected Product code, connected AWS deployment and capability-specific AWS documentation. Prepare evidenced incident or release settings and identify setup gaps.
---

# AWS DevOps Agent setup

Use the host's typed `l5-setup` contract. Ground procedures in AWS documentation
and actual values in the selected Product's evidence. Sample accounts, names,
resources and thresholds are never Product defaults.

## Select the documented capability

| ADP selection | AWS capability and procedure |
| --- | --- |
| `investigation` | [Autonomous incident response](references/incident-response.md), manual or authenticated event delivery; check ADP support |
| `release_readiness` | [Code Change Risk Analysis](references/release-readiness.md), static analysis or optional automatic verification testing |
| `release_verification` | [Standalone Release testing and migration](references/release-verification.md); AWS has announced retirement |

The host loads only the selected procedure. Automatic verification builds/tests
code in an AWS-managed environment. Standalone testing uses a deployed target
URL and test profile. A test-profile ID is not a verification environment ID.

## Common context and capability fields

Reuse selected repository/branch, AWS environment and existing Agent Space as
common context. Each capability has separate settings and one Task. Preserve
other capabilities and user edits. Follow the selected procedure's AWS sources
for its fields. Return only fields supported by the host schema; place missing
settings and required adapters in notes, never in unrelated fields.

Cite each value's source: Product profile, repository path/commit, live AWS
observation or explicit user choice. An account does not identify a deployment.
A repository can describe any AWS service; do not substitute a Lambda/ECS demo
when ADP lacks the actual resource adapter. Use supported reads before asking
the user to look up a value.

Automatic enablement, maintenance windows and run limits are ADP policy, not AWS
webhook fields. Preserve saved policy. Discovery does not authorize changing it.
Distinguish missing evidence, AWS prerequisites and ADP implementation gaps;
an unavailable executor/reader cannot be repaired by entering another user value.
AWS does not require ADP's internal deployment envelope or typed-draft schema.

## Tools and completion

Incident `discovery.version=1` exposes `l5_setup.inspect`: pinned repository
files/directories, Lambda/ECS deployment metadata and workload metric/metric-math alarms.
Choose reads from code references and compare code with AWS. The incident
procedure defines query shapes and limits. Gateway retains credentials and
checks the prepared request and current Product/connection access on every read.

Older incident Tasks and release Tasks receive bounded evidence only. Shell,
setup writes and unrestricted web research are not exposed. Do not claim a
missing tool is available. Return `setup-autofill.json` with evidence IDs in
`sources`, missing values absent, and concise notes with useful documentation links.

For adapter implementation use ADP APIs shared by UI/CLI. Read the
[AWS delivery examples](references/incident-delivery.md) when implementing alarm
routing; the read-only Task does not load that additional reference or gain its
APIs. Draft saving, AWS setup and execution retain existing authorization.
Use the same Task for follow-ups; do not add agents, rerun reviews or alter budgets.

Field population is not complete setup. Read back required native associations
and settings before claiming setup success; verify the native job and actual
report before claiming successful execution.

## Documentation currency

Initial research used ADP Web Search and Web Answer on 2026-11-22. Incident
delivery, CloudWatch discovery and capability guides were rechecked against AWS
pages and pinned samples on 2026-11-23. Direct sources take precedence over search
summaries. Recheck capability names, Regions, retirement notices and API examples
before enabling execution; preserve documented conflicts instead of guessing.
