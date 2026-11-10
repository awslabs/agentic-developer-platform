## The problem in plain terms

The optional connector needs reproducible installation, identity wiring and database isolation before the live POC can use it.

**The fix in one line:** Complete the existing module's installation handoff and independently check the five original S02 behaviors.

## Description

Native [#9726](https://github.com/aws-e/adp/issues/9726), successor work for #9437 under [#8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer; the requesting Codex coordinator integrates and reviews. Completion means **merged implementation**. Live deployment and S02 acceptance remain #8894/#9111/#9112.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Contributes S02-AC-01/02/03/04/05. Original acceptance ownership and IDs remain unchanged.

**Scope correction, 2026-11-10:** #9725 now supplies bounded Profile onboarding fixes. Its private transport/control service, cleanup migration and `/retire/sources/check` and `/retire/sources/credential` endpoints are excluded. This supersedes the November 9 “Owned Profile fixture transport” and “Protected cleanup route permissions” requirements. Do not implement, install or grant permissions for those discarded components here. Reuse existing fixtures and retirement operations. This change does not claim S02 or other live criteria passed.

## Impact analysis

Preserve default-off installation, connector-only operation, separately optional collection, tenant/project/cell isolation, shared PostgreSQL with IAM-only authentication and verified TLS. Tests use controlled AWS/Kubernetes/database transports without infrastructure effects. Missing observations stay failed or not-run. No new service, database instance, registry, proxy, store or per-criterion workflow.

## Design

Start from current main after #9725. Reuse merged foundation #9732, two-provider #9739 and existing module-local installer; #9439 and the discarded #9725 branch are historical. Implement only missing installation/observation behavior in these existing paths:

- `modules/insights/poc/devlake/deploy_connectors.py`
- `modules/connectors/devlake/infra/main.tf` and `infra/tests/optional-root.tftest.hcl`
- `modules/insights/poc/devlake/infrastructure_source.py`, `shared_state_source.py`, `workload_source.py`
- `.github/workflows/devlake-poc-infrastructure-source.yml`
- `modules/insights/poc/devlake/criterion_inventory.py`, `verify_campaign.py`, `source_reader.py`
- `modules/insights/tests/devlake_poc/test_s02.py`

**Installation and identity:** Use the existing registry/schema and operator patterns to register the admitted cell/workload and three distinct IAM database users. Refuse conflicting registrations and independently read back tenant/project/cell/consumer identity. No undisclosed manual SQL. Fixture-created Project IDs must be registered after creation and before collection grants/jobs; use existing owned setup with bounded acknowledgement, refusing stale/foreign acknowledgement and timeout. Preserve durable ownership/cleanup and support delayed setup without per-run human edits or guessed IDs. This does not require the discarded #9725 control service.

**Credentials:** POC publisher/installer/finalizer code invokes `adp-cred`, which sampled ARC runners lacked. Reconcile the execution context with existing supported credential adapters: inspect `modules/agent-factory/agent-worker-image/adp_cred/deployment.py`, `.github/workflows/chat-agent-deploy.yml` and `.github/actions/trusted-deployment/action.yml`. Add a bounded preflight for selected identity before effects and prove startup/refresh/wrong-identity refusal. Do not assume ARC inherits worker identity or add ambient-credential fallback. The coordinator supplies registered connection/account/role and grants; #9730 reuses this handoff for independent finalization.

**Gateway and callback wiring:** The installer must pass required `gateway_api_url`, `gateway_api_arn`, `gateway_api_egress_cidrs`; admit only the served providers' required `resolve`, `jenkins-page`, `provider-page` callbacks alongside existing native routes. Configure `CONNECTOR_PROFILE_DISCOVERY_URL` and `CONNECTOR_PROFILE_DISCOVERY_CONSUMER`, master deployment flag, current tenant admission and registered service identity with `connector:profile:read`. Use existing Gateway configuration/rollout and service registration, preserve unrelated settings and read back actual wiring. Disabled/connector-only/collection modes must agree across Gateway and optional workloads. A healthy Go pod alone is insufficient. Restore only owned changes.

**S02 observations:** Reuse existing infrastructure/workload readers to establish installed mode, tenant/project/cell isolation including denied cross-cell access, durable restart, IAM token renewal with TLS and disabled/connector-only/collection behavior. Persist observations using existing receipts and both pilot/closure consumers. Distinguish source, dispatch, definition and requirement revisions. A helper exception or inventory row alone cannot establish these behaviors.

Code work can begin with controlled transports. Actual private identity, target/connection and source/definition/finalizer bindings remain coordinator-owned live prerequisites. #9725 supplies the corrected Gateway behavior, not a new campaign framework. The coordinator checks remaining original evidence gaps before live launch.

## Deployment

No deployment in this story. Produce one runnable module-local setup/handoff for the existing single release in #8894; do not redeploy the platform or create a deployment per fixture. Keep saved-plan review, credential, IAM and deletion gates. Actual configuration and authority stay private. Existing operators own installation, failure recovery and cleanup. Code tests cannot establish live IAM/TLS or cluster behavior.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Execute the mapped S02 operations with controlled database/AWS/Kubernetes transports; persist observations and consume them through pilot and closure | Each S02 predicate has its actual observable assertion and valid result; setup/wiring uses current entry points | Existing S02/source/consumer tests; pre-merge developer/reviewer |
| AC-02 | Exercise wrong cell/service identity, extra access, missing/delayed setup, password fallback, invalid TLS and absent restart/renewal observation | Wrong authority is refused; bounded delayed setup succeeds; missing proof stays failed or not-run | Focused negative/regression tests; pre-merge developer/reviewer |
| AC-03 | Reconcile the five criteria and exact installation handoff | Reviewed merged implementation and bounded operator procedure; no dependency on discarded #9725 service/APIs; live proof remains required | PR AC evidence and handoff; coordinator/reviewer |

Run affected existing DevLake scenario/source/consumer tests and required Terraform/provider/Gateway checks. Resolve current-scope findings in the same PR; report code and live not-run separately. Use `Refs #9437`; a code merge cannot close original live acceptance.
