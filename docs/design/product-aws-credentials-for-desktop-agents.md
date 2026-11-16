# Product-scoped AWS credentials for desktop agents — Design Note

**Status:** Design only — investigation complete against `origin/main` (67c6fbccd). No implementation, no deployment, no live AWS or cluster action taken.
**Author:** @agent-architect (investigation session 2026-11-12)
**Issue:** unfiled. Proposed as a sibling of the GitLab credential-broker epic #9189 (same "one broker, three authenticated callers" shape) and a continuation of #481 (`aws_role` + STS delivery).
**Related:** #481 (aws_role delivery path), #3142 / #3175 (per-run credential-authorization binding), #4692 (per-principal AWS account routing), #9189 / #9198 (identity-bound GitLab broker for laptops, Dev Boxes and EKS), #9640 (Dev Box owner-session parity).

**Implementation update:** [Shared AWS access in a Product](../product-onboarding/product-aws-access.md)
describes the implemented ownership, team membership, protected worker and CLI
session paths. It uses Product-owned vault connections and the existing broker;
the separate environment-grant model below remains a historical proposal.

---

## Executive summary

The owner's statement is *"desktop agents don't have a reliable way to get access to AWS accounts tagged to the product; the agents running in EKS do this via the gateway."*

The investigation shows the premise needs one correction and one confirmation.

**Correction — there is already one broker with five callers, not an EKS-only mechanism.** Every AWS credential ADP issues goes through `assume_bound_role`
(`modules/gateway/src/internal/assume_role_routes.py:189`) and `sts_assume_service.assume_role`
(`modules/gateway/src/internal/sts_assume_service.py:168`). The five callers are the EKS worker route, the Dev Box host route, the GitHub-Actions deployment route, the product-source verification probe, and the native (laptop/macOS) one-shot delivery. The Dev Box path is implemented, documented and live
(`modules/gateway/src/crew/host_aws.py`, `modules/user-services/dev-box/README.md:11-51`). So the missing piece is not a broker and not a desktop transport.

**Confirmation — the missing piece is the *source of authority*.** All five callers resolve to a `UserCredential` that is **personally owned by one human**, and the customer IAM role that the default template creates is **pinned to that one human's ADP user id in its trust policy**
(`modules/gateway/src/auth/cfn_templates/aws_role_v1.yaml:24-54`: `"aws:RequestTag/adp:user_id": !Ref UserSessionTag`). A Product's AWS account association *does* exist — `product_source_bindings` with `kind='environment'`, `provider='aws'` — but that row points at one member's personal connection, and the credential-visibility predicate
(`modules/gateway/src/auth/vault_service.py:83`) only admits the owner. Every other member of the Product sees the environment rendered as unavailable
(`modules/gateway/src/products/source_routes.py:838`, `connection_access` at `:134`).

So a desktop agent today can obtain *"the AWS accounts this particular human personally connected and consented to"*, never *"the AWS accounts associated with this Product"*. If the human who connected the account is on leave, changes machine, or was never the one who ran the CloudFormation stack, the Product has no AWS access at all — and the refusal arrives as a silently empty list.

**The fix in one line:** a server-owned, revocable **Product AWS environment grant** over the existing verified `product_source_bindings` row, a **new product-pinned role template** (`adp:product_id` instead of `adp:user_id`), and **one broker surface** reachable by the three principals (EKS run, Dev Box, laptop) with a single enumerated refusal vocabulary — so that Product membership and Product role, not personal connection ownership, decide who gets credentials.

---

## Findings map (verified against `origin/main`)

