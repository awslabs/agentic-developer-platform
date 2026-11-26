# Registered-cluster access and original hybrid nodes

Use this with the installed AWS or Nebius hybrid execution profile. Read the
selected provider reference for its supported actions and constraints. All values
below come from the registered workspace, admitted execution and original node
receipts; compute regions and models can differ between children.

## Before any paid launch

Discover the existing AWS connection with `adp-cred list` (a metadata array with
`service`, `label` and `credential_type`). Match it to the registered EKS target,
not to the worker's management account. Use the broker for every target AWS and
Kubernetes command. An AWS denial from the management instance role says nothing
about the registered broker connection; an actual broker refusal must be resolved
through that connection's existing authorization.

After create or capacity allocation, read the admitted execution without an
action. Admission itself does not launch a VM:

```sh
adp superplane deploy execution --workspace "$WORKSPACE" --id "$DEPLOYMENT" \
  --json > child-execution.json
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  aws sts get-caller-identity --output json
```

Match both the STS account and assumed role to `detail.target` (or `target` in a
raw API response). Set `REGISTERED_CLUSTER_CONTEXT` to its exact `cluster_arn`;
the shared workload helper requires that ARN, not a friendly context alias.
Derive the cluster name from that ARN and use the returned target region. Prepare a private kubeconfig using this same connection and
the registered cluster name/region. Keep `KUBECONFIG` pointing to it for subsequent
commands; never print its contents or commit it:

```sh
umask 077
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  aws eks update-kubeconfig --name "$REGISTERED_CLUSTER_NAME" \
  --region "$REGISTERED_CLUSTER_REGION" --kubeconfig "$KUBECONFIG" \
  --alias "$REGISTERED_CLUSTER_CONTEXT"
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/prepare_nodes.py preflight \
  --execution-file child-execution.json --context "$REGISTERED_CLUSTER_CONTEXT"
```

The helper verifies STS, the registered endpoint, AWS exec authentication and a
real target node-list read. Its kubeconfig must use the current broker environment,
without a profile, role or static-token override. This verifies cluster access;
provider launch and subsequent action permissions still come from their actual
API results. Keep private error receipts when a check fails; do not substitute
an administrator kubeconfig or launch through another identity.

## During hybrid finalization

For each child, submit `launch` once and GET until its action has `observed: true`.
Then submit and observe, in order, each original node's `wireguard-node-N`,
`wireguard-gateway-N` and `join-node-N`. `status: SUCCEEDED` without
`observed: true` is not the next-step signal. Submit `finalize-node-N` once.
GET the same execution until it returns the original `nodes` receipt; this can
have zero GPUs and finalization still pending. Save that fresh response, then:

```sh
adp-cred assume --service aws --label "$CONNECTION_LABEL" --exec \
  python /app/skills/skypilot/scripts/prepare_nodes.py prepare \
  --execution-file child-execution.json --context "$REGISTERED_CLUSTER_CONTEXT" --apply
```

Repeat `--execution-file` for independent children of the same registered target.
The helper validates each original Node UID, provider ID, managed-node name and
advertised address. It patches only `superplane.ai/capacity` with the execution's
**`cluster_name`**, testing UID, provider ID and resource version. An operation or
allocation UUID is not the label value. Existing labels and taints are preserved;
a changed node or conflicting capacity label is refused. The label enables the
installed NVIDIA device plugin; waiting for GPUs before this step can deadlock.

It also discovers pending serving CSRs authenticated as those original nodes and
uses `approve_serving_csr.py` to validate the signature, subject, SANs, usages and
live Node identity before a UID/version-bound approval. This enables normal logs,
exec and port-forward over the registered TLS path. It never bulk-approves CSRs.
Omit `--apply` for validation only. Reruns do not rewrite correct labels or decided
CSRs. If no receipt exists, keep observing finalization; do not guess node names.

Continue the execution GET until finalization is observed and each required node
has its approved allocatable GPU count and Ready state. The helper does not settle
the execution API operation. Re-run preparation against fresh receipts when a
serving CSR appears later. Preserve installed Cilium, CoreDNS and shared networking.
