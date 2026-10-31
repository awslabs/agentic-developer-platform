# Explicit knowledge publication admission

The shared `startBindingOperation` API accepts the DevOps-only `sync_knowledge`
action. Saving configuration does not publish native assets. The current runtime
retains this operation as `blocked`, with `knowledge_worker_unqualified` and a
specific `next_action`; it does not enqueue the blocked work or request provider
credentials. A worker guard also rejects accidental dispatch before authorization.
This source slice establishes admission, not production publication qualification.

The selected `devops.knowledge_policy.publications` contains one explicit entry
per `source_refs` reference: `source_ref`, `kind`, `scope`, `active` and
`native_metadata`. Only the documented skill and instruction mappings in the
[native contract](native-knowledge-contract.md) are accepted. Publication requires
`product_team` visibility, manual refresh and between one and twenty unique
sources. Instructions require an explicit native agent type and remain active.
Private publication, generic context mapping and automatic refresh remain
unqualified. An empty list never requests deletion. Cleanup is not part of this
action, and the accepted removal set is explicitly empty.

The Product configuration owner reviews the existing `delegation-scope` API with
`for_control=true`, `control_action=devops_knowledge_publication` and the exact
ready `binding_id`, then uses the existing delegation API to record bounded
consent. This grant records publication and source capture/read operations. It
does not grant `credential:session`, native UI access or task execution. Current
Product membership, configuration, connection, binding revision/generation and
the exact normalized publication selection are checked again on use.

The binding-operation body includes `action`, `configuration_revision`,
`binding_id`, `binding_revision` and `binding_generation`. The latter two identify
the current binding before the operation. Standard `Idempotency-Key` and the
binding's quoted `If-Match` ETag are required. A successful admission advances its
revision/generation atomically while preserving readiness for other capabilities.
Same-key replay returns the original operation and never recaptures the sources;
a changed payload conflicts. A second unresolved knowledge operation for the
same binding is rejected and identifies the retained operation.

Before capture, an immutable admission preparation retains the selected scope,
request hash, source references, byte/file bounds, original configuration and
policy hashes, binding/native identity, connection revision and current consent
identity/revision/expiry. The existing Product capture boundary checks each
source's entitlement before and after connector I/O. The final setup intent
retains the exact original snapshot IDs, versioned content and manifest hashes,
mapping version and targeting. No worker repinning or content read is authorized
by this addition. Source count is bounded at twenty, capture at 1 MiB per source,
and instruction admission at 25,000 bytes. Retention is bounded by the original
consent expiry.

The remaining worker/broker slice must consume only these admitted snapshots,
recheck current source rights and consent, enforce lease and binding fencing at
each native effect and receipt, reconcile uncertain writes on the original asset,
and provide exact owned cleanup. It needs a separate narrow native asset broker
purpose; the capture grant cannot be reused to obtain provider credentials. An
explicit continuation must preserve the admitted source set and original
operation. Until that path is installed and qualified, reconciliation returns the
same actionable gap without dispatch. Live acceptance still requires later
native use, changed behavior, revocation and cross-Product evidence.
