# WA01 qualification — revision 1

This is an offline model record and **planned** private procedure for #9098,
not evidence of eligibility or source ingestion. No AWS calls, resource creation
or purchases were made for this record. Only the admitted operator, with WA07's
private eligible/ineligible fixtures, can perform live qualification. Keep all
account, role, resource and raw response identities in authorized private evidence.

## Model and documentation baseline

| Source | Revision and limit |
|---|---|
| Local botocore service model | `wellarchitected/2020-03-31/service-2.json.gz`, botocore `1.43.120`, SHA-256 of **decompressed bytes** `bcba9531f89a168c5fa4f725bea65f8fab67d021f5aa201d6c89b6e9e814fceb` (inspected 2026-10-27). Project pins `1.43.119`; recheck the release model at integration. A model does not prove a live feature is available. |
| [Official model revision](https://github.com/boto/botocore/blob/3d3e64b320672d27f348375a1b4620a5625e25d8/botocore/data/wellarchitected/2020-03-31/service-2.json) | Source referenced by accepted design. Before activation, pin dated current AWS documentation for Support prerequisite, region, source formats/limits, role trust and readback. None of those are established by the model. |

## Capability qualification table

`unknown` blocks the affected capability; denied IAM is **not** missing Support.
Profile readback does not prove that source bytes were consumed.

| Check / affected capability | Model observation | Authorized private procedure and evidence | Status |
|---|---|---|---|
| Identity, Support and region / setup and generation | Agent APIs exist, but no Support tier or eligible region is established. | For each admitted fixture, run `adp-cred assume --service aws --label <approved-label> --exec aws sts get-caller-identity` and compare **both account and exact role**. Use that connection for read-only `ListAgentProfiles` and `GetAgentProfile` on authorized identities. Record region, dated official Support/region docs, redacted positive/negative native responses and error codes. `AccessDenied` means denied/unknown eligibility, not missing Support; successful List/Get does not prove generation eligibility. | unknown: fixtures and native responses unverified |
| Source-only profile / no resource inspection | Create requires pillars, execution role and aggregation; Get exposes optional eligibility flags and `fieldErrors`. | Only after separately authorized owned setup: require `aggregationConfiguration=[]`, admitted role and five supported pillars; read back exact profile, aggregation, role, scheduled flag and field errors. Absent flags are unknown, not false. Do not mutate adopted resources, enable schedules or grant discovery. WA07 checks owned-only cleanup/cost. | unknown: no setup authorized |
| Pillars / review scope | `COST_OPTIMIZATION`, `SECURITY`, `RESILIENCE`, `PERFORMANCE`, `OPERATIONAL_EXCELLENCE`; scope requires pillars. | Qualify `types=[ARCHITECTURE]`, selected pillars and goals against native readback before activation. | model-only; native unknown |
| Source format, size and role trust / source-only activation | `additionalContext` is an untyped `Document`; model gives no accepted archive schema, byte/file/uncompressed limits, S3 version behavior or trust principal. | Pin immutable source identity and independent byte hash. Verify dated official limits, exact wire format, provider S3/KMS read trust and native source-consumption evidence with approved fixture; upload/Start alone is insufficient. No unrequested resource creation or inspection permission. | unknown: activation blocked |
| Start response and read consistency / safe recovery | Start has no `clientToken`; List/Get generation exist, Stop generation does not. | For separately admitted paid work, pin original profile/name/request hash/model/time; disable SDK mutation retries. After a lost response, list **all pages**, Get candidate identity/scope/time and measure readback delay. Zero matches are not no-effect proof; multiple/unverified matches are outcome-unknown. Local timeout does not cancel native work; no blind re-Start. | model-only; native uniqueness unknown |

## Manual SCN-01 evidence and disposition

For each admitted private fixture, record approved scope/budget, selected account
and exact role, region, SDK/model and official-doc revision, request digest,
redacted positive/negative responses, profile/generation/source readback, and
independent resource/cost and owned-only cleanup disposition. Publish only
sanitized immutable references and a classification (`eligible`, `ineligible`,
`denied`, `unknown`, `unsupported`) with exact blocked capability. Stop an IAM-
denied probe rather than labeling it ineligible. Unknown/adopted resources remain
untouched; reconcile the original intent before retry or cleanup. SCN-01 remains
manual/not-run until native fixtures and independent readback are available.

## Catalog mapping and shared-operation parity

As checked against the issue #8683 body and its available comments on
2026-10-27, no authoritative Module or Feature ID mapping was verified for
`well_architected` / `architecture_review`. The WA01 story and accepted backlog
also mark both mappings **unmapped**. This is a scoped block on dependent
catalog registration and dispatch, not on independent offline input validation.
PranavSharma1000 and WA01 must supply the authoritative IDs and resolve them
with #8683 before dependent dispatch; do not guess IDs or add platform constants.

The new variants reuse the existing 33 shared operations rather than adding a
second control plane. The operation matrix, OpenAPI paths and MCP declarations
must agree on operation IDs and declared input/output schema names. A matching
matrix is contract evidence only: installed gateway/worker and live provider
access remain separately qualified by WA07.
