# Design review verification

Workspace: `/work/repo`, branch `agent/issue-8149`. Implementation source audited:
`922a8fcbc6c7a880e27a2655aba5a13c98274722`. The design PR contains documentation,
backlog data and offline validation helpers only; no proposed feature,
deployment, IAM or flow activation was implemented.
The refined requirements are committed at `4e56a2efc`; the proposed flow's
`spec_revision` binds that immutable design revision rather than the older plan.

## Checks performed

| Check | Result and evidence boundary |
|---|---|
| Backlog/links/graph checker | 19 issue bodies, 15 core stories, 58 preserved/additional cases, 19 authored nodes and 53 acyclic edges; local path/heading/line links, advisory existing paths and acceptance mappings validated. |
| Native proposal validator | `validate_loop_proposal.py` accepts the sanitized revised proposal. The separately recorded live preview/save now confirms the same graph as an inert draft revision. |
| GitHub issue readback | Every corrected body read back exactly, under 8 KiB; hashes/timestamps in `story-mapping.json`. New #9831/#9832 and all original stories/evaluations retain native #8149 parent. Epic #8149 remains under #5411; #8238 body/parent unchanged. |
| Existing promotion/build tests | 28 passed; one unknown `asyncio_mode` configuration warning because the isolated environment omits the unused async plugin. No new Product feature test is claimed executed. |
| Public-document scan and whitespace | After trimming: 2,106 public documentation files checked, zero findings; whitespace and changed Python lint/format checks pass. No private target configuration or operational logs are included. |
| Prior baseline CI | GitHub readback confirmed successful run 42852313290 at source 42a61b40a9ad7337649c5bbc2717a4b9d5b3858a. Prior two 14/14 qualification results are retained evidence, not rerun in this review. |

## Reproduce locally

From the repository root, Python 3 and Git are sufficient for the offline checks:

```bash
python3 docs/product-context/review-8149/validate_review.py
python3 scripts/check-public-docs.py
git diff --check
```

The bare shell lacked pytest/PyYAML (the initial invocations did not run tests).
The following temporary `uv` environment supplied test dependencies without
modifying the repository dependency files. Network/package access is required
unless those pinned packages are cached:

```bash
uv run --no-project --with pytest==8.4.2 --with PyYAML==6.0.3 \
  --with pydantic==2.12.5 --with SQLAlchemy==2.0.44 \
  python3 .github/scripts/validate_loop_proposal.py \
  docs/delivery-flow/plans/adp-8149/proposal.refinement.review.json
```

Run the synchronous existing build/promotion regressions in the same workspace:

```bash
TEST_ENV=unit uv run --no-project --with pytest==8.4.2 --with PyYAML==6.0.3 \
  --with pydantic==2.12.5 --with SQLAlchemy==2.0.44 --with httpx==0.28.1 \
  python3 -m pytest \
  modules/agent-context/tests/unit/test_auto_deployment_selection.py \
  modules/agent-context/tests/unit/test_personal_context_build_matrix.py -q
```

Expected: local proposal valid and 28 passing existing tests. The custom checker
verifies saved GitHub hashes offline; it does not claim issue bodies can never
change afterward. No test here requires AWS credentials or a live Product.

## Coordinator revision check (2026-11-11)

The refined public and privately rebound proposals both pass the native proposal
validator: 19 authored nodes, 53 edges and the reviewed requirement revision.
The first live preview returned HTTP 422 `invalid_draft_revision` with the message
“Runtime evaluation specifications require the evaluation acceptance path.”
[PR #9837](https://github.com/aws-e/adp/pull/9837) corrected the operator-only inert
draft editor while retaining shared contract validation, approval/history guards,
compare-and-save checks and the original acceptance gate. It passed 139 focused
tests, including PostgreSQL save/approval races. Broader CI exposed one prior
Product-preview rejection expectation; [PR #9839](https://github.com/aws-e/adp/pull/9839)
updates that test to assert successful read-only preview, unchanged contracts and
no new plan version. Its 29 Product/machine-revision tests pass. No additional
runtime change was needed.

After the corrected API became available, live preview, save and independent
readback passed on the existing flow: **version 2, 15 stories, 20 total nodes,
55 edges**, 35/54/58 cumulative cases and S15/S16/S12 terminal sources. Every story
retains its advisory file groups. The same initial gate remains unanswered;
Product/Project/repository bindings, proposed limits, expiry and pause match the
prior plan. There is no active execution policy and no run has started. Detailed
receipts are private; public proposals retain placeholder identities.

## Outstanding work, not waived acceptance

The inert graph and evidence binding are reconciled. Final preparation usage
and outstanding holds still need reconciliation before original owner acceptance;
lower proposed delivery bounds if needed to keep the combined $2,000 ceiling.
S11/feature owners still implement wave fixtures/cleanup/selectors; S12 owns installed proof, native prior-result
access and final enhanced comparison. Current target identity, installed
digests/schema, optional exports, dynamic shell/external image closure and
final financial settlement remain unverified. Review spend belongs to the existing
epic allocation; unknown settlement is not zero. No Context feature deployment or
story-agent dispatch occurred. The separate draft-editor correction used normal
Gateway delivery. Retained #8238 remains independently required for epic closure.
