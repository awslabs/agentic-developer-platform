# Populate DevOps release setup with ADP Agent

On a Product's DevOps **Setup** page, choose **Release readiness** or
**Release verification**, then select a repository and AWS environment from the
Product profile. Unique choices are prefilled and labelled **From Product
profile**. Multiple repositories or environments require a selection.

Expand **Set up with ADP Agent**, optionally describe the intended deployment,
and choose **Populate setup**. One ordinary Task handles one capability. Its
progress remains visible in the card header when collapsed; the activity list
shows authored Task updates. Send additional instructions or cancel from the
same card. Reopening the page reconnects to the retained Task.

The Task fills missing fields. Existing values and edits made while it runs are
preserved, including fields deliberately cleared. Review or edit the form and
choose **Save release setup**. Changing the selected repository or environment
while a Task runs prevents its result from filling the new selection. A failed
submission retries the original prepared request and idempotency key.

These are setup drafts. Saving one does not activate a release capability,
change investigation configuration, authorize AWS work, or create a budget.
Release readiness still requires qualification of the native comparison
contract. Release verification still requires its executor, qualified test
profile and deployment evidence producer. The UI reports these gaps and does
not offer an executable release trigger.

## API and Task contract

All draft routes are below
`/v1/products/{product_id}/projects/{project_id}/services/devops/setup-drafts`.
They require current human Product access and keep separate drafts per user and
capability.

| Operation | Purpose |
| --- | --- |
| `GET /{capability}` | Read profile choices, saved fields and retained Task status. |
| `PUT /{capability}` | Save typed values using `expected_revision` for concurrency control. |
| `POST /{capability}/prepare` | Collect bounded repository evidence and retain an immutable Task request. Requires `Idempotency-Key`. |
| `POST /v1/tasks` | Submit the returned request using its returned idempotency key and the caller's normal Task authorization. |
| `GET /v1/tasks/{task_id}` and `/events` | Read status and live progress under ordinary Task ownership. |
| Task input and cancellation routes | Update or stop that same Task. |

The selected repository and environment must remain accessible. Preparation
rechecks Product, binding and connection identities after provider reads.
Pipeline profile evidence is filtered to the selected repository and connection.
Repository files are read at an exact commit and checked against their Git blob
hash. The packet explicitly describes its limited coverage; it does not prove
what is deployed, resolve external configuration includes or inspect AWS state.

The registered persona, `agent-task-l5-setup`, uses the credential-free Task
host, the packaged `l5-setup` contract, and the
[L5 DevOps Agent skill](../../modules/agent-factory/task-agents/investigator/skills/l5-service-devops-agent/SKILL.md).
The host loads only the selected capability's AWS-grounded procedure. It returns `setup-autofill.json` in the
ordinary JSON report artifact, using schema `l5.setup-autofill.v1`. Values and
source identifiers are typed and tied to the prepared context and capability.
Unknown values remain absent, with explanatory notes. The browser downloads the
artifact through the authenticated Task API and verifies its content digest.
The agent cannot save settings, invoke shell tools or create native jobs.

The capability procedures were checked against AWS documentation on 2026-11-22.
AWS now calls release readiness **Code Change Risk Analysis**. Its optional
automatic verification testing builds/tests changes in an AWS-managed review
environment. The existing ADP `release_verification` fields describe the separate
standalone **Release testing** capability, which AWS is retiring: the
[Release testing page](https://docs.aws.amazon.com/devopsagent/latest/userguide/working-with-devops-agent-release-testing.html)
says December 2, 2026, while the
[Region table](https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-supported-regions.html)
says December 1. The skill records this conflict and the documented migration
direction; it does not silently change the selected capability. Native activation
still requires the corresponding ADP implementation and verified AWS behavior.

## Deployment and acceptance

Deploy the gateway/L5 package, frontend and Task worker from the same reviewed
source, using the standard platform upgrade procedure. The L5 migration
`l5_setup_autofill` adds `l5_service_setup_drafts`; it preserves existing native
configuration and run tables. The Task worker image includes the skill.

An administrator must enroll the new persona and explicitly select a compatible
Task model through the normal Task policy/model APIs. Existing policy limits,
model evidence and budget checks still apply. Installing code alone does not
establish live Task acceptance.

For each test Product and capability, verify the selected repository/environment,
submit once, observe authored progress, verify the completed artifact, and save
and reread the editable values. Check that reopening the page reconnects, edits
survive completion, and investigation configuration remains unchanged. Record
live IDs and deployment evidence privately rather than in this repository.
