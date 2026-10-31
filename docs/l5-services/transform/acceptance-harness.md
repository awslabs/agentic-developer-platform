# Transform acceptance collection

The release driver evaluates the original criteria in
[`acceptance-catalog.json`](acceptance-catalog.json): eight epic criteria,
29 story criteria, 29 scenarios and 15 live checks. The catalog retains the
accepted backlog revision. A successful installed deployment or native job does
not by itself complete this catalog.

`qualify-transform-release.py` and `emit-transform-qualification.py` use the same
collector and evaluator. The release context must match the protected workflow
identity and exact source revision. A private evidence directory holds an
exclusive, append-only journal bound to that context, the original fixture hash
and catalog revision. A restart re-reads evidence for the original selected
results; a changed fixture or workflow attempt cannot reuse the journal.
Each emitted report is retained separately. `qualification.json` is the current
report for the trusted publisher, not an input that can supply pass flags.
Before staging metadata, the publisher reopens the private journal under its
lock and checks the latest preserved report bytes and every claimed collector
receipt. A report document without that journal cannot establish acceptance.

The optional fixture `release_acceptance.installed` contains the existing shared
installed collector's `selection` and `release` pins. It cannot contain verdicts,
collector names, executable code, exported UI facts or manual acceptance flags.
The installed collector records a baseline before original native intent, then
checks the installation after each selected case. An absent baseline cannot be
recreated retrospectively for retained work.

## Installed readbacks

| Observation | Actual reader | Acceptance limit |
| --- | --- | --- |
| Installed artifacts and runtime revisions | Shared manifest, archive, Lambda, Gateway, frontend and CLI collectors | Before/after checkpoints prove unchanged observed artifacts; they do not prove prior-schema compatibility or deployment history. |
| Native refactor and dependency upgrade | Original Product source, native checkpoint, patch reconstruction and detached-check evaluator | Two distinct selected projects, original sources, native sessions and patches are required for EC-03. |
| Durable recovery and publication progress | Scoped SQL run attempts, work rows and result publication receipts | Counters are reported as counters. They cannot prove injected faults, exactly one native effect or later consumer use. |
| Owned scratch absence | Actual installed worker configuration, exact EKS cluster and metadata-only reads for checkpoint-owned Pod, ConfigMap and Secret identities | Reads do not delete resources or fetch secret/configuration contents. A present resource, wrong namespace or unavailable metadata read remains incomplete. |
| Retention after cleanup | Current Product artifact access/content plus independent versioned S3 bytes, followed by the pinned result revision | Both selected cases must retain the original patch and every before/after test log after owned resources are absent. This can satisfy `retained-results`, while full cleanup remains incomplete without adopted-resource and SCM observations. |
| Portability progress | Verified case source references and test policy, paired with installed checkpoints | Repository identity and deployment continuity remain separately required. Unmeasured cost is `unknown`, never zero. |

The ordinary offline scenario validators remain useful regression tests. Their
`live_qualified: false` results cannot be promoted into live acceptance by wrapping
them in a reader interface. An API-shaped UI payload or an arbitrary Python
adapter cannot substitute for an authenticated human observation.

## Original evidence still required

The report retains every original incomplete row and gives an action for each
unobserved epic. These are implementation or observation tasks, not flags an
operator can override:

* EC-01 requires compatible schema history, a current qualified provider/executor
  and both ready and missing-input Product configuration observations.
* EC-02 requires observed hostile/foreign source and credential denials plus the
  installed isolation controls.
* EC-04 requires the bounded original lost-ack, restart, replay, stale-result and
  cancellation trace, with independently sampled native-effect identity/counts.
  Existing attempt and work snapshots are insufficient; they cannot reconstruct
  faults that were never recorded.
* EC-05 additionally requires independent adopted-resource preservation and SCM
  before/after observations. A Kubernetes absence receipt proves only the exact
  recorded scratch resources.
* EC-06 requires the actual UI, CLI and MCP journeys, a recurring occurrence and
  separate SCM authorization. UI/SSO observations must come from a human; this
  driver performs no browser or console automation. The current driver has no
  receipt-upload or external fact-supply bypass.
* EC-07 requires consumer acknowledgements, a later entitled task using the
  contribution, and foreign/revoked reuse denials.
* EC-08 requires two independently identified non-ADP repositories with different
  test configurations, continuous deployment evidence, and complete retention,
  cleanup and actual/unknown cost observations on the same artifacts.

Per-case read failures preserve successful native verification and continue
collecting the other original case. Safe actions identify the failing collection
stage. Raw provider responses and credentials are not copied into public report
diagnostics. No failed read authorizes replacement native work.
