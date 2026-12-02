# Management namespace credential actors

This small root owns three new Superplane roles and two EKS STANDARD access
entries for the existing credential-controller and API transport. It references
the existing management EKS cluster, OIDC provider and API producer role. It does
not create capacity, Kubernetes grants, database users or credential material.

Supply `account_id`, `region`, `management_cluster`, existing `namespace`, a
stable installation-specific `name_prefix`, and the existing `api_role_arn`.
`actor_groups` defaults to distinct `superplane:management-issuer` and
`superplane:management-projector` groups; the Kubernetes grants must use those
same groups. Initialize with the selected app-owned S3 backend key and review a
saved plan before application. Do not import roles owned by another root or let
two roots manage them. Roles and entries retain their identities across routine
updates because installed authority documents pin their immutable IDs.

The controller trusts only its exact IRSA ServiceAccount and assumes only the
two actors. Each actor trusts the controller and existing API role, and can read
only its own IAM role, its own access entry and the selected cluster. No EKS
access policy is attached. Kubernetes authority comes from the separate existing
installation manifests, including namespace delegation and projection grants.

After application, use `controller`, `actors` and `target` outputs when preparing
the existing `Authority` document. Observe the admission policy/binding and
projection namespace/Secret UIDs separately; Terraform cannot invent them. Pass
`management_workspace_actor_roles` to the original control-plane root so its API
role receives the existing exact AssumeRole/self-GetRole policy. This root does
not own or edit that API role.

Complete the [management workspace installation](../../installation/MANAGEMENT-WORKSPACE-NODES.md)
with the distinct renewal and registration database Secret projections, then run
the full installer foundations/registration/rollout path. A scoped image rollout
does not register the authority. Source tests establish IAM scope only; live
registration remains the check of actual identities, cluster access and mounts.

Run `terraform init -backend=false` and `terraform test` for credential-free
mocked validation. No live resources are created by these tests.
