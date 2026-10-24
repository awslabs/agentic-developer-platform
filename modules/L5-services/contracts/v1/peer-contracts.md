# Peer and worker interfaces

These are **proposed integration contracts**, not available endpoints. SA02 owns
the broker/Product verifier with the identity owner; SA11 and #8149 own Context
admission, reads and invalidation. Peer agreement and implementation remain named
integration prerequisites. Domain schemas are in [schemas.json](schemas.json).

## Credential transport

`POST /internal/v1/l5/credential-session` accepts `CredentialSessionRequest` only
over the existing identity-verified internal route. Authenticate the registered
Lambda service independently of the submitted delegation/operation references.
Check the active `Delegation`, tenant/Product/Project, connection ownership and
workspace delegation, allowed capability/action/source, current run/setup attempt,
lease fence and binding generation. A stale/revoked grant never refreshes a session.

Success is `200` with transient `{access_key_id, secret_access_key, session_token,
expires_at, provider_identity, delegation_revision, operation_id, attempt_id}`;
all strings except the revision integer and typed `ProviderIdentity`. Only the
authenticated worker receives this; no logging, persistence in L5 rows/queues,
public client response or artifact export. Reuse `assume_bound_role` after verified
binding, and verify selected account/role via STS before target effects. Errors
use `Error`: 403 delegation denied, 409 stale attempt/fence, 503 selected connection
unavailable. Retry refresh only through this path, never ambient credentials.
The machine schema is `CredentialSession`; it has no example credential values.

Product access uses existing current/revision/source/change routes through the
same verified service identity plus stored delegation reference. Headers can carry
an opaque reference, not authority; the server retrieves and verifies it. Preserve
current Product source filtering and 410 revision expiry. No Profile SQL in Lambda.

## Context contribution and read proposal

| Operation | Request → response | Semantics |
|---|---|---|
| `POST /internal/v1/context/l5-contributions` | `Contribution` → `{receipt_id, contribution_id, admitted_schema, consumer_revision, record_refs}` | Verified producer + current delegation, `Idempotency-Key` = result/version/destination/schema. Return 201 only after durable admission; replay returns same receipt. Changed payload under same key is 409. |
| `GET /internal/v1/context/l5-contributions/{contribution_id}` | authenticated ID → same durable receipt | Recover lost acknowledgment; do not infer admission from a transport timeout or unrelated Context record. |
| `POST /internal/v1/context/l5-contributions/{contribution_id}/invalidate` | `{source_refs, invalidation_watermark, reason}` → `{receipt_id, applied_watermark, record_refs}` | Monotonic watermark, current verified revocation authority. Duplicates idempotent; older watermark cannot restore derived visibility. |
| `POST /v1/products/{product_id}/projects/{project_id}/context/query` | `{topic, source_refs, max_records, required_freshness_seconds}` → `{snapshot_ref, record_refs, evidence_refs, gaps, observed_at}` | Proposed #8149 shared query, not an L5-owned endpoint. Current reader/source visibility, bounded response (1–100 records), attributable Security claim/evidence refs, no private-count leakage. |

Reference arrays use the six-field `RecordRef`; evidence uses `ArtifactRef`;
timestamps use `Instant`; watermark/revision values are positive integers (initial
invalidation watermark may be zero). IDs are bounded strings as in `Id`; reasons
and topics are at most 1,000 characters. All objects reject additional fields.
Use non-enumerating 404, 410 expired revision and 503 unavailable consumer/schema.
No silent fallback to an ungoverned knowledge write.
Machine definitions are `ContextReceipt`, `ContextInvalidation`,
`InvalidationReceipt`, `ContextQuery` and `ContextAnswer` respectively.

Context's existing snapshot v1 **business contribution** type is not an assessment
record. The producer envelope retains Security evidence while #8149 implements a
versioned admitted representation. Record that representation in `admitted_schema`;
unsupported versions fail closed. Do not claim publication or EC-07 until the
consumer receipt and a later authorized query are observed. Revocable private
publication stays disabled until invalidation/read fencing is implemented.

## Worker adapter signatures

All methods return bounded `AdapterOutcome` plus operation-specific immutable
references; errors are structured and contain no credentials or raw provider logs.

| Method | Typed input | Required output / side-effect boundary |
|---|---|---|
| `capabilities()` | locked SDK/service-model revision | Supported actions, Region constraints, source/size/cancellation limits; unsupported is explicit. |
| `check_binding(binding, configuration, session)` | `Binding`, `Configuration`, verified transient session | Source/role/eligibility readback; no provider create. |
| `prepare_binding(operation, configuration, session)` | `Operation`, `Configuration`, session | Native setup references and ownership receipt; persist attempt before effects. |
| `reconcile_setup(operation, session)` | Original operation/attempt identity | Unique native match or outcome_unknown; no second create. |
| `materialize_inputs(run, source_client)` | `Run` and authorized pinned-source API client | Sealed `Manifest`/artifact refs; no repinning or provider start. |
| `submit(run, manifest, attempt, session)` | `Run`, `Manifest`, durable attempt/fence | Native job ref or definitive_failure/outcome_unknown; static-mode constants enforced. |
| `reconcile_submit(run, attempt, session)` | Original attempt/source hash/token | Unique native identity or unknown; never new start. |
| `observe(run, session)` | Persisted native identity and scoped session | Current native state, next due time, deadline/cancel support. |
| `collect(run, manifest, session)` | Exact completed native job | `Result`, paginated `Finding` artifacts and completeness/validation/cost. |
| `cancel(run, session)` | Cancel intent and current authorization | Native stopped proof or unsupported/unknown; local cancellation is not proof. |
| `cleanup_owned(binding, operation, session)` | Owned-resource receipt and current cleanup grant | Native absence or retained failed work; linked/customer resources untouched. |

Work queue envelope is exactly `{schema_version:"1.0", work_id, generation}`.
The SQL work row contains the authoritative entity/step/scope/attempt reference;
worker re-reads it and acquires a lease fence. No credential or source bytes in
the queue. Additive envelope changes require backward-compatible consumers;
breaking changes require a new queue schema and a drain/dual-reader rollout.
