# L5 result reuse capabilities

Product understanding reuses the existing Context admission receipt. The admitted
summary and references are evidence **about** an owning service's result, not a
new assessment, a provider memory export, or permission to read that service.
Current Product, source, and (when applicable) task authority must be checked
again before each detail read and before the response is released. The result's
native revision and receipt are retained; incompatible revisions stay distinct.

| Publication kind | Admitted summary | Owning-service detail | Additional export |
| --- | --- | --- | --- |
| Security | Findings, validation, evidence references | Scoped result read | Existing scoped artifact API only |
| DevOps | Selected findings and qualified topology status | Scoped result read | Native topology/memory unavailable unless the existing producer verified and supplied a qualified content reference; this adapter does not export it |
| FinOps | Cost inquiry and evidence references | Scoped result read | Existing scoped native-answer API only |
| Transform | Goal, result and retained references | Scoped result read when reader is ready | Existing scoped retained-artifact API only |
| Well-Architected | Source-only recommendations and limitations | Scoped result read when reader is ready | No owning-service artifact export |

“Scoped result read” means the owning service's supported `GET /results/{result_id}`
interface, after native Product/run authority checks. It does not imply that
the detail is currently available. Existing artifact and answer interfaces have
their own authority and limits; this adapter does not fetch, cache or synthesize
their contents. In particular, an unverified DevOps topology or native asset is
reported as `unavailable`, not as reconstructed provider memory.

For an authorized human Product reader, `GET /agent-context/products/{product_id}/understanding/l5/{contribution_id}/service-read`
compares the admitted Context projection with the owning-service result read.
Matching native revisions share one entry with separate `publication` and
`service` summaries; distinct revisions have separate entries. A supported but
currently unreadable detail has `detail_status: unavailable` and retains only
the admitted summary. A revoked or unauthorized publication yields no result.
Responses are never cached. This comparison does not grant artifact downloads
or task-use receipts.

An authorized human task owner can request a controlled later-task use through
`POST /agent-context/products/{product_id}/understanding/l5/{contribution_id}/tasks/{task_id}/use`
with an empty body or `{}`. Gateway verifies the actual later task, reads the
admitted result, and records an idempotent usage receipt with the existing
Context consumer. The response includes comparison readback and the native
task/actor/result citation. This is not a new assessment endpoint, a general
agent credential, or proof that a deployed later task consumed the result.
