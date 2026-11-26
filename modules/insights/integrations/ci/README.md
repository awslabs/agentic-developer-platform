# Retained CI report completion hooks

These hooks send reports already present on the CI runner through the Insights
publisher and its existing upload-session admission boundary. They do not fetch
remote artifacts. Publication requires a broker-authorized Product, Project and
source-connection scope; keep `INSIGHTS_CI_PUBLISH_ENABLED` off until the owner
configures that delegation and the private `INSIGHTS_CI_TOKEN`. The hook derives
provider, repository/project ID, run, job, attempt and commit from the runner,
not from report metadata. GitLab retries receive new job IDs; their attempt is
one for each job. Missing source bytes with existing metadata become an explicit
`report_missing` gap, never an invented passing result.

For one report, provide a local report path and a JSON metadata path to the
GitHub composite action or the GitLab `after_script` template. The metadata
contains the source scope (`tenant_id`, `project_id`, `source_connection_id`),
`source_revision`, `policy_revision`, `subject_sha`, `run_id`, `run_attempt`,
`job_id`, `produced_at`, `test_source_time`, `selection`, a `tool` object with
`name`, `version` and `config_revision`, and a `report` descriptor with
`format`, `artifact_id`, `version_id`, and SHA-256 `sha256` of the retained bytes.
Supported formats are JUnit, Cobertura, coverage.py, LCOV, SARIF,
gate-decision and [causal incident reports](../../dora.md#publishing-incident-evidence).
Source-owned metadata must agree with the current runner and
broker delegation. The Insights workflow creates JUnit metadata from its
retained pytest output and admits it only after the retention step on authorized
dispatch.

For multiple reports in one job, supply a local JSON manifest (at most 16
entries and 64 KiB) to the GitHub action's `manifest` input or set GitLab's
`INSIGHTS_CI_REPORT_MANIFEST_PATH` to that file:

```json
[
  {"report": "/tmp/example-tests.xml", "metadata": "/tmp/example-tests.json"},
  {"report": "/tmp/example-coverage.xml", "metadata": "/tmp/example-coverage.json"}
]
```

The paths are local to the producing job. A retry republishes each report with
its original descriptor, version and digest; do not regenerate timestamps or
claim new test outcomes to make a retry succeed. The GitHub action is meant for
an `if: always()` step after retaining the bytes; a failed publication fails
that step without changing earlier test outcomes. GitLab jobs can include
`gitlab-ci.yml` and extend `.insights-ci-report-publication` with their source
`INSIGHTS_CI_REPORT_PATH` and `INSIGHTS_CI_METADATA_PATH`, or set the manifest
path instead. The template defaults to disabled and records `admitted`,
`failed`, or `disabled` in an always-retained status artifact. GitLab's
`after_script` does not change the source job exit status; jobs with an existing
`after_script` must combine their commands explicitly rather than replace it.
