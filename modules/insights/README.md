# Engineering Insights

Engineering Insights is an independently deployed module. Its emitter and distiller
services, evidence schemas, deployment infrastructure and CI live here rather than
in the gateway. The gateway may expose only the bounded data owned by the gateway.

The service implementations belong to the separate emitter and distiller stories;
this module initially establishes their deployment boundary. No Insights resources
are provisioned by an agent or by pull-request CI. Platform administrators apply
the one-time runner permissions before the first deployment.

The [lineage v2 contracts](schemas/README.md#requirements-and-test-analytics-v2)
add story/criterion revisions, coverage mappings, distinct test definitions,
pack runs, planned instances, results and acceptance assessments. The proposed
initial query path uses S3 snapshots/JSONL, curated Parquet and bounded DuckDB
workers. Schemas and offline validation exist; issue ingestion, Parquet
publication, DuckDB services and acceptance evaluation are not implemented by
this contract change. Existing v1 delivery records remain supported.

The bootstrap policy grants no IAM writes or `PassRole`. Before enabling the
pipeline, the operator must bootstrap and admit the exact emitter and distiller
roles with reviewed permission boundaries through `platform/automation-infra`.
Supply those two role-to-boundary inventory entries as a JSON object in the
protected environment variable `ADP_INSIGHTS_ROLE_BOUNDARIES`; local operator
runs use `TF_VAR_deployment_role_boundaries`. Terraform retains each boundary
and rejects absent or incorrectly targeted entries. This configuration does not
grant admission: the platform's operator-owned policies remain authoritative.

The deployment entrypoint is `deploy.sh`. It supports `--infra`, `--emitter`,
`--distiller`, `--verify`, `--plan` and policy-only `--bootstrap-ci`. Use a
confirmed account, region and protected deployment identity; application
image stages require immutable digests. CI only validates offline and never
provisions AWS resources. See the [architecture and operator handoff](../../docs/engineering-insights/architecture.md)
for permission setup, machine identity registration, live checks and recovery.

The engine's health adapter verifies the complete namespace network-policy set,
including exact DNS and gateway selectors and ports. HTTPS egress must include
the regional S3 prefix list and the target VPC's private STS interface addresses;
additional destinations must fit GitHub's published API ranges. The registered
verification identity needs read access to namespace network policies and EC2
`DescribePrefixLists`, `DescribeVpcEndpoints` and `DescribeNetworkInterfaces`.
When additional destinations are configured, verification reads the public
`https://api.github.com/meta` endpoint without credentials. Missing or unreadable
destination evidence, unexpected policies and broader grants block health
evidence rather than being accepted. These checks do not provision resources or
establish live network connectivity.
