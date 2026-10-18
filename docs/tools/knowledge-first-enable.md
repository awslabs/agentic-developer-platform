# First enablement of the private Knowledge target

This is an additional protected release prerequisite. Follow the canonical
[agent deployment guide](../adp-platform-deployment/deploy-with-agent.md), retain
each existing owner's configuration and state, and keep retired legacy API
routes disabled. Source support and a successful plan do not qualify live tools.

The tools deployment identity cannot create targets by default. AWS authorizes
`CreateGatewayTarget` against the existing **gateway ARN**; target names,
endpoints and future target IDs cannot be constrained by IAM. The protected
workflow therefore validates the exact saved Terraform plan against a separate
operator-selected binding before applying that artifact.

## Prepare the existing owners

1. Provision and verify the private edge through its owner. Obtain its real
   `mediator_url` and `managed_private_endpoint` outputs. The endpoint must use
   dedicated security groups, private subnets in different availability zones
   and endpoint-specific regional DNS, with execute-api private DNS disabled.
   Do not manufacture a URL, security group or target ID to pass a gate.
2. In the **tools bootstrap** owner, explicitly set
   `enable_gateway_network_service_linked_role=true`. This owns the account-wide
   `AWSServiceRoleForBedrockAgentCoreGatewayNetwork` for
   `bedrock-agentcore.amazonaws.com`. If the role already exists, identify its
   owner first and retain that owner; import only a previously unmanaged role
   into one reviewed bootstrap state. Do not create one copy per environment. `prevent_destroy` retains the
   shared role; keep this independent setting enabled after Knowledge withdrawal.
   The tools release role continues to deny all IAM mutation.
3. In the **trusted automation** owner, explicitly set
   `tools_knowledge_target_creation` to the edge's actual `vpc_id`, `subnet_ids`
   and resource-gateway `security_group_ids`. Preserve `tools_gateway_arn`, the
   existing target bindings, all other owner inputs and the existing state key.
   Terraform checks that the selected subnets are private, in distinct AZs and
   in the same VPC as the security groups. The default `null` grants nothing.
4. Review the saved owner plans before applying them. The optional managed policy
   permits target creation only on the existing gateway and ENI creation only
   with the selected subnet/SG resources. New ENI IDs require an account/region
   scoped `network-interface/*` ARN. EC2 Describe calls require `Resource="*"`
   and are restricted to the selected region. Both existing action ceilings
   include the same optional actions. Other gateway, IAM, key, state, resource
   deletion and existing release restrictions remain enforced.

The network service-linked role creates and manages AWS's tagged resource
gateways and related service dependencies. The release caller receives no
general VPC Lattice or service-linked-role creation permission.

## Bind the intended target in the protected workflow

The existing protected `ADP_TOOLS_RELEASE_SELECTORS_JSON` secret is required by
both release and drift validation. Its account and region must match the job,
and `components["platform targets"]` must contain the exact `gateway_id` and
complete existing `target_ids`. These selectors are checked against every
retained target, including no-op and output-only plans; the guard does not infer
approval from Terraform's own `before` values. Preserve the other components in
the existing selector document. Read-only access to the selected shared Lambda
remains supported, including Terraform's deferred data-source read action.

Set the `ADP_TOOLS_KNOWLEDGE_CREATE_JSON` variable on the selected protected
`adp-tools-deploy-<environment>` GitHub environment. It is a separate input from
the private Terraform overlay, and does not contain the edge proof. Required
fields, with no extras:

| Field | Source |
|---|---|
| `version` | Integer `1` |
| `gateway_arn` | Reviewed existing tools gateway ARN |
| `endpoint` | Actual edge `mediator_url` |
| `vpc_id` | Actual `managed_private_endpoint.vpc_id` |
| `subnet_ids` | Actual `managed_private_endpoint.subnet_ids` |
| `security_group_ids` | Actual `managed_private_endpoint.security_group_ids` |
| `routing_domain` | Actual endpoint-specific regional routing domain |

Missing binding means no new targets. The validator permits only one new
`aws_bedrockagentcore_gateway_target.knowledge[0]`, with name `knowledge`, the
existing gateway, `DYNAMIC` MCP server metadata, execute-api IAM credentials,
the exact private mediator URL and exact IPv4 managed network. Unknown authority
fields, unrelated target creation, extra credential/forwarding configurations,
replacement, deletion, state imports and state moves are refused. Existing
target updates remain supported under their existing gateway and target IDs.

Before assuming the deployment role, the protected workflow compares
`modules/tools/deploy.sh` and `release_plan.py` with the running workflow revision.
An older `manual_source_revision` cannot resurrect an older plan validator after
IAM opt-in. Select a reviewed main source containing the current guard; do not
remove this comparison to deploy an older source. Activate the optional role
permissions only after this workflow definition is deployed and no older
unguarded release job remains pending.

Native release preflight still occurs before Terraform initialization and apply.
Use the original owner approval, explicit fixture, dedicated native access
session and matching protected job/source/definition/run delivery. Do not fake
workflow environment variables, invent a correlation or retry an unknown
operation to obtain these inputs.

## Complete the runtime and target sequence

Apply the exact-key verifier grants through the bootstrap owner, and deploy the
reviewed Gateway, Door, façade and interceptor code. Publish verified mediator
settings privately with the target ID absent so the first target can bootstrap
metadata. Then run the original protected target release, including its READY
checks and authenticated native smoke. Only after independent matching READY
readback may the returned target ID be published to Gateway and a fresh protected
catalogue record accepted. Update the protected existing-target selectors with
that independently verified ID before the next release or drift job. Remove the first-create binding when it is no longer
needed; ordinary existing-target updates do not require it.

Target creation, schema discovery and native release smoke do not establish the
separate two-owner live Knowledge acceptance matrix or paid/write admission.

AWS references:

- [AgentCore actions and resource constraints](https://docs.aws.amazon.com/service-authorization/latest/reference/list_bedrock-agentcore.html)
- [Managed private endpoint prerequisites](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/vpc-egress-private-endpoints.html)
- [Gateway service-linked role](https://docs.aws.amazon.com/bedrock-agentcore/latest/devguide/service-linked-roles.html#gateway-service-linked-role)
- [EC2 action and resource constraints](https://docs.aws.amazon.com/service-authorization/latest/reference/list_ec2.html)
