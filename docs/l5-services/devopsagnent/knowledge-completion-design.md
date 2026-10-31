# Knowledge publication completion — remaining contract

Status: proposed follow-up work, not an installed completion API. Content write
and independent Asset readback leave the original binding operation `waiting`.
They do not prove later native use. The tasks below remain unfinished and must
stay open on the DevOps delivery board.

- [ ] **DA07-K1 — Retain and inspect native-use evidence for the same operation.**
  Add append-only, tenant/Product/project scoped evidence records and a bounded
  owner-readable endpoint. Each record binds the original operation ID, intent
  hash, binding/native-space identity, snapshot ID, source revision/content hash,
  publication effect hash, exact native asset ID/version and mapping version.
  Retain artifact bytes or a trusted immutable artifact reference with digest,
  observer identity, observation time and evidence method. Do not accept arbitrary
  URLs, a summary boolean or the publication worker's own success claim as proof.
- [ ] **DA07-K2 — Verify a new native session and meaningful source use.**
  Record a real session/investigation identity, native agent type, start time after
  the selected publication and an independently observed transcript or task
  result. Match a predeclared, non-secret behavioral assertion to the selected
  source; the expected result must not be supplied in the test prompt. Retain
  versioned Asset content readback before and after the session, and refuse
  acceptance if it changed. For skills, require observed invocation/use of that
  selected skill, because activation alone does not force selection. Missing
  version/session correlation remains a gap, not an inferred pass.
- [ ] **DA07-K3 — Record isolation and revocation evidence separately.**
  Capture a real second principal/Product denial against the selected source and
  a source/native-consent revocation denial before a later ADP provider call,
  retaining the denied scope and provider-call count. Label this as ADP authority
  revocation: it does not prove that already published native content disappeared
  or that existing native sessions forgot it. If acceptance requires native
  removal/deactivation and later non-use, implement and authorize exact owned
  cleanup separately, and collect new-session evidence after that action.
- [ ] **DA07-K4 — Complete the original operation from verified evidence.**
  Add a reviewed completion action with current rightful-owner authorization,
  ETag/idempotency, immutable evidence references and configuration → binding →
  work locking. Require all selected publications to have complete evidence,
  reject mismatched/replayed/foreign/expired evidence and retain original IDs,
  snapshots, effect history and dispatch accounting. Transition only that
  operation to `succeeded`; changing a source/version requires separate explicit
  admission. Native consent/source retention validity at completion must be
  specified independently from authority to perform another native write.
- [ ] **DA07-K5 — Resolve expired authority after an effect starts.**
  Define either explicit read-only continuation over the same retained snapshots
  and native effect, or owner acknowledgement of abandonment that retains asset
  ownership reservations and does not claim cleanup. Missing/expired retained
  bytes cannot be silently replaced. Never-started work already has a supported
  cancellation endpoint; that endpoint deliberately refuses started/unknown
  effects. Do not make ambiguous recovery writable to avoid this gap.

The provider contract supports some of this work today. [Asset APIs][assets]
expose exact asset IDs, versions and content. [Agent instructions][instructions]
are injected at the beginning of a new session; existing sessions retain their
original instructions. [Skills][skills] are selected on demand. These contracts
support version readback and test design, but do not establish a documented
machine-readable session-to-asset-version receipt.

The existing ADP native access boundary can provide a human an authenticated
DevOps Operator Web App session. A human can observe a new conversation or
investigation through that supported entry point and retain its actual native
record/transcript. This proposal does not authorize browser automation. A bounded
manual evidence record must identify who observed it and how; it must not be
relabeled as provider-attested data. Independent review can validate the observed
behavior and artifacts, while unresolved exact version/usage correlation remains
explicit. Any machine collector for native journals must first qualify actual
observed provider fields; do not invent a journal schema.

Existing `qualification_devops.py` and the context selector validate private
release observations and emit delivery evidence. They neither collect the above
knowledge-specific proof nor complete a `sync_knowledge` binding operation. The
same-operation evidence ledger, verification and completion action can be
implemented without inventing provider fields; the native usage parser and
native revocation semantics require the concrete observations described above.

[assets]: https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-managing-assets.html
[instructions]: https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-agent-instructions.html
[skills]: https://docs.aws.amazon.com/devopsagent/latest/userguide/about-aws-devops-agent-devops-agent-skills.html
