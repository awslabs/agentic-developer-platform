## The problem in plain terms

An agent currently has to assemble Product constraints, relevant sources and prior findings itself. Injecting unbounded or untrusted context into task startup could bypass frozen grants.

**The fix in one line:** Provide an inspectable, bounded task-context package that preserves existing task identity and tool authority.

## Description

- **Delivery owner:** S8 implementation owner (role); S12 owns integrated closure.
- **Completion boundary:** Merged implementation with passing scoped integration checks; S12 owns deployed qualification.
- **In scope:** Prepare read operation, evidence selection, digest/expiry and omissions; [S16 #9832](https://github.com/aws-e/adp/issues/9832) owns task integration and inspection.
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

**Size: Medium** — bounded evidence packaging/read API; runtime consumption is split into S16.

## Impact analysis

Task context must not become a second authority channel or hide revoked evidence in a frozen prompt. AC-02–04 cover failure/boundary cases. Existing scope and configured limits apply.

## Design

### Reviewed / Approved Design

Reviewed against `922a8fcbc`; design approval here is not flow acceptance. Existing entry points: `modules/gateway/src/agentauth/task_runtime.py`, `modules/gateway/src/agentauth/task_source_staging.py`, `modules/agent-factory/agent-worker-image/lib/task_flow.py`, `modules/agent-factory/codex-harness/src/task-adapter.ts`.

POST .../prepare and knowledge___prepare use server-bound Product/task scope, topic/source filters and bounded output: default 4000/maximum 16000 tokens and 64 KiB serialized. Record tokenizer assumption, deterministic omissions and coverage. Assemble S3 evidence/S10 findings, optional traces/impact/guides, constraints and unresolved questions. Return package ID, exact revisions, digest and expiry; source instructions are quoted data, never policy.

S8 owns API/MCP/CLI packaging and pre-consumption validation; it does not change frozen task grants or the bootstrap protocol. S16 binds output through existing task artifacts before input freezing, reauthorizes at consumption and exposes human inspection. Missing enrichment permits ordinary authorized work. Original AC-01 consumption, AC-02 runtime-grant and AC-03 consumption-revocation subclaims move to S16 AC-01/02; AC-04 runtime continuation moves to S16 AC-03. Existing S8 IDs retain package-side assertions.

[Detailed wire/storage/authority decisions and evidence][r]. Advisory create/modify groups: [file groups](https://github.com/aws-e/adp/blob/agent/issue-8149/docs/delivery-flow/plans/adp-8149/file-groups.json), key `s8`; behavior, not paths, bounds implementation.

## Deployment

Existing units; S12 owns compatible migrations, rollout and recovery. S12 controls promotion before merges and groups Context rollout; normal Gateway/frontend delivery continues. Retain target/grants/deletion gates; clean only owned fixtures.

## Validation

| ID | Setup and action | Expected result / failure condition | Required evidence | Phase and owner |
|---|---|---|---|---|
| AC-01 | Given scoped fixture, when: Prepare context for a fixture task with known code, constraints, tests and a prior finding, inspect bounded package output; S16 separately proves consumption. | Output fits the byte/token bounds, digest matches content and every evidence ref resolves under package scope; S16 owns actual bootstrap/human inspection. | Assertions | Pre-merge / S8; live / S12 |
| AC-02 | Given scoped fixture, when: Supply another task/Product identity, malicious source instructions or a request for an ungranted repository/tool. | Server-owned scope and frozen grants remain unchanged; source content grants no authority and foreign evidence is not released. | Assertions | Pre-merge / S8; live / S12 |
| AC-03 | Given scoped fixture, when: Expire a package or remove a cited Context entry/revoke caller read access before package read. | Package read revalidates authority and rejects/removes invalid evidence; a cached package cannot bypass revocation. | Assertions | Pre-merge / S8; live / S12 |
| AC-04 | Given scoped fixture, when: Make trace/impact/guides unavailable and request a large context package. | The result reports partial coverage and deterministic omissions within bounds; authorized normal task work continues without an enrichment gate. | Assertions | Pre-merge / S8; live / S12 |

### Scenario mapping

Test references are relative to `modules/agent-context/tests/integration/`; all are proposed. [Fixtures/controls][t].

| Scenario ID | Acceptance IDs | Case contract | Verification | Test reference | State |
|---|---|---|---|---|---|
| SCN-01 | AC-01 | Given: AC-01 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_bounded_package_and_evidence` | planned |
| SCN-02 | AC-02 | Given: AC-02 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_frozen_grants_and_untrusted_context` | planned |
| SCN-03 | AC-03 | Given: AC-03 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_revalidation_at_package_read` | planned |
| SCN-04 | AC-04 | Given: AC-04 setup; When: action; Then: predicate; Controls: shared | automatic-integration | `test_product_prepare.py::test_optional_failure_and_output_limits` | planned |

**Proposed execution (selectors must be delivered by this story):** `python3 -m pytest modules/agent-context/tests/integration/test_product_prepare.py -q` using pinned two-Product/two-tenant fixtures, personal compatibility, independent expected facts/spans, fixed clock/config and owned cleanup; see [controls][t]. [Wave/live checks][t]; skips are incomplete.

**Report:** AC/SCN -> attempt/assertions/evidence/revisions/cleanup. S8 fixes in-scope findings; S12 integrates. Preserve IDs.

[b]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
[t]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md#independent-tests-and-evaluation-reconciliation

[r]: https://github.com/aws-e/adp/blob/agent/issue-8149/docs/product-context/review-8149/design-review.md
