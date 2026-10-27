# AWS Transform: Product-scoped modernization

Proposed epic scope, not an approved runtime design. Follow the
[shared L5 extension architecture](../capability-expansion.md) and
[extracted POC evidence](../poc-evidence.md). The two demonstrated capabilities
are bounded refactoring and dependency modernization. Specialist mainframe,
VMware and Windows migrations and portfolio transformation are separate scope.

## Useful outcome

A human or agent selects an onboarded project's repository/revision, a bounded
modernization goal and its test policy. ADP returns the provider's patch, exact
base revision, affected files, test evidence and limitations. An agent can use
that evidence in a later change; a human can inspect it or request an authorized
PR. Generating a patch does not itself merge, deploy or authorize remediation.

## Inputs and ownership

Profile paths use the current getProfile response; bindings are separate API
responses. The POC's temporary `product_information` YAML must be adapted.

| Required input | Product/Profile source | L5 selection or qualification |
|---|---|---|
| Product purpose and project identity | Product identity, purpose, goals, current Product–Project relation | Preserve authenticated tenant/project and Profile revision; text grants no rights |
| Repository and source revision | `configuration.basic.repositories`; authorized repository source binding | Select repository, immutable base revision and entitled content; provider must receive the admitted snapshot |
| Architecture and acceptance context | `configuration.basic.architecture`, `.decisions`; `configuration.advanced.test_strategy`, `.pipelines` | Resolve selected references; choose test/build commands and expected checks, not ADP-specific paths |
| Execution account/region | Verified environment binding and selected connection | Select eligible Transform region, role and executor; STS and broker scope must agree |
| Modernization objective | Goals provide suggestions only | Store task kind, requested target/dependency/runtime, source/write scope and output mode in typed service configuration |
| Cost, execution and retention policy | `configuration.financials.budget_policy_ref`; governance policy references | Resolve existing grants/limits, timeout, retention and publication policy; no POC allowance reset |

Do not require cloud-resource inventory or EKS configuration for a repository-only
transformation unless its selected executor actually needs them.

## Planned child outcomes and order

The seven native child stories are linked from [epic #9077](https://github.com/aws-e/adp/issues/9077). Files are advisory; common artifact
homes and release sequencing are defined in the shared design.

| Group | What it delivers | Dependency / main artifact home |
|---|---|---|
| TF01 qualification and contract | Supported/pinned Transform interface, current auth/region limits, typed goal/patch/test contract, and concrete isolated executor integration | First; `docs/l5-services/transform/`, shared contracts; native interrupted-session resume/cancel must be explicitly qualified |
| TF02 configuration and setup | Product autofill, selected repo/revision, executor/binding readiness, create/adopt semantics and owned cleanup | TF01; shared configuration/bindings/models and proposed `adapters/transform/` |
| TF03 execution and recovery | Snapshot projection, native session launch, durable session identity, observation and replay without duplicate paid work | TF01–02; existing worker/outbox plus isolated executor adapter |
| TF04 patch and verification | Unmodified provider patch attribution, before/after relevant checks, precise changed-file scope and independent artifact/dependency checks | TF03; provider normalizer and results/evidence storage |
| TF05 human/agent experience | Service configuration, run/status/diff/test views, equivalent CLI/MCP; separately authorized SCM publication | TF01/04; gateway host surfaces; no automatic merge/deploy |
| TF06 context and events | Versioned modernization result for Context, Insights events, later entitled reuse and one-off/opt-in recurring trigger integration | TF03–04; shared publication/event integration |
| TF07 release and acceptance | Compatible release, two non-ADP projects, mismatch/denial/recovery tests and resource/artifact retention verification | Prior groups; L5 tests/infrastructure/workflows and runbook |

## Provider-specific decisions to preserve

The POCs used custom JSON conversations in `atx 3.19.0`; their terminal event was
`agent_turn_complete`. Do not translate it into a status from another Transform
API. TF01 must qualify the current supported interface and executor before
dependent implementation. The known Landlock projection isolates writable source;
build/test execution must also prevent repository code from reading provider
credentials, changing the host or escaping its admitted scope. Retain command
exit codes and logs, not only an agent's claim that tests passed.

Replaying completed cached results was demonstrated. Losing an acknowledgement
or interrupting a paid session was not live-qualified. Persist intent/session
receipts and reconcile through supported reads; uncertainty must not submit again.
If remote cancellation is unsupported, show that state and track remote work
separately from stopping local execution. Planned story file lists are not write
allowlists and must not become node failure conditions.

Live acceptance requires a provider-produced refactor and dependency upgrade,
independent patch/source comparison, relevant before/after tests, results still
readable after scratch cleanup, and later Context retrieval. Two non-ADP projects
must use the same artifacts with different repository/test configuration. POC
test counts and the narrow Uvicorn fixture do not establish arbitrary migration
safety or full platform test coverage.