| ID | Finding | Location | Consequence |
|----|---------|----------|-------------|
| F1 | One STS broker, five authenticated callers. Each supplies its own proof, a `binding` naming the principal human, a `validate` callback re-run before and after every effect, and audit fields. | `internal/assume_role_routes.py:189-448`; callers at `internal/assume_role_routes.py:161`, `crew/host_aws.py:84`, `orchestration/deployment_credentials.py:221`, `products/aws_environment_verification.py:17`, `auth/native_credential_service.py:272` | Positive — the extension point already exists. Add a caller, not a broker. |
| F2 | Product→AWS-account association exists, reached through the Project. `namespace` is the 12-digit account id, `native_id` the region, `credential_id` the verified `aws_role` credential. | `products/models.py:126-170`; semantics fixed at `product_onboarding/source_discovery.py:66-96`; enforced at `products/aws_environment_verification.py:41-44` | No new association table is needed. |
| F3 | `user_credentials` has **no** product scope and cannot gain one cheaply: owner columns are `user_id` XOR `team_id` XOR `domain_app_id`, with org implied by all-NULL, and `owner_scope` returns only those four rungs. | `shared/models/vault.py:114-212` (`owner_scope` at `:201`) | Product scope must be layered *outside* the credential row. |
| F4 | `credential_service_delegations` is the existing product-scoped delegation primitive: `tenant_id`, `product_id`, `project_id`, `credential_id` XOR `installation_id`, `service_id`, `operations`, `capabilities`, `expires_at`, `revoked_at`, `binding_generation`, `parent_delegation_id`. Its principal today is an **L5 service id**, never a desktop. | `shared/models/vault.py:404-433`; consumption at `shared/identity/product_scope.py:92-164` | The authorization shape to reuse. The gap is its principal vocabulary. |
| F5 | The default personal role template pins the role to **one** ADP user via `aws:RequestTag/adp:user_id`, on both the `AssumeRole` and `TagSession` statements. The Bedrock-routing template v2 deliberately drops that condition, with the rationale written into the file. | `auth/cfn_templates/aws_role_v1.yaml:24-54`; `aws_role_v2.yaml:69-99` | A Product role usable by several members is impossible under v1 **without widening v1**, which must not happen. A third template is required. |
| F6 | Every assume is additionally gated by an exact-ARN Terraform allowlist on the gateway IRSA policy; wildcards are rejected and platform-account roles are refused. | `platform/infra/modules/eks/main.tf:604-631`; `platform/infra/variables.tf:266-274` | A second, operator-controlled authorization boundary already exists and must be preserved. |
| F7 | The shared `X-Internal-Api-Key` is **never accepted**. The only internal-plane success paths are an edge-vouched IAM identity and the tools assertion; the fall-through is a 403. Docstrings elsewhere still claim otherwise. | `internal/auth_deps.py:3-4`, `:34-131`; stale claims at `internal/assume_role_routes.py:8`, `shared/config.py:162-163` | The "don't hand a desktop the internal key" constraint is already structurally satisfied. Keep it that way. |
| F8 | Six distinct causes collapse into one refusal, and the Dev Box list path discards refusals entirely. | `auth/aws_connection_authority.py:60-80` → `connection_conflict()` at `:19`; `crew/host_aws.py:106-109` (`except HTTPException: continue`) | This is the owner's "unreliability", in code. A connection that exists but is unverified simply vanishes, then the assume says `aws_not_connected`. |
| F9 | The Dev Box owner session (60 min, `delegation = dev-box:<box>:<run>`) is **attribution, not permission**, carries no product/project scope, and cannot reach any AWS route. | mint `crew/orchestration_read_routes.py:79-157` (`OWNER_SESSION_MINUTES` at `:64`); verify `auth/owner_session.py:70-120` (docstring `:18-20`) | The owner session must not be made the AWS authority. It is coarse (whole-user revocation only) and unscoped. |
| F10 | `organizations.aws_accounts` is tenant-level, shape-collided between two writers, and its only consumer performs a membership test that cannot succeed for the object shape. | `shared/models/organization.py:30`; writers `admin/schemas.py:19` vs `admin/identity/schemas.py:32`; consumer `auth/tenant_resolver.py:250-252`; documented defect `docs/design-notes/4692-per-principal-bedrock-account-routing.md:759-797` | Must not be used as the product→account inventory. |

---

## Q1 — Where does Product→AWS-account association live?

**It exists, through the Project, as a verified source binding. It is not on the `Product` row, not in the vault, and not in `organizations.aws_accounts`.**

```
Product            products (tenant_id, id)                   products/models.py:14
  └─ ProductProjectBinding   product_project_bindings          products/models.py:64   (valid_to IS NULL)
       └─ Project            projects                          products/models.py:45
            └─ ProductSourceBinding  product_source_bindings   products/models.py:126
                 kind='environment', provider='aws'
                 namespace  = 12-digit AWS account id
                 native_id  = region
                 credential_id → user_credentials (service='aws', credential_type='aws_role')
                 status ∈ unverified|healthy|degraded|revoked|unlinked
```

The AWS semantics of `namespace`/`native_id` are fixed in
`modules/gateway/src/product_onboarding/source_discovery.py:66-96` (`"kind": "environment", "namespace": account, "native_id": region`) and re-asserted on every verification in
`modules/gateway/src/products/aws_environment_verification.py:41-44`:

```python
if (binding.namespace, binding.native_id) != (account, region):
    return denied()
```

The row is keyed by `project_id` but **authorized by product**: the route prefix is
`/v1/products/{product_id}/projects/{project_id}` (`products/source_routes.py:33`) and `product_id` is gated by `scoped_product` (`gitlab/homes.py:67`, `products/routes.py:691`). The UI is `ProductConnectionSetup.tsx:13` (`{ id: 'aws', name: 'AWS account', ... }`) and `ProductSources.tsx:442-449` ("Verified account … · role … · regions …", "Link environment to project").

A second, L5-specific expression also exists and carries `product_id` directly: `l5_service_bindings.provider_identity = {account_id, role_arn, region}` (`modules/L5-services/src/l5_services/models/binding.py:12-42`) with a plural `settings["devops"]["accounts"]` list that activation currently caps at exactly one account (`modules/L5-services/src/l5_services/devops_configuration.py:209`, `modules/gateway/src/l5_devops_activation.py:49`).

**Verdicts on the candidates in the brief:**

| Candidate | Verdict |
|---|---|
| `credential_service_delegations` | **Partially** — it is the product-scoped *authorization* edge (`product_id` + `credential_id` + `operations` + `expires_at` + `revoked_at`), but it carries no account id and presupposes the binding. `vault.py:404-433`. |
| `organizations.aws_accounts` | **No** — tenant-level and defective (F10). |
| `organizations.role_mappings` | **No** — Identity-Center role-name→id, `dict[str,str]` (`admin/schemas.py:20`), no reader resolves accounts from it. |
| A `product_id` column on `user_credentials` | **Does not exist and should not be added** (F3). |

---

## Q2 — How a user registers an AWS account today

