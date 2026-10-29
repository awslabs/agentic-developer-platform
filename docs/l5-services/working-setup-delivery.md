# Completing the five L5 services

This delivery revision follows the user's request to finish the five existing
flows with working services. Completed nodes, failed-attempt history and the
accepted flow/invocation/concurrency limits remain. The coordinator owns
sequencing and recovery; there are no additional human approval stages.

## Delivery order

| Stage | Owner | Deliverable | Completion evidence |
|---|---|---|---|
| Shared preparation | Active delivery coordinator | Independent Terraform roots, bounded deployment role, database IAM user, protected CI inputs and verified Product source/environment bindings | Applied-state and authority readback; no service-readiness claim |
| Shared integration | Security flow's new shared integration story | Reusable production resources and delegated authority for every registered service; service qualification dispatch and private fixture materialization | Normal mounted Gateway/Lambda assembly tests and reviewed merge |
| Service integration | Each service flow's integration story | Concrete runtime factory, native adapter and executable qualification driver using the shared contract | Packaged factory and real-entry-point integration tests, reviewed merge |
| Grouped installation | Delivery coordinator and release owners | One reviewed package; plan selected roots together, install, then roll out the selected workers | Source-bound package and Terraform/lifecycle receipts |
| Native acceptance | Each existing service release node's replacement | A real selected Product journey, independent provider readback, retrieval, recovery and owned cleanup | Service qualification and delivery-evidence accepted by the native evaluator |

The shared integration story settles its exported Python interface before sibling
factory work is dispatched. Only that story edits the shared runtime authority
and release workflow. Service owners edit their factory, driver, adapters and
service infrastructure. Necessary additional files remain allowed; these are
coordination boundaries, not file-list failure gates. The coordinator integrates
any genuinely shared fixes and resumes ready flows automatically.

## Runtime and release contract

The existing `l5_services.runtime:factory` builds only Security code review.
Retain it as a compatible entry point, extract reusable resources/authority into
`l5_services.runtime_support` (proposed), and provide a factory per service.
Factories must construct the existing `ExecutionService` with actual adapters
and all required setup, run, repair, event/readback and result-publication
callbacks. An importable factory with unavailable callbacks is incomplete.

The common resources comprise database sessions, signed internal Gateway
transport, Product source reads, artifact storage and the service queue publisher.
The common authority helper derives service and work identity from durable
records, obtains short-lived sessions through the broker, and rejects stale,
foreign, revoked and expired work. It must support service-specific registered
worker identities; removing hard-coded Security checks must not remove scope
checks. Provider credentials never come from ambient worker credentials.

Service-specific assembly uses those helpers without implementing a second
credential platform. Security must support threat models as well as code review.
DevOps must install its persistent-space, event/readback and authenticated native
UI paths. Transform uses the existing isolated executor for finite CLI jobs and
validation; Lambda performs bounded submit/observe steps. Well-Architected uses
the native profile/generation APIs. FinOps must connect the qualified private
console executor to native inquiry and independent billing readback; CE output
alone is not a FinOps-agent response.

The shared release keeps publish, infrastructure install, rollout and native
qualification separate. Add service selection for implemented qualification
drivers and materialize private JSON fixtures inside each job's temporary
directory. A local filesystem path stored as a secret is not a portable fixture.
Missing provider prerequisites must be reported before starting paid jobs.
Workers stay disabled until the selected factory and authorization path are
installed. Repeated service verification should reuse the installed immutable
package where its source and definition receipts are compatible.

## Cost evidence correction

DevOps native task APIs provide task identity/state; the inspected account usage
API provides monthly aggregates, not measured per-task spend. Qualification must
not require a fabricated per-job dollar value. Keep admission allocations,
request/concurrency/time bounds and record the supported usage evidence with
its scope, observation time and coverage. Report unavailable task-level cost as
unavailable; never zero, measured, or a hard AWS spending guarantee. A reviewed
pricing-based estimate is an estimate and must retain its inputs and provenance.
This changes the impossible measurement assumption, not the accepted delivery
budgets or authorization boundary. Update the affected tests and emitter together.

## Acceptance and recovery

ADP is the first real test Product. Runtime configuration must contain no ADP
account, repository, user or Product constants. Existing portability, revocation,
recovery and cleanup criteria remain due at their declared acceptance phase.
Private user sessions and additional fixture Products are live-test inputs,
not reasons to leave executable integration unfinished.

Fresh integration merges must feed fresh release nodes through verified merge
receipts. An issue-body edit or graph file map does not update an existing
execution's release pin. Preserve the old node as superseded after it settles;
replace its final-evaluation references with the new release and retain every
acceptance predicate. Do not mark a flow complete because packages were published,
Terraform applied, or offline tests passed.

Retain native IDs, attempts, source snapshots, costs and uncertainty through
recovery. A provider acknowledgement followed by a failed readback does not
permit blind resubmission. Use native recovery/amendment APIs; do not edit the
orchestration database or reset budgets to recover progress.
