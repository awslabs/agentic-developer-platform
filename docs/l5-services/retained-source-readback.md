# Reading a run's original sources

Release verification and authorized users can read the immutable source captured
for a run after its worker has completed. The public Product API uses current
run and source permissions. It does not resume execution, issue provider
credentials, extend a lease or permit a new provider operation.

All paths start with
`/v1/products/{product}/projects/{project}/services/{service}/runs/{run}`.

| GET suffix | Response |
| --- | --- |
| `/source-manifest` | The run's stored source manifest and snapshot IDs |
| `/source-snapshots/{snapshot}` | The original Product snapshot receipt |
| `/source-snapshots/{snapshot}/manifest` | Exact versioned file inventory bytes |
| `/source-snapshots/{snapshot}/content` | Exact versioned source content bytes |

The caller needs the same current Product, project, run visibility and source
access required to view the run. Service-specific run restrictions still apply.
Snapshot membership, tenant, Product, project, admission delegation and original
source reference must match the stored run. Expired snapshots return `410`;
missing or unauthorized selections return `404`. Integrity changes return `409`.
There is no caller-supplied bucket, object key, role or provider endpoint.

Content reads verify the stored byte count and SHA-256, then recheck current
authorization and snapshot identity before returning bytes. Responses are not
cacheable. These routes supply original source evidence; they do not establish
native-provider success or replace a service's independent result verification.

Worker source capture and execution continue to use the separate internal APIs
and their active work grants. A release driver uses its authorized private
Product session for the public routes and verifies the returned manifest,
receipt and bytes without fabricating an execution lease.
