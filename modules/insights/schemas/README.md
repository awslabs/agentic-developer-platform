# Engineering Insights lineage schemas

`lineage/v1/` is the reusable JSON Schema Draft 2020-12 contract for the five
W1 records, the section 3.0 shared envelope and the section 6.1 quarantine
envelope. Each record references `envelope.schema.json`; consumers should load
that sibling when validating a record. `schema_version` must be `1.0`.

Install `requirements.txt`, then run `python modules/insights/schemas/validate.py`
from the repository root to validate exactly the five shipped fixtures. To
validate a separate record, run
`python modules/insights/schemas/validate.py --schema story /path/to/record.json`.
The CLI exits nonzero and identifies invalid or missing fields. To import from
Python, add this directory to the import path, then use
`validate.load_schema("story")` and `validate.validate_record(record, "story")`.

Run `python modules/insights/schemas/check_traceability.py` to check every schema
property against its designated section in the lineage design. The check prints
the source row for each field and fails for undocumented fields, including fields
documented only for another record type. Quarantine's `reason` maps to the section
6.1 prose requirement. Insights CI runs this check alongside fixture validation
and also runs when the source design document changes.

The fixtures illustrate public closed story #7061 and merged PR #7062. The
story title, PR number, merge time, commit SHA and passing CI job are drawn
from that public history. Scope, connection, ingestion time and execution task
IDs are fictional. The deployment is **synthetic**: the PR's rollout jobs were
skipped, so it is not evidence of a real deployment. The test-run fixture is a
representation of the passing CI job, not an individual JUnit test attempt.
None of these examples are valid evidence of live acceptance or access grants.
