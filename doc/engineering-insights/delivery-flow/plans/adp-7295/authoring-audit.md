# Story-authoring audit

**Verdict:** the original publication did not follow every authoring requirement.
The corrections below make all seven stories pass the canonical **draft** check.
They do not establish implementation readiness or live acceptance.

## Authority and method

Reviewed the actual published bodies and native parents against the repository's
[authoring guide](../../../../../modules/agent-factory/rules/agents/issue-authoring.md),
[story template](../../../../../modules/agent-factory/rules/templates/developer-issue.md),
[delivery/review guidance](../../../../../modules/agent-factory/rules/agents/issue-delivery-review.md)
and [evaluation template](../../../../../modules/agent-factory/rules/templates/delivery-loop/evaluation-template.md).
Source guide revision: `0bb1d8e16a69e7cebd68e171f14a3a9239a478af`.
The [canonical checker](../../../../../modules/insights/authoring/validate_issue.py)
was run against every story in both draft and ready modes.

The earlier `validation.json` claim came from a custom check of sections, IDs,
size and graph structure. That missed canonical table columns and scenario
requirements. All seven originally failed the repository's draft-format checker.
Passing gateway preview established a valid bounded graph, not well-authored
stories. The validation record now makes this distinction explicit.

## Findings and corrections

| Area | Audit result |
|---|---|
| Six sections, one acceptance table, size | Sections were present. Canonical column headings are now preserved; all bodies remain below 8 KiB |
| Native identity and hierarchy | Existing epic and #9910 reused; six new stories and three evaluations have verified native parent #7295; wider epic unchanged |
| Stable acceptance/scenario identity | Existing AC/SCN IDs retained. Additional SCN-04 rows map live proof already required by the existing ACs |
| Given/When and scenario controls | Setup/action is now explicit in each AC. #9910 now has the required scenario table with isolated fixtures, independent assertions and cleanup |
| Verification class and references | Planned selectors are explicit. Live checks have separate automated E2E mappings; human wave acceptance remains a separate decision. Planned automation is not mislabelled as a manual procedure |
| Dependencies and handoffs | Published issue URLs replace temporary aliases; merge versus live completion boundaries and shared-file ordering are retained |
| Concrete credential outcome | #9910 now names the existing native 204 success and 404 foreign-owner contract instead of an unspecified successful outcome |
| Evaluation classification | The three run-only evaluation issues use the existing `evaluation` label, without dispatch labels |
| Reuse, lifecycle and deployment | Stories identify existing code, planned additions, source authority, partial-success recovery, cleanup, rollout ownership and automatic merge effects |
| Permission and scope | No gate approval, runtime deployment, IAM change or execution dispatch is part of this audit; no new flow gate or implementation scope is added |

## Remaining readiness work

1. **Catalog bindings — all seven stories.** Module/feature references remain
   `unmapped`, so every story still fails the checker's ready stage on those two
   fields. Each story's delivery owner must resolve existing catalog references
   and report a missing mapping explicitly; inventing IDs would violate lineage.
   The checker is advisory and does not add an engine gate.
2. **API contract — #10160.** The proposed pipeline response and major error
   statuses are described, but numeric query timeout/memory ceilings and the
   exact preparation-response schema are still unspecified. The API owner must
   record these with the shared schema before implementing the dependent
   handoff; the publication owner supplies the compatible dataset schema.
3. **Release outcome.** The saved pipeline-history scope was previously
   confirmed. The subsequent views-first discussion warrants a grilling check
   of that priority before execution. This audit does not substitute a DORA,
   quality or cost release for the existing scope.
4. **Live prerequisites and evaluation readiness.** Native login/grants,
   accepted target/cost bounds and Jenkins fixture availability are owned by the
   existing readiness checkpoint. Evaluation commands remain planned deliverables
   until the implementation stories supply runnable selectors and pinned
   evidence. They cannot be assigned as already runnable checks today.

The first two items are authoring/design work; the last item is a separately
identified live-phase prerequisite. Neither a successful lint nor an inert flow
registration proves those dependencies are satisfied. Retain the current flow
and issue identities while resolving them.