1. **UI**: `/settings/credentials/aws/connect` → `ConnectAwsForm.tsx`. The user types a **nickname** and a **12-digit account id** only (`:227-258`). *Nothing is pasted back* — no role ARN, no external id. The ARN is derived server-side as `arn:aws:iam::{account}:role/ADP-Agent-{nickname}` (`auth/cfn_template.py:179-181`) and only ever *displayed* (`ConnectAwsForm.tsx:318`); `AwsConnectionRow.tsx:18-21` notes the ARN "is on no response model this app receives".
2. **`POST /auth/credentials/aws/connect`** (`auth/aws_connect_routes.py:248-328`): mints `external_id = str(uuid.uuid4())` (`:262`) — per connection, never caller-supplied (`ConnectImportRequest.external_id: None = None`, `:166`); runs `validate_customer_role`; writes the Secrets Manager payload `{role_arn, external_id, account_id, default_region}` (`:269-285`) and a `pending` `UserCredential` with `scopes={"account_id","role_arn","status":"pending"}` (`:288-302`). The session tag value is the **Postgres `users.id`**, not the Cognito sub (`:308-311`).
3. **What the customer deploys**: a CloudFormation Quick-Create stack whose `templateURL` is a 10-minute pre-signed GET of `cfn-templates/aws_role_v1.yaml` from the private frontend bucket (`auth/cfn_template.py:31-36`, `:87-109`, `:135-176`; uploaded by `modules/gateway/scripts/deploy-frontend.sh:133-138`).
4. **Trust policy carried** (`auth/cfn_templates/aws_role_v1.yaml:24-54`):

```yaml
- Effect: Allow
  Principal: { AWS: !Sub "arn:aws:iam::${GatewayAccountId}:root" }
  Action: sts:AssumeRole
  Condition:
    StringEquals:
      sts:ExternalId: !Ref ExternalId
      "aws:PrincipalArn": !Ref GatewayRolePrincipal
      "aws:RequestTag/adp:user_id": !Ref UserSessionTag
- Effect: Allow
  Principal: { AWS: !Sub "arn:aws:iam::${GatewayAccountId}:root" }
  Action: sts:TagSession
  Condition:
    StringEquals:
      "aws:PrincipalArn": !Ref GatewayRolePrincipal
      "aws:RequestTag/adp:user_id": !Ref UserSessionTag
```

Permissions attached: `arn:aws:iam::aws:policy/ReadOnlyAccess` only (`:56-57`). `TagSession` is a separate statement because `sts:ExternalId` is not a valid condition key for it (`:36-37`). The account-root principal narrowed by `aws:PrincipalArn` is deliberate so the trust survives gateway-role recreation (`:27-33`).

5. **`validate_customer_role`** (`shared/aws_role_trust.py:36-84`) **makes no AWS call at all** — despite the module name it is an ARN-shape check plus a platform-account denylist plus a reserved-prefix check, with four named outcomes: `platform_identity_unavailable` (503), `invalid_role_arn`, `platform_account_not_allowed`, `reserved_role_name` (all 422), each audited as `aws_connection_trust_rejected` (`aws_connect_routes.py:708-728`).
6. **Real verification** is behavioural, in `POST /auth/credentials/aws/verify` (`aws_connect_routes.py:337-501`): publish a fail-closed generation *before* any provider I/O (`:382-389`), pin the exact Secrets Manager version, perform a real `sts:AssumeRole` with external id + session tags for 900 s, assert the returned identity (`require_assumed_identity`), then run a **negative control** — `require_external_id_enforcement` (`sts_assume_service.py:176-189`) replays the identical assume with a random external id *and* with none and demands `AccessDenied` for both — then commit `scopes["status"]="verified"` plus `aws_verified_at / aws_verified_version_id / aws_verified_binding`.
7. **The verdict is version-bound, not time-bound.** `verified_connection_evidence` (`auth/aws_connection_authority.py:60-80`) requires the stored `aws_verified_binding` to equal a recomputed `connection_binding` hash over every mutable authority field, and ~40 consumer sites re-check the evidence tuple **and** the live Secrets Manager version id before and after every effect. There is no TTL and no scheduled re-probe; `fresh=True` re-verification is CLI-only (`cli/adp-aws.py:170-182`), so the web UI will keep displaying `verified` for a role an administrator deleted last week.
8. **Operator gate**: verification cannot succeed until an operator adds the exact role ARN to `gateway_customer_role_arns` and applies Terraform (F6). That is why the form carries "Ask your platform administrator to approve the role ARN" (`ConnectAwsForm.tsx:329`) — but the failure arrives as the generic `trust_verification_failed`, and the specific-cause map `_sts_error_to_reason` (`aws_connect_routes.py:801-810`) is dead code.

---

## Q3 — What scopes an EKS agent's AWS access

**Per authenticated run, resolving to the run's authorized human — not per product and not per project.**

- `resolve_broker_binding` (`internal/credential_binding.py:52`) consumes state already established by middleware; a body `user_id` is an assertion only. `resolve_credential_binding` (`:98`) refuses unless a `verified_binding` exists, came `from_registry`, and its `invocation_id` matches — `credential_binding_failed` (403) — and refuses on any drift — `credential_authorization_drift` (403).
- That verified binding is written by `verify_broker_worker` (`agentauth/broker_identity.py:38-166`), which authenticates the pod (IRSA), re-reads the **exact** `webhook-events` row with `ConsistentRead=True` projecting only `authorized_user_id`, and requires `body.user_id == authorized_user_id == grant.authority.human_id` and `caller.tenant_id == grant.authority.org_id` (`:136-150`). Its docstring is explicit: *"The broker's invocation_id lookup alone is not authentication: workers share IRSA."*
- `verify_selected_user_credential` (`:169-215`) then binds the endpoint's **actual selection**: personal-vault rows require `agent_consent is True` (403 `not_consented`), a tools authority must list the credential id and match org and user, and on revalidation the consent column is re-selected from the database rather than the ORM snapshot.
- Credential *selection* walks the four-rung scope chain user → team → org → domain_app (`shared/services/credential_resolver.py:49`). **This is the one place a shared (team/org) AWS role is already reachable**, and it is reachable by the EKS path only.
- **Session tagging is audit metadata server-side, but authorization in the customer account** — only because the v1 template conditions on `aws:RequestTag/adp:user_id` (F5). The gateway itself never reads the tags back. Tags sent: `adp:user_id`, `adp:agent_id`, `adp:task_id`, `adp:persona` (`sts_assume_service.py:107-112`). `DurationSeconds` is hard-capped at 900 (`:117`).

