## The problem in plain terms

An agent currently has to assemble Product constraints, relevant sources and prior findings itself. Injecting unbounded or untrusted context into task startup could bypass frozen grants.

**The fix in one line:** Provide an inspectable, bounded task-context package that preserves existing task identity and tool authority.

## Description

- **Delivery owner:** S8 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Prepare read operation, evidence selection/omissions, task-bootstrap adapter and human inspection of the package used.
- **Out of scope:** New task authority, automatic repository changes, mandatory graph completion and arbitrary prompt-based Product selection.
- **Dependencies:** https://github.com/aws-e/adp/issues/9796, https://github.com/aws-e/adp/issues/9792. Integration order: after S4 #9797, S5 #9798 and S7 #9799 so its merge includes the complete W2 source. Contributes EC-02, EC-04, EC-05.

### Lineage

| Field | Value |
|---|---|
| Kind | story |
| Project reference | ADP Platform base Project; registered ID in protected Product binding |
| Parent epic | https://github.com/aws-e/adp/issues/8149 |
| Module IDs | MOD-027 |
| Feature IDs | MOD-027-F001, MOD-027-F002, MOD-027-F003 |

Catalog: `tests/regression/catalog.json` (existing families).

## Impact analysis

Task context must not become a second authority channel or hide revoked evidence in a frozen prompt. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

Follow the [central architecture](https://github.com/aws-e/adp/blob/1e0ebd1a793867e2dc10e19137cdec30b9760df1/docs/product-context/architecture.md). Existing reuse, inspected at `1e0ebd1a7`: `modules/gateway/src/agentauth/task_runtime.py`, `modules/gateway/src/agentauth/task_source_staging.py`, `modules/agent-factory/agent-worker-image/lib/task_flow.py`, `modules/agent-factory/codex-harness/src/task-adapter.ts`.

1. Propose knowledge___prepare and POST /agent-context/products/{product_id}/prepare with task/topic, optional qualified source filters and bounded output. Default 4000 tokens, maximum 16000 and 64 KiB serialized payload; report the tokenizer/model assumption, omitted sections and coverage. Inputs cannot replace the task's server-owned Product/work scope.

2. Assemble S3 source/decision evidence and S10 prior findings, with optional S4 traces/S7 test suggestions. Return package ID, context/source revisions, evidence references, constraints, unresolved questions and expiry. Instruction-like source content remains quoted evidence, not executable policy.

3. Transfer the 64-KiB package as a digest-bound task artifact; put only its small reference in the 64-KiB NDJSON bootstrap. Extend task_host/task_protocol and a task-authorized artifact route; preserve input_digest and derive Product scope from the Task grant. Preserve the original tool/repository grants and model limits. Revalidate source authority and package revisions before consumption; invalid/revoked evidence is removed or the package is rejected.

4. Missing optional enrichment yields a bounded partial package and normal authorized repository work can proceed. Record which package/evidence the task actually consumed; let humans inspect those references through existing task detail artifacts. Package recommendations do not authorize tools, provider work or extra repositories.

### Planned files

Advisory paths relative to each directory. [Interface/lifecycle details][b].

| Group / directory | Create (proposed) | Modify / predecessor-created |
|---|---|---|
| Task context assembly<br>`modules/` | `agent-context/door/prepare_backend.py` | `agent-context/door/server.py`<br>`gateway/src/agentauth/product_knowledge.py`<br>`gateway/src/internal/tools_knowledge.py`<br>`gateway/src/knowledge/understanding_routes.py` (after S3) |
| Task bootstrap integration<br>`modules/` | `agent-factory/agent-worker-image/lib/task_context.py`<br>`gateway/src/agentauth/task_context_artifacts.py` | `gateway/src/agentauth/task_runtime.py`<br>`agent-factory/agent-worker-image/lib/task_flow.py`<br>`agent-factory/codex-harness/src/task-adapter.ts`<br>`gateway/cli/adp-knowledge.py`<br>`agent-factory/agent-worker-image/lib/task_host.py`<br>`agent-factory/agent-worker-image/lib/task_protocol.py`<br>`gateway/src/agentauth/task_runtime_routes.py` |
| Validation<br>`modules/` | `agent-context/tests/integration/test_product_prepare.py` | `gateway/tests/agentauth/test_task_runtime.py`<br>`agent-factory/agent-worker-image/tests/test_task_host.py`<br>`agent-factory/codex-harness/src/task-adapter.test.ts` |

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Prepare context for a fixture task with known code, constraints, tests and a prior finding, then inspect its actual bootstrap consumption. | A maximum-size package plus normal bootstrap fits via artifact transfer; digest and task/attempt scope verify; task/human inspection cite the consumed evidence. | Assertions | Pre-merge / S8; live / S12 |
| AC-02 | Given scoped fixture, when: Supply another task/Product identity, malicious source instructions or a request for an ungranted repository/tool. | Server-owned scope and frozen grants remain unchanged; source content grants no authority and foreign evidence is not released. | Assertions | Pre-merge / S8; live / S12 |
| AC-03 | Given scoped fixture, when: Expire a package or remove a cited Context entry/revoke caller read access before consumption. | Consumption revalidates authority and rejects/removes invalid evidence; a cached package cannot bypass revocation. | Assertions | Pre-merge / S8; live / S12 |
| AC-04 | Given scoped fixture, when: Make trace/impact/guides unavailable and request a large context package. | The result reports partial coverage and deterministic omissions within bounds; authorized normal task work continues without an enrichment gate. | Assertions | Pre-merge / S8; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_bounded_package_and_bootstrap_consumption` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_frozen_grants_and_untrusted_context` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_revalidation_at_consumption` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_optional_failure_and_output_limits` | planned |

**Execution:** `python3 -m pytest modules/agent-context/tests/integration/test_product_prepare.py -q` with real fixtures/client checks. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S8 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/design-boundaries.md
[t]: https://github.com/aws-e/adp/blob/6e365b0e7b96bb143e12a05effbac7ed2ae1e48e/docs/delivery-flow/plans/adp-8149/test-strategy.md
