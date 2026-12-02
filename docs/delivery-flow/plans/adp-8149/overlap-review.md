# Existing-work reconciliation

Checked against GitHub native hierarchy on 2026-11-10 and code at `1e0ebd1a793867e2dc10e19137cdec30b9760df1`. No issue state, parent or workflow was changed. Open/closed status is not implementation or live-acceptance evidence.

| Existing issue | Native parent | Decision for this backlog |
|---|---|---|
| [#8149](https://github.com/aws-e/adp/issues/8149) Product Context epic | #5411 | Reuse and amend; retain EC-01–06, add EC-07/08. |
| [#8238](https://github.com/aws-e/adp/issues/8238) Portfolio/catalog | #8149 | Preserve requirements, owner and children; outside the 13-story understanding flow. |
| [#8274](https://github.com/aws-e/adp/issues/8274) registry/Context adapter | #8239 | Reuse source/reference/Insights boundaries; S1 adds understanding records, not an Insights collector. |
| [#8266](https://github.com/aws-e/adp/issues/8266) Profile peer handoff | #8237 | Reuse Profile handoff/status; Context stories supply the receiver/query capability. |
| [#1665](https://github.com/aws-e/adp/issues/1665) comprehension | #1888 | Reuse parsers/retrieval; S2/S3 add current Product scope and combined evidence. |
| [#1666](https://github.com/aws-e/adp/issues/1666) framework routes | #1888 | S4 uses supported relationships; no duplicate full legacy route-resolution epic. |
| [#1667](https://github.com/aws-e/adp/issues/1667) analytical verbs | #1888 | Reuse structural impact; S5/S7 add scoped maps/diffs/test relevance. Dead-code analysis excluded. |
| [#1647](https://github.com/aws-e/adp/issues/1647) IaC relationships | #1889 | Reuse existing Terraform parser/edges; mandatory Neptune is not inherited. |
| [#7310](https://github.com/aws-e/adp/issues/7310) self-describing repositories | None | Preserve separate intent/workflow. Repo commits/local artifact distribution remain deferred. |
| [#8693](https://github.com/aws-e/adp/issues/8693) Security publication | #8682 | Reuse producer/retry/invalidation; S10 owns common retrieval and later evidence reuse. |
| [#8879](https://github.com/aws-e/adp/issues/8879) DevOps publication | #8865 | Reuse implemented translator/receipt paths; closed status does not prove combined live Context. |

No existing sibling issue is reparented into #8149. Existing issue titles/bodies sometimes name the historical #1345 hierarchy; the native parent readback is used above. Before publication, repeat exact-title searches for each new draft and seed the ledger with #8149, so retry cannot create a duplicate epic.

## Shared implementation ownership

- S1 defines normalized records/admission; S14 alone owns capability configuration persistence/API. S9 consumes that configuration and owns worker/scheduler progress.
- S2/S6 implement structural/documentation producers. S3 composes admitted outputs; absence of an optional producer remains explicit coverage. First-wave evaluation joins all completed producers and clients.
- S10 owns supported service-read adapters and published L5 normalization. S3 owns combined retrieval. No story rebuilds an L5 assessment engine or treats unavailable memory as exported context.
- S4 owns trace assembly; S5 owns map read model/rendering; S7 owns diff/test recommendations; S8 owns prepared task context. S15 #9831 owns answer client/Chat integration and S16 #9832 reuses existing task artifacts for consumption without changing the bootstrap protocol.
- Existing shared files such as Door dispatch, Product authority checks, CLI and Knowledge page have multiple planned editors. Dependency handoffs and normal merge/review coordinate them; the file list is not a locking scheme or execution allowlist.

## Preparation and registration constraints

S11 evaluator preparation and S12 promotion-control preparation occur under their own open issues before registration; they are not extra story nodes. S11 later finishes engine/baseline work in W1, and S12 finishes installation/recovery in W3. Preserve receipts and remaining acceptance explicitly.

Current `select-auto-deployment.py` has no batch hold. Door/mixed builds trigger full deployment; migration-only ingestion publication does not itself run migrations. Image build filters/matrix omit packaged common-library/pipeline paths. S12 owns the narrow preparation and candidate-build corrections needed for grouped deployment; normal Gateway/frontend autos stay enabled.

The installed `adp-flow` writer presently forces human evaluation mode and does not encode a per-run ceiling in core policy.limits. The confirmed intent is machine acceptance after qualification and $200/run under a $2,000 total cap. Final authoring must bind the verified evaluator and use actual shared financial-limit API/readback, deducting attributable preparation spend/reservations from the $2,000 total unless a shared accumulator already enforces both. Do not register a silently downgraded or financially misrepresented flow. These are pre-registration implementation/binding checks, not reasons to invent successful evidence or recurring approval nodes.
