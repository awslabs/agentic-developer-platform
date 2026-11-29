# Code-risk verification and operational reviews

The Product DevOps setup supports two additional bounded workflows alongside
its existing investigation capability. Their AWS contracts are distinct:

| Capability | Native AWS execution | ADP responsibilities |
|---|---|---|
| Code change risk analysis | Review a GitLab merge request; optionally build and test it in AWS's verification environment | Verify repository ownership, exact base/candidate commits, target-branch review policy, native repository association and budget; retain the native report and findings |
| Operational reviews | Run a custom SRE agent from an Asset and a dated TIME_BASED Trigger | Verify workload selection and read-only policy, admit one scheduled invocation, collect its report in the background and pause its exact trigger |

These are grounded in AWS's [code-change review guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/code-change-risk-analysis-reviewing-code-changes.html),
[GitLab connection guide](https://docs.aws.amazon.com/devopsagent/latest/userguide/connecting-to-cicd-pipelines-connecting-gitlab.html),
and [custom SRE agents example](https://aws.amazon.com/blogs/mt/build-bespoke-operational-workflows-with-aws-devops-agent-custom-sre-agents/).
Code-review verification is separate from the retiring standalone Release Testing
capability. Operational reviews use custom agents, not the older prevention Goal API.

## Repository setup and reviews

The managed GitLab connector prepares a separate project-scoped provider bot
through `PUT /v1/products/{product_id}/gitlab/devops-code-review`. ADP's developer
bot remains separate. The native token stays in Secrets Manager; public API and
SQL records contain only intent and safe identity metadata. AWS owns token
self-rotation after registration. Expiry of ADP's original token prevents another
export and does not revoke the provider's rotated token.

For managed GitLab installations served under `/gitlab`, install and verify the
[optional root endpoint](../../../modules/source-control/gitlab/integration-endpoint/README.md)
before connecting the repository. The owner-facing binding API is
`.../services/devops/bindings/{binding_id}/code-review/gitlab`. It journals native
registration and association before each write. Its `/reconcile` route reads the
retained operation without replaying writes or re-exporting a token.

Select the MR candidate through the Product repository profile, inspect the MR,
and save the exact base/candidate selection. The target branch's
`.aws-code-review.yaml` determines review depth. Automatic native review triggers
remain disabled for this bounded path. Use the ordinary run API with
`capability=release_readiness` and the typed `code_review` options. A successful
native task status alone does not prove which tests ran or which revision passed;
the retained provider report must establish that evidence.

## Scheduled operational reviews

The Operational reviews card uses the existing verified workload. Its binding API
is `.../services/devops/bindings/{binding_id}/operational-reviews`. Create a named
read-only policy, then schedule one run with an explicit UTC time and allowance.
Only selected ECS/Lambda diagnostic reads are admitted. Each schedule is dated
and cannot recur indefinitely outside ADP admission. The existing worker broker
checks current owner consent and scope during background collection.

Configure all selected capabilities before granting access and starting runs:
changing a configuration revision invalidates the old consent scope. Native task
linkage must be established from AWS identity metadata, never by matching titles
or approximate timestamps. Unknown acceptance is reconciled through reads;
neither workflow silently creates a replacement task.

Both workflows retain ordinary ADP run history, Results and Findings. Offline
tests validate the integration boundaries. Installation and passing CI do not
establish live provider qualification; retain a real accepted run, native report,
registered findings and cleanup evidence for each capability before declaring a
deployment qualified. Budgets remain scoped to the Product's native DevOps
service; these workflows do not create organization-wide caps.
