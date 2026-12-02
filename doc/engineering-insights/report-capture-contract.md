# Capturing retained CI reports

This is the missing report-input part of #10211 under #10182. #10210 owns the
existing durable upload-session and raw-object admission boundary. Both use
`modules/insights/schemas/report-evidence-v1.json`; there is one upload service.

The selected Product source and actual job supply the expected tenant, Project,
connection, commit SHA, run, attempt and job identity. The report adapter compares
those values with the producer metadata before parsing. It reads retained local
artifact bytes, never an arbitrary URL or storage bucket. Other authorized
producers can call the same adapter with their native job binding.

| Input | Captured observation |
| --- | --- |
| JUnit XML | Selected tests, observed outcomes and failed/passed retries; selected tests absent from the report stay unrun |
| Cobertura XML | Measured covered/valid source lines |
| coverage.py JSON | Measured covered lines and statement denominator |
| LCOV | Distinct source-line hits, including repeated source sections |
| SARIF 2.1.0 | Reported finding counts by severity; no inferred quality-gate decision |
| Gate-decision JSON | Explicit gate ID and decision, bound to the actual run/job/attempt/SHA; no ADP story acceptance |

Every supported descriptor contains `format`, `artifact_id`, `version_id` and
`sha256`. The source-evidence extension retains that descriptor, job identity,
parser version and the producing tool/version/configuration revision. Existing
source-evidence inputs remain supported. JUnit-derived definitions identify the
report artifact as their source; they do not invent repository file locations.

The parser accepts at most 16 MiB per report and bounded result/line populations.
It refuses XML DTDs/entities and does not extract archives. Missing, expired,
unsupported, mismatched or malformed reports produce named gaps with no invented
test outcomes or coverage. A measured zero denominator remains an explicit
unknown percentage. Code coverage is never labelled requirements coverage.

## Existing publication path

`publish_ci_evidence.py publish-report REPORT --metadata METADATA` uses the
existing CI environment and Product-bound admission configuration. The metadata
contains the source-evidence context, explicit test selection where applicable,
`job_id`, a typed `report` descriptor, and `tool` with `name`, `version` and
`config_revision`. The CLI checks this against the current workflow identity;
the generic adapter accepts equivalent independently resolved native identities.

The publisher declares the normalized JSONL and verified raw report as objects
in the same existing upload session. It uploads only to the returned indexed
Project/session destinations, finalizes, and reads the committed receipt back.
Identical publication uses the same idempotency key; a corrected report version
gets its own revision. Neither disabled admission nor a denied publication deletes
the retained source file. Unusable bytes are not uploaded as valid report objects.

This adds no deployment target, IAM grant, scheduler, or source credential path.
Live availability still depends on the selected source retaining the report and
the deployment's existing Insights enablement and source grants.

## Verification

`tests/test_report_evidence.py` uses frozen XML, JSON and LCOV bytes to verify
actual parsing, scope/SHA denials, explicit gaps, retained retry history, lineage
schema compatibility, publication byte identity and artifact retention on denial.
The existing capture suite remains a compatibility check. The Insights evidence
runner requires the principal report tests to be discovered and pass; skipped or
missing report cases cannot produce a successful report result.

The source-to-storage integration is checked against #10210's mounted admission
routes and durable sink before claiming the combined report handoff complete.
