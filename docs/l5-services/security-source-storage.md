# Security source storage

Security uses two independent storage boundaries:

| Storage | Terraform root | Access |
| --- | --- | --- |
| Immutable Product snapshots | `modules/L5-services/infra/source-snapshots` | Gateway captures and reads exact versioned objects under `products/source-snapshots/`. Workers read them through the authorized Product API. |
| Native Security source archives | `modules/L5-services/infra/security-sources` | A dedicated service role trusts the exact ADP-created agent space and reads its dedicated source prefix. |

Both roots enable S3 versioning, encryption, public access blocks and retained
buckets. Keep their state and deployment-specific input files private and
separate from the gateway/platform state. Do not commit generated plans or state.
The native root consumes the original ADP setup identity; it does not create or
replace the agent space.

The Product snapshot root publishes the bucket name to
`/adp/<environment>/gateway/product-source-snapshot-bucket`. Gateway Deploy reads
that setting into `PRODUCT_SOURCE_SNAPSHOT_BUCKET`. Provision storage before
rolling out the setting, and wait for every gateway replica to finish rolling
before submitting repository captures. Background capture workers run in each
replica and require the same storage configuration.

After provisioning, verify versioning and gateway get/put permissions, complete
the gateway rollout, and submit through the Product Security API. Admission
captures sources before native execution. A first worker read atomically binds
the child delegation only after the gateway verifies the exact admitted run,
current parent authorization, selected source and live work lease. Subsequent
reads continue to check the same authorization and fencing rules.

Check the retained preparation and run state after an interruption. Reuse the
original idempotency key while preparation is active. A failed preparation does
not establish that a native assessment ran; inspect its cause and any run record
before creating a new submission.
