# Retained DevOps recovery readback

`GET /v1/products/{product_id}/projects/{project_id}/services/devops/runs/{run_id}/recovery-state`
returns existing SQL recovery metadata for an ADP-submitted DevOps run. The
response uses the same `run`, `attempts`, `work` and `publications` envelope as the
Security recovery export. The existing route's legacy OpenAPI operation ID is
unchanged. Responses are marked `Cache-Control: no-store`.

The caller must be the current human Product owner with a valid access JWT and
current source, connection, binding and delegated capability authority. The
run must match the requested tenant, Product, project, configuration revision
and binding generation. Authority is checked before and after collection;
changed access returns `404 not_found` without recovery records.

The export preserves original attempt IDs, idempotency tokens, input hashes,
first fences, work IDs, generations, fences and publication identities. It
includes both Product Context and Engineering Insights publication metadata.
Prepared provider requests, publication payloads, worker identities and raw
worker errors are excluded. Reads neither claim work nor alter attempts,
leases, schedules, results, setup operations or native jobs.

The complete response is bounded to 8 MiB, 8,192 work rows, twenty attempts and
twenty publications. The work bound accommodates the canonical 2,880-poll limit
and its separate 2,880-check submit reconciliation phase, plus lifecycle work.
Exceeding a bound returns `409 recovery_readback_incomplete` with the relevant
limit; records are never silently truncated or filtered to fit. Such histories
require a reviewed larger or paginated export, not deletion or a new run.
Two ordered SQL reads must agree;
concurrent changes return `409 recovery_readback_changed`. Retry the same GET
after the existing work settles. A successful read proves retained metadata,
not that recovery ran or that a native result is qualified.

This is one prerequisite for WA07/AC-01 and WA07/SCN-01. Installed Gateway
deployment and original before-transition, after-transition and after-recovery
observations remain required. The compatibility collector reads this complete
four-key envelope twice and compares it with the exact selected run, result,
scope and human reader. Its DevOps recovery read uses the 8 MiB streaming and
compact serialization bound while ordinary reads retain 64 KiB. Compatibility
checkpoints have a separate 9 MiB journal bound so long histories can be retained
without truncation. Original checkpoints without DevOps recovery remain readable
and incomplete; later observations never fill that historical gap.
Imported native runs, setup history, old CLI/MCP/UI journeys, worker/repair
transport, an actual rollback/recovery receipt, Product-origin linkage and native
acceptance remain outside this export. Preserve original board IDs and evidence;
do not manufacture missing historical checkpoints or restart native work to
substitute for them.
