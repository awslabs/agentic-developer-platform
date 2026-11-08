## The problem in plain terms

The POC has working connector code but cannot yet demonstrate the remaining acceptance behavior. One oversized repair has repeatedly stalled.

**The fix in one line:** Make the five original S02 criteria executable against independently observed optional cell and database behavior.

## Description

Native issue: [9726](https://github.com/aws-e/adp/issues/9726). Bounded successor work for #9437 under [POC epic #8887](https://github.com/aws-e/adp/issues/8887). Delivery owner: the flow-assigned developer, with the requesting Codex coordinator owning integration and consolidated review findings. Completion means **merged implementation**. The existing operations owner runs live #8894; #9111/#9112 retain live acceptance.

| Field | Value |
|---|---|
| Kind | story |
| Project reference | Registered project of #8887; coordinator retains the private reference |
| Parent epic | https://github.com/aws-e/adp/issues/8887 |
| Module IDs | Inherit existing DevLake POC mappings; coordinator resolves catalog gaps |
| Feature IDs | Existing POC only; no new product scope |

Original acceptance ownership stays with S01–S13. This slice contributes: S02-AC-01, S02-AC-02, S02-AC-03, S02-AC-04, S02-AC-05. The recovery index maps every outstanding predicate once; no original ID is retired.

## Impact analysis

Existing connectors, campaign consumers and evidence boundaries change only as needed for this outcome. Missing evidence remains `not-run` or failed. Code tests use isolated transports; no cloud or provider mutation. Use the accepted flow budget; do not reset spend/attempts or request a new run for each small finding. No new framework, service, store, per-criterion workflow or dashboard.

## Design

Starting point: [#9439](https://github.com/aws-e/adp/pull/9439) at `70c47b059c1c3d357cfb810c24df7a83292cc67b` is unmerged; [#9605](https://github.com/aws-e/adp/pull/9605) is merged. Paths introduced by #9439 become available only after the foundation merge; do not assume they exist on current main.

Reuse existing infrastructure/workload readers and default-off Terraform roots. Verify intended installation, actual tenant/project/cell isolation, durable restart, IAM token renewal with verified TLS and the disabled/connector-only/collection modes. Shared PostgreSQL is retained; password fallback is not acceptable. Authoritative DB/service readback must establish each result, including denied cross-cell routes. Do not provision new infrastructure for code tests or add another database instance.

**Installation prerequisite found during recovery:** The inspected source creates `ConnectorCell`/`ConnectorPolicyRealm` only in tests; production routes consume existing registrations. Include a runnable, bounded operator setup procedure using the existing registry/schema and module-local deployment entry points, so S02 does not depend on undisclosed manual SQL. It must identify admitted cell/workload destinations and the three distinct IAM-only database users, detect an existing conflicting registration and read back the resulting identity. Reuse existing operator patterns; no new registry service or general provisioning framework. Controlled tests may supply registered rows, but their setup must correspond to this real procedure. The coordinator supplies actual private identities and executes authorized setup during the single live release.

**Owned files / existing entry points** (related fixes allowed when needed for the stated behavior):

The inspected installer also omits Terraform's required `gateway_api_url`, `gateway_api_arn` and `gateway_api_egress_cidrs`. The API role allows only GitHub/Jira pages, while the served providers call `resolve`, `jenkins-page` and `provider-page`. Reconcile private configuration, emitted Terraform variables and exact callback ARNs within this installation slice. Exercise enabled installation with controlled transports; prove the intended broker routes are admitted and unrelated routes refused. Keep both roots default-off and retain saved-plan review. These are existing installation defects, not a new deployment mechanism.

- `modules/insights/poc/devlake/deploy_connectors.py`
- `modules/connectors/devlake/infra/main.tf`
- `modules/connectors/devlake/infra/tests/optional-root.tftest.hcl`
- `modules/insights/poc/devlake/infrastructure_source.py`
- `modules/insights/poc/devlake/shared_state_source.py`
- `modules/insights/poc/devlake/workload_source.py`
- `modules/insights/tests/devlake_poc/test_s02.py`
- `.github/workflows/devlake-poc-infrastructure-source.yml`
- `modules/insights/poc/devlake/criterion_inventory.py`
- `modules/insights/poc/devlake/verify_campaign.py`
- `modules/insights/poc/devlake/source_reader.py`

Reuse the existing receipt shape, `_pilot_pins`, scenario references, protected source workflows, artifact reader and `verify_campaign` pilot/closure consumers. Keep source, dispatch, definition and requirement revisions distinct. Fixed clocks/identities and external transport doubles may prove code behavior; they never earn a live result. Write a meaningful positive path before extending its negative matrix. A refused input, inventory row or helper unit test alone is not completed behavior.

Prerequisites: [#9725](https://github.com/aws-e/adp/issues/9725) must merge before implementation; it supplies the preceding shared consumer revision. All acceptance owners and successors are listed in the recovery index. Source/definition bindings, registered target, protected connection and finalizer readiness remain coordinator-owned, unverified prerequisites for **live launch**, not code implementation.

## Deployment

No deployment in this story. Merge does not prove deployed behavior. Retain optional default-off connector infrastructure, separately optional collection, IAM-only PostgreSQL/TLS, tenant/project/cell isolation and existing cleanup/deletion gates. The coordinator serializes edits to shared consumers and hands merged revisions to one release/campaign after all required producers are ready. Existing operators own fixtures, recovery and final cleanup.

## Validation

| ID | Action | Expected result | Evidence / phase / owner |
|---|---|---|---|
| AC-01 | Execute the mapped S02 operations against controlled database/AWS/Kubernetes transports, persist observations and consume them through pilot and closure. | Every listed predicate has an executable path with its actual assertion and valid result | Existing affected scenario/source/consumer tests, current revision; pre-merge developer/reviewer |
| AC-02 | Extra permissive access, wrong cell identity, password fallback, invalid TLS or a missing restart/renewal observation causes failure or not-run. | The plausible wrong result is refused through the same entry point and consumers | Negative/regression tests, current revision; pre-merge developer/reviewer |
| AC-03 | Reconcile coverage and handoff against the original mapping | Merged five-criterion source/consumer implementation; actual IAM/TLS and cluster proof are still required during the live campaign. No unrelated missing producer is claimed implemented or silently removed | Criterion inventory, AC-to-evidence PR table and required CI; coordinator/reviewer |

Run affected existing tests under `modules/insights/tests/devlake_poc` and the listed scenario suites, plus required `DevLake POC / verify` and provider/Gateway checks when affected. The developer resolves all current-scope findings in the same PR. Handoff reports code pass/fail and live `not-run` separately. Use `Refs #9437`, never auto-close the umbrella or original live issues from a code merge.