---

## Q4 — What the desktop path refuses today, and why it is unreliable

Two desktop surfaces exist.

**Dev Box** — `POST /crew/aws-credentials` (`crew/host_aws.py:84`), `operation: list|assume`.
**Laptop / native app** — `POST /auth/native-credentials/requests/{id}/issue` with `selection.operation == "assume_role"` (`auth/native_credential_service.py:272`), default-off behind `ADP_NATIVE_CREDENTIALS_ENABLED` (`auth/native_credential_authority.py:79-90`), one-shot with a permanent no-reissue fence (`native_credential_service.py:283-285`) and an RSA-encrypted envelope.

Both restrict selection to **directly, personally owned** connections:

```python
# crew/host_aws.py:60-68
UserCredential.org_id == owner.tenant_id,
UserCredential.user_id == owner.user_id,
UserCredential.team_id.is_(None),
UserCredential.domain_app_id.is_(None),
```
```python
# auth/native_credential_authority.py:306-312
UserCredential.user_id == user.id,
UserCredential.team_id.is_(None),
UserCredential.domain_app_id.is_(None),
```

This is documented as intentional: *"Only connections mapped directly to the owner are considered. Team and organization credentials do not become Dev Box credentials through this path"* (`modules/user-services/dev-box/README.md:16-18`).

### Concrete failure modes

