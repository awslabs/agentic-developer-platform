# Gateway metric delivery: scoped verification and rollback

Use this procedure for issue #7035 (SCN-01 / AC-01) **after** a named operator
selects and authorizes an existing deployment and live-validation owner. A
published PR, a successful local EMF write or an IAM simulation is not proof of
CloudWatch delivery. Do not run probes against an unverified account or create a
validation service. Keep all target details and raw evidence in an access-controlled
operator store, never in this repository, PR comments or public logs. The names
`ADP/Gateway` and `ADP/UnrelatedExample` below illustrate an allowed and unrelated
namespace; neither selects a deployment.

## Identify the writer before changing permissions

1. Privately record the approved target, revision, region, producer, collector
   configuration, actual writer identity, intended namespace and metric name,
   permissions boundary/SCP context, rollback revision and protected evidence
   destination. Confirm the deployed revision before beginning. Obtain an
   operator connection with read and simulation permissions, and a **separate**
   approved connection to the actual producer identity if a direct API denial
   test is required. Do not substitute a similarly named role or ambient AWS
   credentials. If either identity or the collector path is unknown, stop the
   IAM/probe step and collect private attribution first.
2. For gateway EMF, [`metrics.py`](../../modules/gateway/src/shared/metrics.py)
   writes `ExporterEmitAttempt` without dimensions in the `BedrockGateway`
   namespace to pod stdout. The [platform observability addon](../../platform/infra/modules/eks/main.tf)
   configures CloudWatch agent and Fluent Bit with a collector role and an AWS
   managed policy. Trace the selected pod, its log stream, extraction/collector
   configuration and the *actual* collector identity. Do not grant
   `cloudwatch:PutMetricData` to the gateway pod merely because a metric is
   missing; EMF extraction may be a log delivery problem.
3. Direct CloudWatch API writers are different: the
   [pricing fallback](../../modules/gateway/lambda/shared/pricing_fallback.py)
   sends `UnknownModelPricing` to `ADP/Gateway`, while
   [other gateway paths](../../modules/gateway/src/admin/cognito_claims.py)
   can publish their own namespaces. Verify the invocation and deployed role;
   the [pricing](../../modules/gateway/infra/modules/budget-lambda/iam.tf) and
   [tick](../../modules/gateway/infra/modules/orchestration-tick/iam.tf) policies
   show the source precedent: only `cloudwatch:PutMetricData`, `Resource = "*"`
   (this action has no metric resource ARN), and `StringEquals` on
   `cloudwatch:namespace`. They are not evidence that another role has access.

## Run one bounded, private observation

The following commands run on the **operator's private terminal**, with `aws`
and `adp-cred` available. Supply `READ_AWS_LABEL`, `REGION`, `NAMESPACE`,
`METRIC_NAME`, `WINDOW_START` and `WINDOW_END` from private configuration;
use UTC ISO-8601 times spanning the approved probe, a 60-second period and a
window narrow enough to exclude unrelated runs. For EMF use the dimensionless
`ExporterEmitAttempt`; for a direct writer use its actual name and dimensions.
The command below queries a dimensionless metric; if the selected writer adds
dimensions, include its matching `--dimensions` from private configuration.
Do not copy command output into a public report. Verify the returned account
and **exact** assumed role against the approved target before the next command.

```sh
adp-cred assume --service aws --label "$READ_AWS_LABEL" --exec aws sts get-caller-identity
adp-cred assume --service aws --label "$READ_AWS_LABEL" --exec aws cloudwatch get-metric-statistics \
  --region "$REGION" --namespace "$NAMESPACE" --metric-name "$METRIC_NAME" \
  --start-time "$WINDOW_START" --end-time "$WINDOW_END" --period 60 --statistics Sum
```

