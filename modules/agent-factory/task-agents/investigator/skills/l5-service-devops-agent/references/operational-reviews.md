# Custom SRE operational reviews

AWS documentation checked 2026-11-29. This capability uses custom-agent Assets
and native Triggers. The older prevention Goal API is a different capability;
do not enable `UpdateGoal` schedules to claim custom SRE review support.

Grounding:

- [Build bespoke operational workflows with custom SRE agents](https://aws.amazon.com/blogs/mt/build-bespoke-operational-workflows-with-aws-devops-agent-custom-sre-agents/).
- [Creating a custom agent](https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-creating-a-custom-agent.html).
- [Executing custom agents](https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-executing-custom-agents.html).
- [Custom agent outputs](https://docs.aws.amazon.com/devopsagent/latest/userguide/custom-agents-custom-agent-outputs.html).
- [Asset API](https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-managing-assets.html).
- [CloudFormation example, Part 3](https://docs.aws.amazon.com/devopsagent/latest/userguide/getting-started-with-aws-devops-agent-getting-started-with-aws-devops-agent-using-aws-cloudformation.html).
- [AWS service-team operational-review sample](https://github.com/aws/tools-for-devops-agent/tree/main/custom-agents/aws-operation-review).
- [AWS service-team Asset template and MCP tool identifiers](https://github.com/aws/tools-for-devops-agent/blob/main/custom-agents/dx-resilience-auditor/assets-template.yaml).

## Discover the scope and policy

Use the selected Product code, deployment definitions and verified live workload
to identify operational expectations. The Product profile is a starting point,
not evidence that a stack is deployed. Keep the selected account, region,
repository revision and Agent Space fixed. Never infer ownership by name.

Read policy files in the selected repository. Return explicit policy IDs and
expected values. Classify missing access or missing evidence as unverified.
Use only diagnostic tools allowed by the installed reader. Resource selection
must come from the verified workload references. Do not grant permissions,
change infrastructure, inject a failure or alter an owner policy to make a
demonstration pass.

## Supported ADP execution

The Product API is
`/v1/products/{product}/projects/{project}/services/devops/bindings/{binding}/operational-reviews`.
Creating a definition requires the current ETag, revision, idempotency key,
owner consent and explicit read-only configuration. The definition records
name, policy Markdown, exact resource ARNs and approved AWS diagnostic actions.
Native `CreateAsset` stores `assetType=custom_agent`, an `AGENT.md` prompt and
metadata with `tools=["use_aws"]`. ADP's definition `tools` field contains AWS
actions (for example `ecs:DescribeServices`), separately from native MCP tool
identifiers. Each selected action must exist in the binding's verified reader
scope; the prompt retains the selected action/resource restriction and IAM
continues to enforce installed permissions. No Kubernetes tool is added for
this AWS API review.

The Asset guide includes IAM-action examples for `metadata.tools`, while the
creation guide and AWS service-team examples assign MCP tool names. The service
team's template warns that incorrect tool identifiers can be accepted by the API
but fail to bind at runtime. Follow the tool-name contract, and qualify actual
execution before declaring acceptance. Verify the returned asset ID, version,
metadata and exact prompt before scheduling.

`POST /{review_id}/runs` admits one dated UTC schedule and its USD allowance.
ADP checks its Product/project DevOps `native_service` budget before the effect;
never create or alter an organization budget. The owner grant must cover the
scheduled invocation and collection window. AWS receives `type=TIME_BASED`, a
dated cron expression, and `action={"actionType":"create:task","task":{"agent":"custom:<assetId>"}}`.
Do not invent custom-agent fields for `CreateBacklogTask` or use an investigation
as a substitute. Unlimited recurring native schedules are not supported by this
bounded admission path.

ADP's durable worker observes the exact original trigger and attributable task,
retires that trigger after firing, and stores the report and recommendations in
normal Results/Findings. Closing the page does not stop collection. Never match
work by title or a nearby timestamp. The public SDK exposes task metadata as a
document; its exact trigger/agent linkage must be qualified against real provider
readback before declaring live acceptance.

## Acceptance

Require one real scheduled invocation, its exact native task/execution identity,
a completed durable report and registered findings (including explicit zero).
For a repeated review, retain the same native asset and stable policy/resource
identities; verify that AWS updates the existing recommendation rather than
creates duplicates. Preserve unknown creation outcomes and reconcile them;
never replay CreateAsset/CreateTrigger automatically. Report native gaps and
expired/revoked consent without reopening them.

Task setup autofill currently does not expose the operational-review write APIs.
Use this reference for grounded discovery, and the supported Product UI/API for
owner-approved setup and scheduling. Do not claim the setup Task can invoke an
unregistered tool.
