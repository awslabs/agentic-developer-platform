# Management namespace node access

The existing issue-agent hybrid actions can use a namespace on the installed
management cluster. The API uses the canonical active membership and its projected
mutator token for namespace requests. It uses the installed credential authority's
issuer privately for original allocation Node observation, preparation and deletion.
Product AWS credentials still cannot authenticate to the management Kubernetes API.

Add this optional input to the existing Superplane installation environment:

```yaml
management_workspace:
  version: 1
  bootstrap_role_arn: arn:aws:iam::123456789012:role/adp-example-superplane-api-producer
  bootstrap_role_id: AROAEXAMPLEAPIROLEID
  cluster_id: 00000000-0000-4000-8000-000000000001
```

The role must be the existing installation-owned API producer IRSA identity. The
cluster ID must select one installed `credential_controller.authorities` document
whose `target` equals its `management_target`. Keep the installed authority's
issuer/projector role IDs, EKS entry identities, CA, namespace admission policy,
and reader/mutator projection identities. `direct_execution: true` and the existing
`api_producer_role` configuration are required. No Product-to-cluster map is added.

The renderer mounts an immutable configuration and the existing mutator Secret
only into the API container. It selects `--register-management` for the existing
one-time credential registration Job. The maintained API producer Terraform adds
only `sts:AssumeRole` for the exact installed issuer/projector and `iam:GetRole`
for the API's own role. The existing saved-plan and identity checks remain.

The issuer receives an app-owned ClusterRole: Node `get`, `patch`, `delete`; CSR
`get`, `list`; CSR approval `update`; and `approve` only for the
`kubernetes.io/kubelet-serving` signer. The tenant, Product connection, reader and
mutator receive none of these permissions. Kubernetes RBAC cannot constrain
dynamic Node names by allocation: the private API adapter enforces original SSM
activation membership, provider ID, address, recorded Node UID and conditional
resource version. Foreign workspace labels and capacity labels refuse mutations.

For an installation without credential actors, the app-owned
[`management-credentials` Terraform root](../infra/management-credentials/README.md)
creates the three scoped roles and two EKS access entries against the existing
cluster. Its outputs supply actual identities to the authority document; namespace
RBAC, admission policy, projection Secrets and database preparation remain required.

Already installed actor roles retain their original owners. Their owning
Terraform roots must include the exact API principal's `sts:AssumeRole` trust
statement. `management_workspace_required_actor_trust` publishes these statements
for composition; this module does not import or take ownership of those roles.
Their existing identity/read permissions and permission boundaries must allow the
credential transport's checks. An unprepared trust relationship is a deployment
prerequisite, not a completed implementation or live validation claim.

During the existing `finalize-node-N` observation, the API prepares only the
original node, reusing the maintained serving CSR signature, requester and SAN
validator. Preparation can occur before GPUs become allocatable, avoiding a device
plugin label deadlock. Finalization still waits for actual Ready and GPU evidence.
The original `cleanup-node-N` action deletes the recorded Node with UID and resource
version preconditions only after provider inventory is empty, then proceeds with
the existing gateway/SSM cleanup. Dedicated targets keep their brokered helper path.

Source tests cover original hybrid join observation, exact readiness, Pod placement,
foreign/platform Node refusal, replacements, label conflicts, optional installation
grants and exact producer IAM. These tests do not launch capacity or establish a
live management-cluster workload result. Apply only through the existing reviewed
installation workflow and perform the separately authorized live acceptance there.


## Product workspace setup

After this optional one-time installation, open a Product → **AI Superplane**
and enter a workspace name. The API derives a unique namespace and reuses the
installed cluster, existing Product AWS connection, credential controller and
native SkyPilot execution. The Product must already have one usable AWS connection
for the installed management cluster account (an exact Superplane cluster/region
connection is preferred; otherwise one unambiguous general account connection).
It does not provision another EKS cluster. Create
additional workspaces the same way; each has its own namespace and credential.

The equivalent signed-in CLI command is:

```sh
adp superplane cluster register --placement management \
  --product example-product --name experiment-a --yes
```

Add `--project` to select a non-default Product project. The original operation ID
is retained for retries. The response stays `registering` until the existing
controller issues both scoped credentials and the API observes its current
mutator projection. The Product tab polls that status automatically.

Current Product members can discover and execute in these workspaces without a
second workspace membership assignment. The Product owner administers workspace
creation/removal. Existing dedicated registrations retain their original access
and target inputs. Namespaces isolate Kubernetes objects and credentials; they
share the same management control plane.

Issue agents obtain namespace-only access through the existing workspace
`kubeconfig` API using their verified original Product run. The installed
`workspace_kubeconfig.py` helper writes the short-lived credential to a private
file; agents use the existing workload and inference helpers with it. Cluster-wide
node preparation stays inside the trusted API path described above.

Remove a workspace only after its normal workload/node cleanup reports absence.
The existing delete endpoint revokes that namespace's credentials, waits for the
controller's revocation receipts, and removes the exact namespace by UID. Repeat
delete while status is `Teardown`; it never deletes the management cluster or a
sibling workspace. Live acceptance still needs two registered workspaces, a GPU
workload in each, cross-namespace access refusal, and W1 cleanup while W2 runs.
