# Existing EKS workspace registration: approved implementation design

**Status: approved implementation direction, 2026-11-21.** This revision records
PranavSharma1000's requested decisions and Codex's review of the existing source.
It supersedes the original D1/D2 proposal and the creator-read-only/non-executable
workspace design. It is not a GitHub review approval, merge, deployment, or proof
that the new API works today. Implementation must satisfy the acceptance below.

Source reviewed: `02bdf639c5ba68bedcc6e9eb61b16a7bbd86ee01`, carried unchanged by
design PR #10278 at `4bcd50102bb93c0fa722ce9ac10f142056a632e7`. Related:
[registration #10277](https://github.com/aws-e/adp/issues/10277) and
[execution integration #10276](https://github.com/aws-e/adp/issues/10276).

## 1. Outcome and decisions

An administrator registers an existing AWS EKS cluster once through ADP's CLI
or API. The registering user becomes its workspace administrator; other current
organization members can receive access to the same workspace. No separate
activation command is introduced. Authorized workload execution is allowed;
ADP must not adopt, rebuild or delete the existing cluster or its networking.

| Question | Approved decision |
| --- | --- |
| Where does the API run? | Existing `superplane-api` application/image behind Gateway. No additional service. |
| How does it get credentials? | Existing Gateway Product AWS session endpoint, using the caller's bearer and exact Product connection. No new registration-session endpoint or paid-operation lease for registration. |
| Which tenant? | The authenticated organization supported by the current Gateway-to-domain bridge. Preserve explicit rejection of unsupported tenant switching; no D2 redesign in this issue. Cross-account/cross-region AWS access is independent. |
| Product ownership? | Product identifies credential authority, not workspace ownership. Workspace remains organization-owned. No new Product-to-workspace catalog relationship. |
| Initial administrator? | Registering human receives existing `workspace:administer`, atomically with registration. Preserve its existing implied permissions. |
| Infrastructure ownership? | Explicit external marker protects cluster/namespace/network lifecycle; it does not prohibit authorized workload or operation-owned GPU execution. |
| Ready after registration? | Successful first registration means the installed workload path accepts this target without manual activation. Missing access/runtime configuration produces an actionable failure, not a falsely Ready workspace. |
| What is reused? | Account, cluster, workspace, access and audit tables; existing login, Product credential session, EKS authentication primitives and operation runtime. |

No infrastructure provisioning, network/RBAC/IAM repair, paid canary, new UI,
new agent, cross-tenant redesign or implementation rollout is authorized here.
The implementation delivers source and tests; #10276 delivers the actual GPU/join
execution integration. Its absence must be observable rather than bypassed.

## 2. Verified source and consequences

| Existing source | What was checked / implementation consequence |
| --- | --- |
| [Product session route](../../modules/gateway/src/auth/product_aws_routes.py) | `session` authenticates a human, checks the exact Product connection and calls `assume_bound_role`. Returns STS fields and `Cache-Control: no-store`; no paid lease. |
| [Product authority](../../modules/gateway/src/auth/product_aws_authority.py) | `connection_for_product` checks tenant, Product, membership, AWS role type and credential ID. `current_project` validates a supplied project or resolves the active Base project. |
| [STS delivery](../../modules/gateway/src/internal/assume_role_routes.py) | `assume_bound_role` checks current connection version/role and revalidates access. Internal `credential-assume-role` has worker/tool identity requirements; do not impersonate those callers. |
| [Product session tests](../../modules/gateway/tests/auth/test_product_aws.py) | 23 existing tests executed successfully during this review. They use provider fixtures; they are not live AWS delivery evidence. Teammate/default-project and revocation cases are covered. |
| [Gateway bridge](../../modules/gateway/src/domain_proxy/superplane.py) | `_domain_authorization` verifies a tenant envelope and forwards the bearer only when the selected tenant matches its original organization. Retain this rule. |
| [Product listing](../../modules/gateway/src/products/routes.py) | `GET /v1/products` returns authorized Products including `base_project_id`. Resolve and pin an omitted project before registration; do not invent an ID. |
| [EKS authentication](../../modules/domain-apps/superplane/src/superplane-api/app/services/eks_auth.py), [Kubernetes client](../../modules/domain-apps/superplane/src/superplane-api/app/services/proxy.py) | Reuse `build_cluster_token`, CA handling and `create_k8s_client`. Do not reuse `assume_workspace_role`, which derives a managed role from the workspace name. |
| [Workspace model](../../modules/domain-apps/superplane/src/superplane-api/app/models/workspace.py), [account model](../../modules/domain-apps/superplane/src/superplane-api/app/models/cloud_account.py), [cluster model](../../modules/domain-apps/superplane/src/superplane-api/app/models/cluster.py) | Account number lives in `cloud_accounts.account_identifier`; workspace account/cluster fields are UUID foreign keys. Cluster ARN includes region; namespace must be explicitly bound. |
| [Workspace access](../../modules/domain-apps/superplane/src/superplane-api/app/services/workspace_access.py), [permission expansion](../../modules/domain-apps/superplane/auth/superplane_auth/policy.py) | Grant API requires an explicit workspace administrator; public self-assignment is refused. Admin implies read, spend, provision and credential renewal. Initial creation needs an internal transaction-participating initializer. |
| [Provider bindings](../../modules/domain-apps/superplane/src/superplane-api/app/services/provider_connections.py), [vault evidence](../../modules/gateway/src/internal/vault_metadata_authority.py) | Existing delegation/evidence assumes a human owner and a previously committed workspace/grant. Product sessions do not establish that ownership. Do not fabricate an owner or create a Pending provider connection and claim it is executable. |
| [Workload admission](../../modules/domain-apps/superplane/src/superplane-api/app/services/controller_deployments.py), [executor workspace](../../modules/domain-apps/superplane/executor/superplane_executor/workspace.py) | Current code requires active states, a workspace-keyed profile, namespace, runtime kubeconfig and controller resources. Merely inserting an ARN is insufficient. Target resolution/readiness adaptation is required, not assumed available. |
| [Namespace resolver](../../modules/domain-apps/superplane/src/superplane-api/app/services/workspace_namespace.py) | Existing admission rejects `default` and platform/system namespaces. Require an explicit existing non-reserved namespace. |
| [Canonical publication](../../modules/domain-apps/superplane/workspace_bootstrap/superplane_bootstrap/canonical.py) | Reuse organization and cluster-ARN lock order; prevent another writer from taking ownership of the external registration. |

## 3. API and CLI contract

Proposed public route:
`POST /api/superplane/v1/workspaces/register-existing-cluster`.
Native domain route: `/workspaces/register-existing-cluster`. Add its literal
route to Gateway's allowlist and the domain's organization-admin inventory.

```json
{
  "operation_id": "00000000-0000-4000-8000-000000000001",
  "name": "external-inference",
  "product_id": "example-product",
  "project_id": "example-base-project",
  "credential_reference_id": "00000000-0000-4000-8000-000000000002",
  "aws_account_id": "123456789012",
  "region": "us-east-1",
  "cluster_name": "example-workload-cluster",
  "namespace": "inference"
}
```

All values above are fictional. Product/project IDs are opaque existing ADP IDs,
not necessarily UUIDs. `operation_id` is a UUID. Account is a 12-digit string,
not a database UUID. Credential reference is the exact existing Gateway AWS
connection ID. Validate EKS/Kubernetes name grammar and installed region/account
policy; initially support the commercial `aws` partition. Reject extra identity,
role, endpoint, CA, credential-value and lifecycle fields.

`project_id` may be omitted: API resolves `base_project_id` from authorized
`GET /v1/products`, then calls the session endpoint with that explicit ID.
Resolve it once per new operation and retain the effective project in the
receipt/binding. Retrying an existing operation uses that stored project and
revalidates it; it never silently moves to a newly selected Base project.
`namespace` is required and must already exist. Reuse the current namespace
validation and reserved-name set, which rejects `default` and system/platform
namespaces. Never create a namespace or relax managed-workspace protections.

```sh
adp superplane cluster register \
  --name external-inference \
  --product example-product \
  --credential-reference 00000000-0000-4000-8000-000000000002 \
  --account 123456789012 --region us-east-1 \
  --cluster example-workload-cluster --namespace inference
```

Add optional `--project`, `--operation-id`, `--json`, `--dry-run`, `--yes` using
existing CLI conventions. Dry-run checks local inputs and prints the planned
request only; it makes no network calls or readiness claim. `--yes` suppresses
the prompt, never authorization. Preserve private, tenant-bound request receipts
for exact retry/recovery. CLI never retrieves or prints AWS credentials.

## 4. Request execution and credentials

1. Verify the existing bearer, current organization membership and explicit
   organization registration authority. Resolve the domain organization UUID.
   Apply existing target account/region restrictions independently of adoption
   mode. Workspaces or grants do not get created during this authorization step.
2. Using the original bearer and an installation-configured trusted HTTPS Gateway
   origin, resolve the Product/project and exact connection. Reuse existing
   `GET /auth/credentials/aws/product/{product_id}/connections` metadata and
   `POST /auth/credentials/aws/product/{product_id}/connections/{credential_id}/session`
   with `{ "project_id": "<resolved project>" }`. The session route independently
   authorizes the human, Product and connection. Require `scope=product`, AWS role
   type and matching account. A personal or governed connection is not converted
   or silently substituted; return a supported-connection error.
3. Use a small API adapter with bounded HTTPS calls, no redirects, no response-body
   logging and no token persistence. Configure a dedicated public-Gateway origin
   setting `ADP_GATEWAY_PUBLIC_URL` (new API field `adp_gateway_public_url`,
   empty/unconfigured disables registration) from the existing installation
   Gateway URL. HTTPS only, with no userinfo, query or fragment. Bound each call
   by existing `ADP_VAULT_TIMEOUT_SECONDS`; introduce a total
   `SUPERPLANE_REGISTRATION_TIMEOUT_SECONDS` deadline (default 30, range 1–120)
   covering AWS/Kubernetes/runtime checks, below the configured proxy deadline.
   Do not send human credentials through the
   IAM-signed evidence adapter or take an origin from the registration request.
   Map returned snake-case STS fields to the existing EKS helper's
   `AccessKeyId`/`SecretAccessKey`/`SessionToken` input. Keep them in memory only.
4. Explicitly select the requested region for boto3 and token signing. Check STS
   account and the role identity against the connection metadata, exact ACTIVE
   EKS ARN/name/region, endpoint and CA. Read the existing namespace and record
   its UID plus EKS creation identity. Use the cluster's CA and normal hostname
   verification; close clients and delete temporary CA files on every exit.
5. Run bounded target-readiness checks in §5. Recheck connection metadata/current
   session authorization before committing; no long-lived credential, role
   derivation from workspace name, ambient instance-profile fallback, or fake
   worker invocation is allowed. Credential changes produce a retryable conflict.
6. Commit the domain records in §6 once. Never return session credentials, tokens,
   kubeconfig or private connection material in the public response or receipts.

The Product's existing membership/credential lifecycle remains authoritative.
Workspace access alone cannot confer Product credential access. The caller's
bearer is used only for this request; later workers use their own authenticated
run and existing Product credential delivery, never a stored registering-user
session. Worker `ProjectRun` attribution and `agent_consent` must be checked by
that existing path. Human Product sessions do not enforce agent consent; do not
confuse a successful human validation with worker permission.

## 5. One registration step and honest readiness

**No separate activate operation.** Registration's target binding must be accepted
by the existing workload path once its checks pass. External ownership blocks
cluster/namespace/network adoption and destruction, not workload execution or
cleanup of resources created by an authorized workload operation.

Add an in-process, non-mutating target-readiness adapter alongside existing
workload admission, with a shared target resolver used again when work is
submitted. This is new glue code, not an existing capability or a new service.
It accepts the proposed immutable account/cluster/namespace/Product/connection
binding, and returns timestamped checks with concrete failure codes. It must:

- Validate namespace access and the Kubernetes permissions required by the
  installed execution adapter, using authenticated reads and non-persisted
  SelfSubjectAccessReview requests. Use that adapter's action list, not a
  hardcoded namespace GET treated as universal permission proof.
- Confirm dispatch/runtime availability, the exact provider identity and worker
  credential-delivery support for this Product binding. API-pod connectivity
  alone cannot prove executor connectivity. Require a bounded non-mutating probe
  from the actual execution context when it differs.
- Bind a server-authorized execution profile to this workspace automatically.
  Current profiles are keyed by workspace UUID; the #10276 adapter must resolve
  an installation-authorized reusable tenant profile with this immutable target.
  Never invent a policy/profile from caller fields or require manual per-workspace
  file editing after registration. No eligible profile or ambiguous selection is
  `execution_profile_unavailable`.
- Use the selected adapter's real requirements: if it needs controller CRDs,
  kubeconfig or join prerequisites, verify them or report them missing. Do not
  silently use the managed-controller path for the existing external cluster.

The target consumer and reusable-profile support are explicit #10276 integration
work. #10277 owns the binding and readiness contract; implementations must test
that shared boundary together. Missing support returns 503 with named blockers
and **no new canonical registration rows**. Operators can retry the same command
once installation/access is fixed; there is no user activation step.

On success, return `ready_for_execution: true`, meaning this target is eligible
to accept authorized workload requests under the installed adapter. It does not
guarantee future GPU availability, Spot capacity or successful inference.
Per-workload permissions, budgets, plans/approvals, current credentials and
provider capacity remain checked for each real operation. Registration allocates
nothing and does not manufacture quota/capacity readings or paid-operation leases.

## 6. Database transaction and target binding

Reuse existing tables; all newly created domain rows commit atomically. Product
IDs are credential-use context, not a new workspace ownership hierarchy.

| Table / field | Write or reuse |
| --- | --- |
| `cloud_accounts` | Reuse `(org_id, account_identifier)` after provider/account consistency checks, or insert an AWS account reference. Actual account number in `account_identifier`; store only verified non-secret role/reference metadata. Existing account ownership and unrelated connections remain unchanged. |
| `clusters` | Store exact EKS ARN/endpoint, `org_id`, name, `cloud_provider=aws`, `cluster_type=eks`, `status=registered` and link to this workspace; externally managed marker in `actual_state_json`. Do not set heartbeat/managed-bootstrap evidence, sharing or platform eligibility. |
| `workspaces` | Store name, organization, `aws_account_id=cloud_accounts.id`, `cluster_id=clusters.id`, `isolation_mode=dedicated` (one workspace binding per EKS target; no claim of infrastructure ownership), existing `namespace_name`, request identity and canonical request JSON. Use distinct `registered` status; update target readers/admission to recognize it without pretending bootstrap completed. |
| Credential reference binding | Keep exact `product_id`, effective `project_id`, credential ID, namespace UID, EKS creation identity and schema version in the existing workspace request / cluster registration metadata; retain the reference in account `adp_credential_ids_json`. This is target configuration, not authority to retrieve credentials. |
| `workspace_grants` | Initial registering human, `workspace:administer`, revision 1, via an internal initializer after organization authorization. Existing expansion includes read/spend/provision/renew; do not change global role semantics. |
| `events`, `workspace_grant_changes` | Auditable actor, grant/request IDs and non-secret changes using existing access/audit conventions. Factor flush-only primitives where existing services commit internally. |
| Proposed `cluster_registration_requests` | Small additive receipt table: `(org_id, operation_id)` primary key, request/effective-binding digests, workspace ID, immutable actor and creation timestamp. Stores aliases for retries with different request IDs; not another cluster registry. |

**Correction to the original proposal:** this Product session path must not create
human-owned `provider_connections`/`provider_connection_bindings` or mark them
Active based on a namespace read. Their current owner/delegation model is not the
Product session model. Existing rows are left intact and conflicting ownership
is refused. Likewise, do not create a second secret or require a manual domain
credential-registry entry merely to use a verified Product connection. Later
operation authority resolves the stored Product connection through Gateway's
existing Product/run checks. This avoids fabricating the old pending/activation
flow. Document and test the consumer branch explicitly.

Take canonical organization→ARN advisory locks in the same order as existing
publication, then short row locks. Reread authority and binding, reject conflicting
name/ARN/namespace/credential or an existing managed/default/shared target, and
insert/flush all rows. Reuse an identical external registration; every successful
request ID receives a receipt. Request digests exclude `operation_id` and normalize documented defaults;
alias matching uses the effective binding, including resolved project.
A request-ID payload change is 409; any flush,
grant, audit or commit failure rolls back all new canonical rows and receipts.
Gateway's independent credential-use audit is not rolled back by a domain failure.

Replays recheck caller access and current target identity. They never grant a new
caller administrator rights, revive revoked grants, switch a reference, or treat
an EKS/namespace recreation as the same target. Use an existing receipt's resolved
project for exact recovery. A new ID resolving to the same effective binding
returns the same workspace/cluster/account IDs. No silent cross-tenant takeover.

## 7. Shared access and infrastructure protection

Use existing `/workspaces/{id}/access/v1/grants`, `/me` and grant-revocation routes.
The registering administrator can authorize other current organization members;
readers see the same workspace ID. Preserve permission ceilings, current-member
checks, revision/idempotency rules and public no-self-assignment behavior.
An ungranted user is denied; revocation stops future access without deleting the
workspace. Running work follows existing operation cancellation/revocation rules.

Put the external-ownership check at lifecycle admission, canonical publication,
reconciler, retirement, default-workspace and cleanup boundaries. A corrupted
status must not erase the external marker or make it managed. Ordinary workspace
DELETE must refuse cluster teardown for this binding; deregistration is separate
future work. Account deletion must respect live references.

Workload submit/preview, target access and operation-owned cleanup must accept
an external target when their normal grants, Product/run authority and readiness
checks pass. Do not blanket-reject it in proxy/kubeconfig/controller routes.
Adapt only the selected supported workload path; unsupported execution modes
report their own limitation. Recheck incarnation/namespace UID before effects.
Never include the pre-existing cluster, namespace or networking in owned-resource
cleanup inventories.

## 8. Responses, errors and compatibility

201 for first registration; 200 for an authorized identical replay. Return
operation/workspace/cluster/cloud-account IDs, cluster ARN, effective namespace,
Product/project/credential references, `registration_status: registered`,
`ready_for_execution: true`, readiness adapter/version and timestamped check
results. Do not return a global health claim or synthetic controller heartbeat.

Use `{ "detail": { "code": "...", "message": "...", "checks": [] } }`:
401 login invalid; 403 registration/target authority denied; redacted 404 for
inaccessible Product/connection/workspace; 409 input/binding/identity conflict or
unsupported tenant selection; 422 malformed request or insufficient target
permissions; 503 Gateway/runtime/profile/network unavailable. Preserve meaningful
upstream reasons; do not render every 403 as administrator-required. No new
registration rows on validation failure; existing rows survive failed rechecks.

Keep old managed/adopt behavior unchanged. Literal route registration precedes
parameter routes. Add fields compatibly to read responses and advertise the new
CLI/API capability only when the implementation is available. Run migration and
external-aware consumers before enabling the writer. Do not roll back to software
that interprets external rows as managed; disable the new writer first.

## 9. Acceptance and implementation handoff

All tests below are implementation requirements, not results claimed by this
source-only design. Assignee supplies revision-bound evidence before merge.
Use real API/auth/SQL/CLI wiring and isolated PostgreSQL, with external service
fixtures, fixed IDs/clock, synchronized concurrency and bounded observation.

| ID / scenario | Decisive test |
| --- | --- |
| AC-01 / SCN-01 | Normal admin registers with adopt disabled and another permitted AWS region. Assert exact account-number→UUID links, resolved Product project, target binding and ready result; installed execution adapter accepts the same IDs with no activation. No infrastructure effects. |
| AC-02 / SCN-02 | Invalid login, ordinary member, wrong tenant/Product/connection and revoked membership fail before unauthorized credential use or new domain rows. Preserve unsupported tenant-switch refusal. |
| AC-03 / SCN-03 | Concurrent requests, changed payload, different-ID aliases, dropped response, recreation, canonical writer races and grant/audit/commit failures produce stable IDs or defined conflicts, complete rollback and no restored grants. Inspect with a second SQL connection. |
| AC-04 / SCN-02 | Wrong account/role/region, bad CA, missing/reserved namespace, denied permissions, disabled agent consent, missing runtime/profile or executor connectivity yield exact blockers and no falsely Ready/new workspace. No secret leakage. |
| AC-05 / SCN-01 | Reconcile/adopt/delete/global cleanup cannot own or remove the external cluster/namespace/network, including corrupted status. Authorized workload admission and cleanup of operation-created resources remain allowed. Existing managed/adopt tests still pass. |
| AC-06 / SCN-04 | Installed CLI login→Gateway→API→existing session endpoint→fixture target, including Base-project resolution, JSON/dry-run, exact retry, denied context, packaging and useful errors. No new credential endpoint. |
| AC-07 / SCN-05 | Initial creator admin commits with all registration records; grant a teammate read, verify identical workspace IDs, deny ungranted/non-admin callers, revoke and confirm future denial. Registration replay never elevates another user or restores access. |

The [backlog](10277-registration-backlog.md) names exact implementation boundaries.
No full-platform redesign is required before coding. Missing runtime integration
is a tracked implementation/install prerequisite, not an unresolved product
choice and not grounds to fabricate readiness. Live AWS authority, networking,
connection Product scope and paid execution remain to be verified at deployment.

The inventory and migration TSVs preserve the original architect discovery at
the cited baseline; their historical disposition labels are not the current
execution policy. This revision's decisions and backlog define the scope.

Documentation checks: existing inventory/migration/link audit, public-doc scan
and whitespace check. Existing Product AWS tests were run (23 passed); the new
registration API/CLI and its acceptance tests do not exist in this design PR.
