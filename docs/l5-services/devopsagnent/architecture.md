# Product DevOps Agent architecture

Status: implementation proposal, prepared 2026-10-26. This is the common design
for the DevOps implementation backlog, not a claim of deployed functionality or
approved live access. DA01 publishes the reviewed contract revision before
dependent implementations freeze interfaces. Normal repository review supplies
design approval; filing an issue does not do so.

This extends the [shared L5 architecture](../architecture.md) and
[versioned contracts](../contracts/v1/README.md). The [configuration manual](configuration/README.md)
and [Profile mapping](configuration/product-profile-mapping.md) remain the setup
and input references. Runtime code belongs in `modules/L5-services/`; all related
documentation belongs in `docs/l5-services/`. New paths and commands below are
proposed deliverables, not existing interfaces.

## Outcome and committed scope

A Product team configures DevOps from its existing Profile, obtains a scoped
native Agent Space and UI access, investigates an incident using its actual code
and telemetry, and reuses verified results through Product Context. The committed
capabilities are investigation, release readiness, release verification and
recurring prevention. AWS/GitHub/CloudWatch are the initial integrations.
Additional telemetry, ticketing and private-tool connectors have explicit
extension points; their implementation is outside this first epic.

Persistent spaces, associations, instructions, skills and provider learning have
a lifecycle independent of any investigation. ADP Lambdas perform bounded setup,
submit, observe and synchronization actions; AWS hosts the managed agents and
their work. No long-running Lambda, new workflow engine or duplicate Profile,
identity, credential, billing or Context service is introduced. Autonomous
production remediation and unrestricted custom-agent execution are outside scope.

## Evidence and remaining qualification

