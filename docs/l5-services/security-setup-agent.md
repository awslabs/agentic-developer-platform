# Security setup with ADP Agent

The Security setup page uses `agent-task-gpt-l5-service-setup`, the same official
Codex SDK persona as DevOps setup. Its separate `l5-service-security-agent` skill
handles the selected Security capability. It does not introduce another persona
or a second agent for the same setup.

Security setup shows the shared AWS account, Region and workspace above a card for
each supported capability: Code vulnerabilities, Threat modeling and Code scanning.
Each card quotes and links the corresponding AWS documentation and states the
current ADP integration scope. Select the capability you want to enable, then open
its **Set up with ADP Agent** section. Repository and AWS
environment choices come from the Product profile; a unique choice is prefilled.
Existing form choices seed the selection where possible. Add optional
instructions and choose **Populate setup**. The Task inspects relevant files at
the selected immutable repository revision and checks the current Product
Security configuration. Progress and follow-up instructions use the ordinary
Task API and its activity stream. Reopening the page reconnects to the retained
Task for that capability.

The typed `setup-autofill.json` result populates missing fields in that capability
card. Each capability retains its own source selection, branch, manual trigger and
daily schedule. Editing one card preserves the other capabilities and their trigger
identities. The setup Task status remains visible when the editing fields are
collapsed. Continuum repair delivery and automatic remediation are in the Code
vulnerabilities card; its verification rescan is optional and collapsed by default.
User edits, including edits made while the Task runs, take precedence. Save through the existing **Save setup** action. Native workspace
verification, access consent and run admission remain separate existing actions.
Autofill never starts a scan or changes schedules, budgets, delivery mode or the
optional verification rescan setting.

| Capability | Discovery and populated values | Current integration boundary |
| --- | --- | --- |
| Threat modeling | Product architecture document, selected AWS connection and Region; inspect design/code context when a repository is selected | ADP's native adapter assesses scope documents. AWS also supports source-only and combined models; autofill does not claim those ADP paths exist. |
| Code scanning | Repository source; GitHub branch/head or GitLab registered revision; inspect application code and manifests | Uses ADP's existing Security code-review adapter. Native requirement packs and GitHub review-comment triggers are not configured by this contract. |
| Code vulnerabilities | Repository source, supported revision selection, AWS target and the complete saved Continuum source integration | Uses ADP's S3 snapshot path for GitHub/GitLab. A missing source integration requires the maintained Product source installer. Saved references are not fresh native verification. |
| Penetration testing | Documented in the skill with exact prerequisites | Not implemented by ADP; remains unavailable in the capability selector. Autofill does not probe a target or launch a substitute assessment. |

AWS Security Agent is now documented as part of AWS Continuum. The authoritative
guides checked on 2026-11-24 are:

- [Continuum capabilities](https://docs.aws.amazon.com/continuum/latest/userguide/what-is-continuum.html)
- [Threat-model inputs and workflow](https://docs.aws.amazon.com/securityagent/latest/userguide/perform-threat-model.html)
- [Code-review setup](https://docs.aws.amazon.com/securityagent/latest/userguide/enable-code-review-scan.html)
- [Continuum integrations and IAM examples](https://docs.aws.amazon.com/continuum/latest/userguide/cv-getting-started.html)
- [Supported source files and exclusions](https://docs.aws.amazon.com/continuum/latest/userguide/cv-supported-languages.html)
- [Scan lifecycle](https://docs.aws.amazon.com/continuum/latest/userguide/cv-triggering-scan.html)
- [Penetration-test setup and scope](https://docs.aws.amazon.com/securityagent/latest/userguide/perform-penetration-test.html)

The getting-started guide now documents native GitLab.com and self-managed GitLab
integrations, including private-project and token requirements. ADP's existing
S3 snapshot integration continues to use its own Product repository connection.
Creating a Continuum environment starts an initial scan even when its recurring
frequency is Manual only; field population therefore never creates an environment.

ADP's existing managed GitLab assessment path uses the registered Product commit.
The setup form shows that revision without calling the GitHub-only moving-branch
API. Refresh the Product source to select newer code. The skill inspects the
selected GitLab branch for context but omits branch-selector fields; the typed
contract rejects them for a source marked `branch_selection_supported=false`.
GitHub setup retains its branch selection and admission-time snapshot capture.

## API and runtime contract

The existing Product setup-draft endpoints now accept
`services/security/setup-drafts/{capability}` for `threat_model`, `code_review`,
and `vulnerability_remediation`. `GET`, `PUT` and `POST .../prepare` retain the
same ownership, compare-and-swap revision and idempotency rules as DevOps.
Submit the returned prepared request to `POST /v1/tasks`; use the ordinary Task
read, events, messages, cancellation and artifact APIs afterward. A draft save
does not update the live Security configuration.

Security discovery version 3 grants only `l5_setup.inspect`: pinned repository
reads plus `security_configuration`. The server rechecks the exact prepared
request, current owner and Product source bindings. DevOps deployment/alarm/reader
operations and `l5_setup.execute` are refused for this contract. No database
migration or additional IAM grant is required.

Python, SDK and browser validation enforce capability-specific fields. A source
must match the selected Product repository or a registered architecture document;
target fields must match selected connection evidence. All three Continuum
integration fields must come from one complete saved integration for that AWS
target. The browser verifies the Task artifact checksum before using its values.