Record a baseline first. Trigger **one** approved controlled request or writer
event in the verified deployment, privately record its UTC start/end and
revision, and compare datapoints in the new window with baseline rather than
accepting historical data. Poll the same query at most six times, 30 seconds
apart (at most three minutes); no new datapoint, unexpected namespace,
collector errors or a denied write is a failed/incomplete check, not an empty
success. A CloudWatch datapoint proves arrival, not that every event was
delivered. For gateway EMF, use the platform-admin-only
`/admin/diagnostics/export-health` route to compare process-local attempts,
failures and last-success time for the selected process, if reachable. A local
success without a datapoint calls for private log-stream, EMF extraction and
collector investigation; don't assume an IAM denial. Never publish raw pod
logs, tokens, request or tenant identifiers, SQL or diagnostic connection URLs.

## Verify least access on the actual direct writer

Only when tracing shows `PutMetricData` is the denied action: compare the
deployed policy on the **actual** producer role to its intended namespace;
check boundary, session policy and organization guardrails too. A candidate
change must constrain `cloudwatch:PutMetricData` with
`cloudwatch:namespace = NAMESPACE` and must not add `cloudwatch:*`, wildcard
services or a grant to unrelated roles. An operator reviews and applies only
that scoped change through the authorized manual infrastructure workflow.
Do not use this direct-API procedure to assert namespace isolation of the
log/EMF collector unless its actual delivery action supports that condition.

With `PRODUCER_ROLE_ARN` and `UNRELATED_NAMESPACE` from private configuration,
the operator's read connection can first *screen* both decisions. Set
`UNRELATED_NAMESPACE` to an approved fictional negative-test value distinct
from the deployed allowlist. IAM simulation is not the final effective-policy
oracle; record missing context, boundaries and organization restrictions.

```sh
for namespace in "$NAMESPACE" "$UNRELATED_NAMESPACE"; do
  adp-cred assume --service aws --label "$READ_AWS_LABEL" --exec aws iam simulate-principal-policy \
    --policy-source-arn "$PRODUCER_ROLE_ARN" --action-names cloudwatch:PutMetricData \
    --resource-arns '*' \
    --context-entries "ContextKeyName=cloudwatch:namespace,ContextKeyValues=$namespace,ContextKeyType=string"
done
```

Under a separately authorized connection to the **actual producer role**, first
set `PRODUCER_AWS_LABEL` from the approved private connection; no operator/read
identity is interchangeable with this label. Then
verify `sts get-caller-identity` and compare the account and exact role again.
Then trigger the approved real producer event and confirm allowed-namespace
arrival as above. The negative probe below must return `AccessDenied`; an
unexpected success, missing permission to assume the producer role, ambiguous
session identity or other error **blocks** SCN-01 rather than proving a denial.
This probe intentionally carries a value only if the permission boundary is
broken; obtain explicit approval for this negative test and keep its output
private. Never run it using the read/operator connection instead of the writer.

```sh
adp-cred assume --service aws --label "$PRODUCER_AWS_LABEL" --exec aws sts get-caller-identity
adp-cred assume --service aws --label "$PRODUCER_AWS_LABEL" --exec aws cloudwatch put-metric-data \
  --region "$REGION" --namespace "$UNRELATED_NAMESPACE" \
  --metric-data 'MetricName=NamespaceDenialProbe,Value=1,Unit=Count'
```

For an EMF/log path without a namespace-conditioned writer action, document
the actual collector delivery actions and effective permissions privately;
do **not** claim the direct-API negative probe tested EMF namespace isolation.
If an unrelated namespace cannot be denied by the actual path, leave SCN-01
open for an owner-approved collector guard or revised acceptance procedure.

## Revert and hand off

After the bounded probe, stop test traffic, restore quotas, remove temporary
test identities/credentials and revert only this change's optional collector,
diagnostic or namespace-policy configuration using the recorded rollback
revision. Do not disable required accounting, audit, reservation holds or
recovery records to silence exporter warnings. Privately verify the restored
role/configuration, export-health trend and gateway revision; record cleanup
and any still-missing datapoints. Hand the live owner a protected report of
producer → collector/API → actual writer identity, allowed and denied results,
baseline and probe windows, policy/simulator and effective-role evidence,
failure classification and rollback receipt. Publish only the sanitized
outcome and outstanding checks. An unrun or failed live check remains open.
