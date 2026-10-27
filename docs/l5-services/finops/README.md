# AWS FinOps Agent: scoped cost investigations

Proposed epic scope, not an approved runtime design. Follow the
[shared L5 extension architecture](../capability-expansion.md) and
[extracted POC evidence](../poc-evidence.md). One earlier console-based native
inquiry succeeded; later reusable helpers have additional qualification gaps.

## Useful outcome

A human or agent asks a cost question for an onboarded project's selected billing
scope and fixed interval. ADP returns the native answer, supporting billing
comparison, attribution boundaries and data freshness/estimation status. A later
planning task can reuse that answer. Account cost must remain labelled account
cost until product-level attribution is established; missing data is not zero
spend, and a suggested saving is not a realized saving.

Initial scope is cost inquiries and opt-in periodic cost reports using that same
qualified operation. Forecasts, optimization automation, purchases, service
enrollment and remediation require separate capability qualification/scope.

## Inputs and ownership

| Required input | Product/Profile source | L5 selection or qualification |
|---|---|---|
| Product/project identity and purpose | Product identity/purpose/goals and current Product–Project relation | Current authenticated scope; descriptions/tags alone grant no billing access |
| Account and connection | Verified environment binding and selected connection | Select billing account, role, region and effective management/member-account scope |
| Cost context and budget | `configuration.financials.allocations`, `.budget_policy_ref` and relevant financial references | Resolve existing budget policy; product allocation is not actual spend or a provider allowance |
| Cost attribution | Environment/resource/source references supply candidates | Verify account-filtered Billing View and supported finer dimensions/tags; record shared/unattributed costs and coverage |
| Question and comparison | Goals may suggest a question | Store fixed start/end, metric, granularity, groupings, currency expectations and query limits in typed L5 configuration |
| Provider agent and access | Product People/policy references identify eligible ADP users | L5 binding owns native agent/view/role identities and setup mode; secrets/sessions remain with protected credential/execution infrastructure |
| Optional context | Selected documents/goals and financial context | Publish minimal entitled context; repository checkout is not required for an account cost inquiry |

Do not copy the POC's temporary `product_financials` YAML or synthetic mapping as
today's Profile schema. A Billing View is service configuration unless the Product
contract later gains an explicit owning reference.

## Planned child outcomes and order

The seven native child stories are linked from [epic #9079](https://github.com/aws-e/adp/issues/9079). Use the shared design for artifact homes
and advisory file planning.

| Group | What it delivers | Dependency / main artifact home |
|---|---|---|
| FO01 interface and scope qualification | Current supported provider automation, stable inquiry identity/read-only recovery, enforced view boundary and typed cost/result contract | First; `docs/l5-services/finops/`, shared contracts; choose an executor only after interface evidence |
| FO02 configuration and binding | Profile autofill, account/view selection and scope readiness, create/adopt agent with dedicated data/operator roles and owned cleanup | FO01; shared configuration/bindings/models and proposed `adapters/finops/` |
| FO03 inquiry and recovery | One native submission, durable conversation/turn identity, protected session execution/observation and no duplicate query after uncertainty | FO01–02; shared worker/outbox plus qualified provider adapter |
| FO04 billing comparison and results | Independent Cost Explorer oracle, complete pagination/Decimal comparison, scope/time/unit/Estimated/freshness semantics | FO01/03; provider result normalizer and shared result/evidence storage |
| FO05 human/agent experience | Cost question/configuration/service tab, run/status/answer/evidence views and equivalent CLI/MCP | FO01/04; gateway host surfaces; no assumed DevOps federation API reuse |
| FO06 context and recurring reports | Authorized Context/Insights contribution, later reuse and opt-in periodic reports through existing scheduling/admission | FO03–04; shared publication/events; no duplicate scheduler |
| FO07 release and acceptance | Compatible release; two non-ADP scopes; foreign-view denial, failure/recovery, billing comparison and cleanup evidence | Prior groups; L5 tests/infrastructure/workflows and runbook |

## Provider-specific decisions to preserve

The #7923 POC used the supported console/web app and retained a displayed
conversation ID. It demonstrated custom-view isolation and a successful answer
comparison. It did not establish a supported SDK/result API, durable headless
session recovery or a stable browser contract. FO01 must recheck the current
provider surface. If a browser adapter remains necessary, qualify protected
session isolation, bounded read-only continuation, credential expiry, native
identity and supported access. Do not invent an endpoint from IAM action names
or replay undocumented browser-internal APIs.

An account name in a question cannot enforce a management account's billing
boundary. The successful POC used a custom `LINKED_ACCOUNT`-filtered Billing View,
view-scoped data-role permissions and explicit denial of other views. Its IAM
simulation was not a live attempt to read another account's costs. Production
acceptance needs a controlled denial fixture through the actual selected path.
Create a view or role only under existing setup authority; never silently widen
permissions, use the primary organization view, or enroll new billing services.

Retain the native answer separately from independent Cost Explorer data. Match
account/view, interval, metric, units/currency, estimation flag and every returned
group at disclosed precision, preserving credits and unrounded Decimal totals.
Record collection time separately from unknown source refresh time. Detect partial
pages and scope mismatches; a zero-normalization fix must not turn unavailable
billing into a numeric zero. A Cost Explorer-only result must say the provider
was not invoked and cannot satisfy native-agent acceptance.

Live acceptance requires a native answer with independently reconciled billing,
recovery without an unrequested additional turn, results readable after cleanup,
and later entitled Context reuse. Two non-ADP projects with distinct effective
scope/configuration must use the same release artifacts. Retained bindings are
separate from temporary setup resources; provider context `Deleted` must not be
described as permanent erasure without additional provider evidence.