| Failure | Refusal today | Clear or opaque |
|---|---|---|
| User never added a connection | `aws_not_connected` (404) — or an empty `connections: []` from `list` | **Opaque on `list`.** An empty array does not distinguish "no connection" from "connection present but unusable". |
| Connection exists but unverified / never verified / secret rotated / metadata edited / reserved id / inactive | `connection_not_verified` (409) *"The AWS connection changed. Verify it again."* — **all six causes collapse to this one string** (`aws_connection_authority.py:19`, `:60-80`) | **Opaque.** The user cannot tell which of six things to fix. |
| …and on the `list` operation | silently dropped: `except HTTPException: continue` (`crew/host_aws.py:106-109`) | **Opaque — the worst case.** The connection disappears from the list, then `assume` reports `aws_not_connected`. |
| Owner's tenant membership revoked / inactive / shadow user | `aws_owner_membership_required` (403) (`crew/host_aws.py:56`) | Clear. |
| Agent consent off | `aws_consent_required` (403) (`:78`) | Clear. |
| Bootstrap-tier connection | `aws_bootstrap_connection_requires_explicit_workflow` (403) (`:80`) | Clear. |
| Several connections, none selected | `aws_select_connection` (409) / `aws_invalid_selection` (400) (`:98-120`) | Clear. |
| Role trust broken in AWS (role deleted, trust edited, ARN not on the operator allowlist) | `sts_assume_failed` (502) *"AWS role trust verification failed."* (`assume_role_routes.py:383-390`) | **Opaque.** Role-deleted, trust-rejected and operator-not-approved are indistinguishable; `_sts_error_to_reason` is dead code. |
| Lease fenced / box re-provisioned / generation bumped | `lease_fenced` (409) or `aws_host_identity_changed` (403) (`host_tools.py:102`, `host_aws.py:132`) | Clear, once reached. |
| Host run provisioning or not active | plain `HTTPException(403, "Host run is not authorized")` — **a bare string with no error code**; the provisioning case is only a server-side log line (`proxy/routes.py:221-237`, referencing #9455) | **Opaque.** Named in the code comment as a past silent outage. |
| Model token expired (60 s) | `crew_model_credential_denied` (401) (`model_token.py:66`) | Clear. |
| Credentials expired at issuance | `aws_session_expired` (502) (`host_aws.py:158`) | Clear. |
| Laptop session expired | `native_session_expired` (401) (`native_credential_authority.py:105`) | Clear. |

### Why it is unreliable, stated plainly

Reliability does not fail because the transport is weak — the Dev Box proof is strong (Q5). It fails for three structural reasons:

1. **Wrong authority source.** A Product's AWS access depends on *which human happened to run the CloudFormation stack*. Nothing about Product membership grants anything.
2. **The role is person-pinned in AWS.** Even if the credential row were shared, `aws:RequestTag/adp:user_id` makes every other member's assume an `AccessDenied` in the customer account (F5, and the v2 template says so explicitly at `aws_role_v2.yaml:69-81`).
3. **Refusals are not a vocabulary.** Four surfaces, four vocabularies, six causes behind one message, two bare-string 403s, and a `list` path that converts every refusal into absence.

---

## Q5 — The desktop equivalent of internal-API-key / IRSA trust

**There is one, and for the Dev Box it is genuinely strong. The laptop's is weaker and is compensated with an interactive approval. Neither is the owner session.**

| Caller | Proof | Verifier | Lifetime |
|---|---|---|---|
| EKS worker | SigV4 from IRSA + `X-Adp-Edge-Provenance` matching `settings.apigw_provenance_secret` under `compare_digest`; ARN → DynamoDB agent registry; `scope ∈ {internal, platform}`; then per-run broker binding | `internal/auth_deps.py:34-131`; `auth/middleware.py:352-418`; `agentauth/broker_identity.py:38` | request-scoped |
| Dev Box → `/crew/*` | SigV4 from the **EC2 instance role**, edge-vouched; assumed-role session name must equal the instance id, the parsed role ARN must equal the run row's recorded `host_role_arn`, run must be `kind=crew`, `target_kind=ec2-instance`, `status=active`, human-rooted, and the live lease's `host_run_id` / `host_instance_ref` must match | `auth/caller_provenance.py:64-103`; `proxy/routes.py:202-250`; `crew/host_tools.py:82-107` | request-scoped |
| Dev Box per-run model credential | HMAC-SHA256 over `{v,tenant,owner,run,box,instance,generation,fingerprint,nbf,exp}` with domain separator `adp-crew-host-model-v1:`, re-resolving the live run and rejecting a stale lease generation | `crew/model_token.py:64-114` | **60 s** (`:15`) |
| Laptop | Cognito access token (RS256) on a dedicated CLI app client, obtained by a device-authorization flow brokered by the gateway | `auth/cli_login.py:1-31`; validated `auth/dependencies.py:298-307` | access 3600 s; refresh ~24 h rotating |
| Laptop AWS issuance additionally | browser approval on a **different** Cognito client id, a challenge/proof exchange, an RSA-encrypted envelope, and a permanent no-reissue fence | `auth/native_credential_service.py:272-340`; `auth/native_credential_authority.py:59-91` | one-shot, 900 s |
| ~~any caller with `X-Internal-Api-Key`~~ | **never accepted** (F7) | `internal/auth_deps.py:3-4`, `:131` | n/a |

**The owner session cannot carry AWS authority, and must not be made to.** It is minted at `POST /crew/orchestration/owner-session` (`crew/orchestration_read_routes.py:79-157`) on exactly the Dev Box proof above, lasts **60 minutes** (`:64`), and carries `delegation = f"dev-box:{box}:{run}"` (`:126`). Its own module says so: *"delegation is attribution, not permission: it is carried into the context so request logs and audit rows name the run acting for the owner, and nothing consults it to decide access"* (`auth/owner_session.py:18-20`). Three disqualifying properties:

- **Unscoped.** Claims are `sub, org_id, team_id, department_id, account_type, is_admin, delegation, exp, iat, jti` (`auth/token_manager.py:88-104`) — no `product_id`, no `project_id`, no `credential_id`, no audience.
- **Coarsely revocable.** The `tokens` row does not store the delegation string, so there is no "revoke just this box" primitive; you revoke the user's whole gateway-JWT family (`auth/token_manager.py:220-277`). Fencing the host run stops new mints but not an already-minted 60-minute session.
- **Already full owner authority on public routes**, including live-re-decided platform-admin standing. Adding AWS vending to it would hand 60 minutes of unscoped, un-fenced, product-blind AWS authority to anything that can read the box's token cache at `~/.adp/crew-owner-session.json`.

The Dev Box AWS route is correctly gated on the 60-second model token instead (`crew/host_aws.py:95-97`), and reachability is additionally constrained by the guest IAM route allowlist (`modules/user-services/dev-box/runtime.py:200-231`) — **any new host-run route needs an explicit grant there**, or it returns a 403 from API Gateway before the gateway ever sees it.

---

## Decision 1 — Reuse the existing product→account edge. Add no association table.

The authoritative source is `product_source_bindings` where `kind='environment' AND provider='aws' AND unlinked_at IS NULL`, reached from the Product via the current `product_project_bindings` row. It is already verified behaviourally, already version-bound to the credential, already carries status and generation, and already has an admin UI and an internal read route (`internal/l5_product_routes.py:133`).

Rejected alternatives: `organizations.aws_accounts` (F10); a new `product_aws_accounts` table (duplicates a verified edge and creates a second answer to one question — the failure mode design note 4692 names at `bedrock_routing.py:180-193`); a `product_id` column on `user_credentials` (F3, and it would silently change the meaning of the four-rung resolver for every existing consumer).

## Decision 2 — Authority is a Product AWS environment grant, modelled on `CredentialServiceDelegation`, checked on both sides

Introduce one grant record whose shape follows `credential_service_delegations` (`vault.py:404-433`) and whose consumption follows `service_product_scope` (`shared/identity/product_scope.py:92-164`). The preferred implementation is to **extend the existing table with a `principal_kind`** rather than add a parallel one, because `service_product_scope` already performs exactly the re-derivation required: it reloads the grant, refuses if `revoked_at` is set or `expires_at` has passed, re-checks the referenced credential's org and expiry, re-derives the *granting human's* current Product membership through `product_member` + `owner_scope`, and re-applies `_visible_credential_filter` — all on every call, never from a cached claim.

Principal vocabulary to add alongside the existing L5 `service_id` values: `desktop:dev-box`, `desktop:native`, `agent:eks`.

**Both sides are checked at every issuance.** This is the core of the security model and the part that must not be simplified:

- **Grantor side** — the connection owner (and only the owner) may grant their verified environment to a Product. At issuance the gateway re-derives that the grant is live (`revoked_at IS NULL`, `expires_at > now`), that the owner is *still* a current member of that Product's team, and that the credential's verification evidence and Secrets Manager version are unchanged. If the owner leaves the Product, the grant stops working. This mirrors `product_scope.py:130-132` exactly.
- **Caller side** — the human the credentials are issued *for* must be a current member of the Product's team, via the same predicate the rest of the platform uses: `TeamMembership` on `Product.team_id`, gated on live workspace membership, with teamless and archived Products granting nothing (`shared/identity/product_scope.py:32-52`; `gitlab/homes.py:33-60`). The caller's requested tier must be within both the grant's ceiling and the caller's role ladder (Decision 3).

**Why not simply share the credential row at team scope?** Because (a) the v1 role would `AccessDenied` for every non-owner anyway (F5), (b) a team-scoped row becomes reachable through the four-rung `CredentialResolver` chain for *every* service and label, which is a silent widening far beyond one Product, and (c) nothing would record *which Product* the sharing was for, so revocation would be all-or-nothing. A grant is per (product, project, environment, principal kind), expiring, revocable, and auditable.

## Decision 3 — Product role → AWS permission, consistent with the GitLab ladder

GitLab already maps Product team roles to access levels in `gitlab/homes.py:33-60`, gated on live team membership *and* workspace membership, with archived or retired Products yielding no members at all (`:35`):

```python
access = {"viewer": 20, "reporter": 20, "member": 30, "maintainer": 40, "owner": 40, "lead": 40}.get(role, 20)
```

AWS uses the same ladder and the same gates, expressed as an **STS session policy tier**, because ADP cannot edit the customer's IAM:

| Product team role | Tier | Session policy |
|---|---|---|
| `viewer`, `reporter` | `observe` | `Deny NotAction` outside read verbs — the narrowest form, following the existing precedent at `products/aws_environment_verification.py:60-66` which denies everything but `sts:GetCallerIdentity` |
| `member` | `operate` | read verbs plus the operate actions declared on the grant |
| `maintainer`, `owner`, `lead` | `administer` | no additional narrowing beyond the role's own attached policy |
| unknown / absent | — | refused, not defaulted |

Three properties make this safe:

1. **A session policy can only narrow.** The customer's IAM role remains the hard ceiling in every tier; `administer` is not an escalation, it is the absence of extra narrowing. The default template attaches only `ReadOnlyAccess` (`aws_role_v1.yaml:56-57`), so a Product gets write access only if its own AWS administrator deliberately attached it.
2. **No new STS plumbing.** `session_policy` already threads `assume_bound_role` → `kwargs["Policy"]` (`assume_role_routes.py:327`, `:354`; `sts_assume_service.py:119-120`), and when a session policy is present the duration is already forced to 900 s (`assume_role_routes.py:301`).
3. **The grant carries a ceiling.** A grantor may cap the tier below what the role ladder would allow; the effective tier is `min(ladder_tier, grant_ceiling)`.

## Decision 4 — One broker, three authenticated callers; the differences are justified

The new surface is a *caller* of `assume_bound_role`, not a second broker. Each caller keeps its existing proof and adds the product selection.

| Caller | Proof (unchanged) | Principal credentials are issued for | Why this caller differs |
|---|---|---|---|
| EKS agent run | IRSA SigV4 + edge provenance + agent registry + per-run `authorized_user_id` from `webhook-events` | the run's authorized human | No human is present at request time, so authority must have been established at dispatch. The run binding already guarantees it. |
| Dev Box | instance-role SigV4 + active host run + lease generation + 60 s model token | the lease owner | A server-provisioned host whose generation the gateway controls, so **lease fencing substitutes for interactive approval**. Re-check the lease generation mid-flight, as `crew/host_aws.py:125-136` already does. |
| Laptop / native | Cognito CLI-client token + browser approval on a second client id + challenge proof + one-shot envelope | the signed-in human | The weakest machine identity of the three — an unmanaged host with a 1-hour bearer token — so it **keeps the interactive approval and the no-reissue fence**. Remains default-off. |

Non-differences, enforced identically for all three: 900-second hard cap; `verified_connection_evidence` plus live Secrets Manager version equality re-checked before *and* after the STS call; membership and grant re-derived per issuance; audit row on success *and* on refusal; `Cache-Control: no-store`; role ARN never returned to the caller (`assume_role_routes.py:423`).

## Decision 5 — A new product-pinned role template. Never a widening of v1.

Ship `aws_role_product_v1.yaml` alongside the existing three. It keeps the account-root principal narrowed by `aws:PrincipalArn`, keeps `sts:ExternalId`, keeps a separate `TagSession` statement, keeps `ReadOnlyAccess` as the default, and replaces the person pin with a Product pin:

```yaml
Condition:
  StringEquals:
    sts:ExternalId: !Ref ExternalId
    "aws:PrincipalArn": !Ref GatewayRolePrincipal
    "aws:RequestTag/adp:product_id": !Ref ProductId        # was adp:user_id
```

Consequences to accept deliberately:

- `sts_assume_service.py:107-112` gains `adp:product_id` (and `adp:principal_kind`) session tags. For a product role these are **authorization-relevant**, not just audit metadata — the same relationship v1 has with `adp:user_id`. `adp:user_id` stays on the session so the customer's CloudTrail still attributes the action to a specific human.
- A v1-provisioned environment stays owner-only **forever** and must say so: `product_aws_connection_owner_pinned`. The alternative — editing v1 — would retroactively unpin every existing personal connection from its owner across every customer account, on the next stack update. That is the single most dangerous change available here and it is out of scope permanently.
- The operator allowlist `gateway_customer_role_arns` is unchanged: still exact ARNs, still no wildcards, still refusing platform-account roles (`platform/infra/variables.tf:266-274`, `platform/infra/modules/eks/main.tf:604-631`).

## Decision 6 — Credential lifetime and refresh

| Event | Behaviour |
|---|---|
| Normal use | 900 s maximum, enforced twice (`sts_assume_service.py:117`, `sts_client.py:188`). Never raised. |
| Dev Box steady state | `credential_process` re-invokes near expiry; **every invocation is a full re-authorization** — instance identity, lease generation, membership, grant, verified version. Nothing is cached server-side and nothing is written to `~/.aws/credentials` (`modules/user-services/dev-box/README.md:40-44`). |
| Box restart | New host run and lease generation; the next issuance re-authorizes. Previously issued sessions die with their own ≤15 minutes. |
| Box replacement / re-provision | New instance id and generation → `aws_host_identity_changed`. **The grant survives the box**, which is the substantive improvement over today, where access was tied to one human's personal connection on one machine. |
| Membership revoked | The *next* issuance is refused (`product_aws_not_a_member`). A session already issued remains valid until AWS expiry. State this as a bound — ≤15 minutes — rather than claiming immediate revocation; the #9189 design draws the same distinction between confirmed revocation and pending cleanup. |
| Grant revoked by the owner | Identical: next issuance refused, residual ≤15 minutes. |
| Connection re-verified / secret rotated | The version-binding check fails first, so issuance refuses with the specific sub-reason rather than handing out a session against unverified material. |
| Laptop logout / session expiry | `native_session_expired`; the one-shot request cannot be reissued by design. |
| Owner-session expiry (60 min) | Irrelevant to AWS — the owner session is not an AWS authority (Decision "must not", item 2). |

No long-lived secret ever lands on a desktop: no IAM user keys, no refreshable AWS material, no `~/.aws/credentials` writes, and on the laptop path not even a reissuable request.

## Decision 7 — Every refusal is a named, user-visible class

One vocabulary, returned by the new surface for all three callers, every member carrying a `next_action` string. `list` **must** return unavailable environments *with their reason* rather than omitting them — reversing `crew/host_aws.py:106-109`, which is the single line that most directly produces the owner's experience.

| Code | Meaning |
|---|---|
| `product_aws_no_environment` | the Product has no `kind=environment, provider=aws` binding |
| `product_aws_product_archived` | Product archived or `lifecycle_status='retired'` (matches `gitlab/homes.py:35`) |
| `product_aws_product_teamless` | `Product.team_id IS NULL` — administrator-only, grants nothing |
| `product_aws_not_a_member` | caller holds no current `TeamMembership` on the Product's team |
| `product_aws_tier_denied` | caller's role ladder or the grant ceiling excludes the requested tier |
| `product_aws_grant_absent` | an environment exists but has not been granted to the Product |
| `product_aws_grant_revoked` / `product_aws_grant_expired` | grant lifecycle |
| `product_aws_grantor_left_product` | the granting owner is no longer a member |
| `product_aws_connection_owner_pinned` | v1 role, person-pinned; cannot serve another member (Decision 5) |
| `product_aws_connection_unverified` | **with a required sub-reason**: `never_verified`, `secret_rotated`, `metadata_changed`, `connection_expired`, `reserved_credential` — splitting the six causes that `connection_conflict()` collapses today |
| `product_aws_platform_not_approved` | role ARN absent from `gateway_customer_role_arns`; today this is indistinguishable from a broken trust policy |
| `product_aws_role_trust_rejected` | AWS returned `AccessDenied` on a role that *is* approved |
| `product_aws_role_absent` | AWS returned `NoSuchEntity` — role deleted or never created |
| `product_aws_host_identity_changed` / `product_aws_host_run_inactive` / `product_aws_host_provisioning` | Dev Box fencing; the last two replace the bare-string 403s at `proxy/routes.py:221-237` |
| `product_aws_session_expired` | issued session already past expiry |
| `product_aws_consent_required` | owner has not consented the connection to agent use |

Two existing defects are in scope for this vocabulary because they are the same bug: revive `_sts_error_to_reason` (`aws_connect_routes.py:801-810`, currently dead) behind `product_aws_role_absent` / `product_aws_role_trust_rejected`, and give the two bare-string host 403s codes.

---

## What must NOT be done

1. **No baked-in or long-lived credentials on a desktop.** No IAM user access keys, no role with a long `MaxSessionDuration` handed to a host, no writing temporary credentials to `~/.aws/credentials`. The existing `credential_process` contract is correct and stays.
2. **No shared internal API key — or owner session — as the desktop's AWS authority.** The internal key is already never accepted (F7); re-admitting it for a desktop would be worse than it sounds, because the internal plane's contract is that the *caller* names the `user_id` in the request body. The whole point of #3142/#3175 was that a body `user_id` is a bearer parameter: the broker now derives the user from the authenticated run's `webhook-events` row and refuses drift (`credential_binding.py:98-120`). A desktop holding that key could name any user in its tenant. Desktop authority must be *derived* — instance identity plus lease, or Cognito plus interactive approval — never *asserted*. The same argument rules out the owner session, which is unscoped, product-blind and revocable only at the user's whole token family (Q5).
3. **No widening of `aws_role_v1.yaml`.** Removing `aws:RequestTag/adp:user_id` would retroactively unpin every existing personal connection in every customer account. New capability goes in a new template.
4. **No widening of the operator allowlist.** `gateway_customer_role_arns` stays exact-ARN, no wildcards; product roles are added to it the same way personal ones are.
5. **No team/org credential fallback for desktops.** Do not let the desktop callers into `CredentialResolver.resolve` and do not relax their `team_id IS NULL` filters. Product access must come from an explicit per-Product grant, not from a silent widening of the four-rung chain — otherwise one shared credential becomes reachable for every service, label and Product at once.
6. **No raising the 900-second cap, and no caching keyed on `role_arn`.** Issue #481's own impact analysis names cache-keying on `role_arn` as a catastrophic cross-user bug class.
7. **No `organizations.aws_accounts`.** It is shape-collided and its only consumer cannot succeed (F10).
8. **No weakening of the before-and-after re-validation.** The repeated `verified_connection_evidence(cred) != evidence or sm.current_version_id(...) != version` checks around every effect (`assume_role_routes.py:307`, `:394`, `:438`) exist to catch mid-operation revocation and must be preserved in the new caller.

---

## Migration and rollout

**Phase 0 — read-only diagnosability (no new credential issuance).** Add `GET /v1/products/{product_id}/aws-environments`, returning each environment with `account_id`, `region`, `status`, and an **availability verdict carrying a reason from the Decision 7 vocabulary**. Emit `adp:product_id` as a session tag wherever a product context already exists. Nothing new is authorized; the Product's AWS posture simply becomes explainable.

**Phase 1 — the grant.** `principal_kind` on the delegation record, the owner-facing consent surface ("grant this verified environment to Product X, ceiling `operate`"), audit events on grant and revoke. No delivery path consumes it yet.

**Phase 2 — delivery, Dev Box first.** The new broker caller, reading the grant and applying the tier session policy. Dev Box first because its machine identity is the strongest and the lease gives a clean fence; this also needs the guest IAM route grant (`modules/user-services/dev-box/runtime.py:200-231`). Then EKS. Then the laptop, behind the existing default-off flag.

**Phase 3 — the product role template.** `aws_role_product_v1.yaml`, the `adp:product_id` tag condition, the operator allowlist entry, and a migration note for Products currently bound to a v1 owner-pinned role. The two coexist indefinitely; v1 bindings keep saying `product_aws_connection_owner_pinned`.

**Phase 4 — retire the duplication.** Once a Product can hold its own environment, stop asking each member to connect the same account personally.

### Acceptance evidence

The repo's standard is that listing is not evidence; a real issuance and a real denial are. Each item names the artefact that proves it.

| ID | Action | Expected result | Evidence | Phase |
|---|---|---|---|---|
| AC-01 | A Product member who is **not** the connection owner requests credentials for the Product's AWS environment from a Dev Box | `aws sts get-caller-identity` returns the Product's account and `assumed-role/<product role>/…` | terminal transcript **plus** the customer-account CloudTrail `AssumeRole` event showing `adp:product_id` and `adp:user_id` equal to the caller | 2 |
| AC-02 | Remove that human from the Product's team, then request again | refused `product_aws_not_a_member`; a session issued *before* removal stops working within 15 minutes | both HTTP responses with timestamps, plus the two audit rows | 2 |
| AC-03 | A `viewer`-role member and a `maintainer`-role member each obtain a session for the same environment and attempt the same write call | viewer's call fails `AccessDenied` from the session policy; maintainer's succeeds | both CLI outputs, plus the two `AssumeRole` events showing the same role and different `Policy` | 2 |
| AC-04 | Connection owner revokes the grant | next issuance refused `product_aws_grant_revoked` | response plus audit row | 1–2 |
| AC-05 | A second member requests credentials for an environment still bound to a **v1** owner-pinned role | refused `product_aws_connection_owner_pinned`, and the v1 template file is byte-identical to its pre-change state | response plus `git diff --stat` on `aws_role_v1.yaml` showing no change | 3 |
| AC-06 | Enumerate every refusal path in the new surface | each returns a code from the Decision 7 list; a test asserts the list is exhaustive and that no path returns a bare string | test run output | 2 |
| AC-07 | Request against an approved-but-deleted role, and against a role absent from the operator allowlist | `product_aws_role_absent` and `product_aws_platform_not_approved` respectively — distinguishable, unlike today's single `trust_verification_failed` | both responses | 2 |
| AC-08 | Fence the host run mid-session, then refresh | refused `product_aws_host_identity_changed`; no second session issued | response plus audit row | 2 |

A merged PR is not live acceptance for any of these. AC-01 through AC-04 and AC-07 require a real AWS account and an operator-approved role ARN; AC-03 additionally requires two humans at different Product roles.

---

## Smallest first increment

**Phase 0's read API alone:** `GET /v1/products/{product_id}/aws-environments`, listing each environment with a named availability reason.

It issues no credentials, needs no grant model, no template and no Terraform change; it is reachable by all three callers because it is an ordinary product-scoped read; and it converts the owner's "no reliable way" into a per-environment statement a human can act on. It also forces the refusal vocabulary to exist *before* any issuance path depends on it, which is the ordering that keeps Decision 7 from being retrofitted. Its acceptance evidence is AC-01's inverse: a member who is not the connection owner sees the Product's environment with reason `product_aws_grant_absent` rather than seeing nothing at all.

---

## What could not be established

- **Whether any Product in any live environment currently holds an AWS environment binding.** That needs a database read, which was out of scope for a read-only repository investigation. If none does, Phase 0 will show every Product as `product_aws_no_environment`, which is still the correct and useful answer.
- **Whether the verified role in the owner's dev account actually carries the v1 trust policy.** Taken from the repository template as the source of truth; no AWS call was made to confirm a live trust document.
- **Whether `l5_service_configurations.settings["devops"]["accounts"]` should lift its one-account cap** (`devops_configuration.py:209`, `l5_devops_activation.py:49`). A Product can in principle bind several AWS environments through `product_source_bindings`, but L5 DevOps activation currently insists on exactly one. That is an L5 decision adjacent to, not inside, this design.
- **Whether the GitLab broker epic #9189 intends to absorb AWS.** #9198's architecture document lives at a pinned commit under `docs/design-notes/9189-gitlab-credential-broker/` that is not present on `main`; its issue body describes GitLab credentials only. This design deliberately adopts #9189's structure — one broker, three authenticated callers, authority derived from something the gateway verifies, no long-lived secret on a box or in a pod — without claiming to extend its scope.

---

## Commands run during this investigation

Repository reads only (`git`, `grep`, `sed`) against a scratch clone, plus `gh issue view 9189 9198 481`. **No AWS API call, no `kubectl`, no SSM, no Dev Box interaction, and `verify-dev-box.py` was not run.**