| Evidence | Established | Still required / owner |
|---|---|---|
| [Shared SA01 PR #8803](https://github.com/aws-e/adp/pull/8803) | Versioned L5 contracts merged | DevOps extensions and catalog mapping: DA01 |
| [SA02 PR #8808](https://github.com/aws-e/adp/pull/8808) | Delegated Product/source implementation under review | Compatible merged API and work authorization: shared SA02/SA06 and DA03 |
| [SSO POC #8817](https://github.com/aws-e/adp/pull/8817) | One GitHub-backed ADP session reached native UI through scoped IAM federation; custom OIDC provider `ADP` was rejected | Production policy, two real users, refresh/revocation and console-route stability: DA08 |
| [S3 context #7973](https://github.com/aws-e/adp/issues/7973) | Live source reads and refreshed marker observed | Indexing, complete citations and topology quality: DA06/DA07/DA19 |
| [Release readiness #8012](https://github.com/aws-e/adp/issues/8012) | Reusable driver and offline tests | Native task permission denied; no real result: DA11 |
| [Release testing #8017](https://github.com/aws-e/adp/issues/8017) | Reusable driver and offline tests | Isolated fixture and deployment identity absent; no native job: DA12/DA19 |

An empty space, successful login, green schema check or uploaded archive is not
operational readiness. A blocked committed capability keeps its live acceptance
incomplete. Do not relabel unsupported capability output as success.

## Ownership and topology

```mermaid
flowchart LR
  Clients[Product UI / installed CLI / authenticated MCP] --> API[Shared L5 API: DevOps capability]
  API --> Profile[Product Profile and source APIs]
  API --> State[(L5 configuration, bindings, operations and outbox)]
  State --> Queue[SQS: immediate dispatch and durable recovery]
  Queue --> Workers[Bounded L5 workers: DevOps adapter]
  Workers --> Broker[Existing connection and credential broker]
  Broker --> AWS[AWS DevOps Agent and selected resource accounts]
  AWS --> Events[Native events and scheduled readback]
  Events --> Workers
  Workers --> Results[L5 results and publication records]
  Results --> Context[Product Context contribution API]
  Clients --> Launch[Product-authorized native UI launch]
  Launch --> AWS
```

| Owner | Data and responsibility |
|---|---|
| Product/Profile | Product/Project identity, people, purpose, source selections, environment labels, policy references and immutable revisions |
| Existing connections/broker | Credentials, selected-role sessions, current source rights and delegated use |
| Shared L5 core | Configuration versions, persistent bindings, setup operations, runs/attempts, outbox, results, artifacts and publication retries |
| DevOps adapter | Provider request mapping; account/space/association/asset IDs; readiness observations; native event and result translation |
| AWS DevOps Agent | Managed execution, topology, investigation data, native memories/skills and native sessions |
| Product Context | Scoped contributions, provenance, freshness, invalidation and later authorized retrieval |

Keep the shared identity `(tenant_id, product_id, project_id, service_id)` with
`service_id=devops`. One current configuration may have multiple explicit bindings,
each selecting an account, Region and native space. Every operation selects a
binding. A binding may include multiple explicitly selected workload environments
within that Product/Project. Never choose the first account or space implicitly.
Do not bind the same native space to different Product/Project scopes; shared
provider context cannot be isolated by hiding an ADP navigation link.

## Configuration and API contract

Use the shared configuration, options, binding-operation, run, result, artifact
and publication operation IDs in `../contracts/v1/operations.tsv`. DA01 extends
the versioned schemas and generated API/CLI/MCP mapping; consumers do not invent
parallel `devops` CRUD routes. DA08 adds a narrowly scoped browser-launch operation
under the same service/binding boundary, without exposing session URLs through
MCP or ordinary logs. DA13 adds typed prevention policy/status controls where the
shared trigger representation cannot express native managed schedules.

The DevOps configuration contains:

- `profile_ref`, inherited values, typed explicit overrides and selected source
  references; Profile revision plus binding generation establish provenance.
- `binding_id`, `hosting_connection_ref`, `region`, `space_mode` (`create` or
  `adopt`), and explicit `existing_space_id` for adoption; native IDs are verified.
- `accounts[]` with monitor/source purpose, resource role and selected environment
  refs; EKS cluster/namespace and resource/Region boundaries where applicable.
- `integrations[]` with kind, connection ref, selected repositories/workflows or
  telemetry resources, access mode, event support and native association identity.
- `access_policy_ref`, permitted native actions, and configured authentication
  mode; secrets remain credential references.
- `knowledge_policy` with source revisions, visibility, publication selection,
  instruction/skill scope and refresh behavior.
- `capabilities`, typed `trigger_policies`, `prevention_policy`, result retention,
  monitoring and existing execution/budget-policy references.

DA01 freezes exact wire names and discriminated request/response schemas before
implementation. Unknown fields or unsupported modes fail validation; secrets
are never returned. Save/refresh use ETags and the shared conditional-write
contract. Creation is idempotent; changed payload with a reused key conflicts.
Use shared error meanings: non-enumerating scope denial, conflict/stale revision,
expired pinned input, validation failure and temporarily unavailable dependency.

Saving configuration does not activate AWS resources or paid work. Authorized
setup/enable operations do. Defaults keep automatic review, verification,
prevention and inbound incident triggers disabled. AWS defaults must be read and
reconciled before a space is declared ready; an empty custom-trigger list does
not prove that weekly prevention is paused.

Profile refresh proposes changes, preserves overrides and never widens authority
or enables automation. DA02 normalizes legacy `basic.environments` into the typed
`advanced.environments` path with provenance and conflict handling; until then,
use the authorized source-binding API. An AWS connection with
`permission_tier: unknown` is a candidate, not verified DevOps/EKS access.

Readiness is per capability, with `ready`, `needs_input`, `verifying`, `blocked`
and `degraded` observations, reason codes, checked revisions and freshness. Show
human-access, resource, source, telemetry, knowledge and trigger readiness
separately. Expired verification, revoked access and changed scope invalidate
affected capabilities without inventing readiness for others.

## Persistent setup and recovery

Use shared `Binding` and `BindingOperation` state, plus additive DevOps-owned
association/asset observations where necessary. DA03 owns schema integration;
other stories extend through reviewed migrations without allocating revision
numbers in advance. DA04 is the sole owner of create/adopt/update/suspend/resume/
unlink/retire behavior and coordination with provider-side changes.

Persist intent and correlation before calling AWS. Record account/Region/native
IDs and ownership receipts after readback. On uncertain create/associate outcome,
reconcile the original operation; never blindly issue another create. Recovery
survives acknowledgement, reporting failure and worker loss via the shared outbox
and repair worker. Serialize conflicting setup for one binding.

Resource roles for AWS DevOps, ADP setup roles and native UI operator roles have
different purposes. Verify actual trust, selected resources and current delegated
authority independently. Provider registrations may be shared at account level;
linking one must not mutate or delete another Product's configuration. Adoption
does not establish creation ownership. Retirement stops owned automation, drains
or records ongoing work, invalidates contributions, and removes only resources
covered by verified ownership and the accepted cleanup policy. Preserve adopted
spaces and external credentials by default.

## Human access

DA08 productionizes the demonstrated IAM federation route behind a current
Product/DevOps access check. Launch from the normal authenticated Product tab;
use a top-level browser transition and the existing ADP sign-in handoff. Do not
build another identity provider or assume arbitrary OIDC issuers are supported.

Persist stable per-person provider attribution and explicit action policy. Test
two real users, cross-Product denial, repeat sessions, expiry, logout and membership
removal. Measure native session revocation latency; blocking a new launch does
not revoke an existing AWS session. The observed console deep link needs a
versioned compatibility probe and operational failure state. If its support or
required identity isolation cannot be qualified, DA08 records a concrete blocker
and a reviewed supported alternative before native access is enabled; unrelated
backend work continues. An authenticated empty UI shell is insufficient.

## Operations, monitoring and result semantics

DA09 uses shared admission, idempotency, immutable input snapshots and immediate
post-commit SQS dispatch for manual and event-driven investigations. Events carry
the verified tenant/Product/binding, source-event identity, capability and pinned
configuration. Deduplicate retries and reject forged or stale bindings before
any provider effect. Retain the distinction between one recurring policy and its
individual executions.

DA10 maps provider events and readback into shared run/attempt/result records.
Use documented EventBridge investigation/mitigation lifecycle events where
available. Custom work and prevention need separately qualified readback; do not
claim that those events cover every native agent. Schedule bounded reconciliation
with persisted `next_check_at`, freshness and deadlines; choose cadence from the
qualified provider contract, not Security's ten-minute default. Separate provider
failure from monitoring failure or suspected lack of progress. A missing event
or local timeout cannot establish native terminal failure or cancellation.

Native-UI/provider-started work is imported with `origin=native`, stable provider
IDs and truthful attribution/usage, without fabricating an ADP admission receipt.
ADP hard admission limits apply only to work passing through its admission path.
When a policy requires strict pre-admission, do not enable native actions that
bypass it. Never describe cost observation or an application UI checkbox as an
AWS hard spend cap. Recovery preserves prior spend and attempt history.

DA11 release-readiness results must identify the exact change and independently
check claims against its diff. DA12 verification must identify the actual deployed
revision, isolated non-admin test fixture and individual scenario outcomes.
DA13 manages prevention separately from inbound event rules, with explicit
enable/pause/resume state, observed schedule, deduplication and missed-run policy.
Native mitigations may be observed; executing remediation remains outside scope.

## Knowledge and reusable results

DA07 resolves entitled Profile documents/runbooks and publishes versioned native
instructions/skills or qualified source context. Record source hash, native asset
version, scope and activation state. Native learned assets are provider-owned;
refresh must not overwrite unrelated or learned content. S3 access alone does
not establish indexing or useful retrieval. Test source-grounded responses and
a changed source marker against independent content.

DA14 publishes selected results/topology/learned assets to the existing Context
contribution contract. Preserve source/run/native IDs, versions, confidence,
visibility and freshness. Missing topology export is explicit unavailable data,
not a synthesized provider result. Publication failure retries publication only;
it never reruns a paid investigation. Revocation and stale sources invalidate
authorized reuse. Provider learning does not silently edit Profile facts. Live
acceptance requires a later authorized operation to retrieve a relevant cited
contribution and reject an unrelated or revoked contribution.

## Delivery, verification and file ownership

The [backlog](backlog.md) and [delivery plan](delivery-plan.json) map every story,
dependency and advisory file group. All paths are suggestions for human review;
unlisted files or a missing file list never fail a node. Story acceptance, current
source contracts and normal repository boundaries remain authoritative.

Reuse SA01 contracts, SA02 Product/broker delegation, SA03 configuration/handoff,
SA05/SA06 durable execution, SA10 results, SA11 Context publication, SA12/SA13/SA14
host clients and SA15 packaging. These are specific integration dependencies,
not a requirement to wait for the entire Security epic. DA01/DA03 own shared schema
merges, DA02 owns Profile normalization, DA18 owns release and migration assembly.
DevOps workers must not read Profile SQL or depend on Security SDK imports.

Code waves use reviewed merges, contract tests and relevant host CI. Existing
gateway/frontend automatic deployment may continue; no code wave waits for a
fresh L5 deployment. DA18 extends the shared release workflow and Terraform for
DevOps. DA19 constructs its live harness before the final release operation,
then retains ownership through one grouped release, qualification, repair and
cleanup. Necessary corrective releases remain possible; no arbitrary deployment
count can substitute for fixing a failed runtime.

The eventual delivery flow uses existing machine evaluations and one initial
execution authorization, with no recurring human approval nodes. This planning
bundle neither registers nor activates that flow. DA19's build and live phases
are ordered parts of one story; live qualification is not a prerequisite for
merging the code that enables it. No budget or live grant is inherited from the
Security flow or historical spikes. Resolve targets and isolated fixtures through
authorized Product APIs and private configuration. Bind any required two-user
access and execution limits at the initial flow authorization; fixture preparation
is owned delivery work, not a recurring human approval checkpoint.

Offline scenarios use isolated tenants/Products, fixed clocks, pinned external
fixtures and fault injection with independent API/DB/queue assertions. Live
scenarios use the accepted private fixture manifest with target/source/runtime
revisions, per-capability cost/time/request bounds, actual provider readback,
every retry and cleanup receipts. Bounded polling checks observed state; fixed
sleeps are not correctness assertions. Unknown, blocked or skipped required
checks remain incomplete. DA19 must reject stale, fabricated, wrong-source and
cleanup-failed evidence before epic closure.
