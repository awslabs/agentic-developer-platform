# Authenticated GitLab qualification producer

This optional operator fixture connects a **real native GitLab note** to an
existing, nonce-owned Wave2 gateway, trusted edge, FIFO and protected worker.
It packages the unchanged production GitLab handler and its authentication,
STS root admission and publisher code. The added filter admits only one
configured native human, project, issue, nonce marker and finite time window.
A note receipt records submission, **not a passed qualification check**.

Normal GitLab hosting remains on the [canonical optional installer](../../../../docs/adp-platform-deployment/deploy-quickstart.md#gitlab-optional).
This fixture is for pre-admission worker qualification; it does not activate
shared workers, mutate the ordinary gateway/queue/producer, or replace the
reviewed worker rollout report. Use a release containing this producer **and**
the credential-preparation API, with matching reviewed gateway/worker images.
Do not relabel older artifacts as a new RC.

## Prepare the initiating human's model

Complete [first-time native Codex setup](../../../../docs/adp-platform-deployment/persona-model-mapping.md#first-time-native-codex-setup)
before creating the fixture producer or posting its note. The required order is:
an inert platform-admin destination registration, the exact dedicated Terraform
role/trust, bounded one-model native qualification, then the ordinary initiating
human's saved model selection. Product credentials alone do not satisfy this
dependency. Qualification never promotes a platform default automatically.

`check_native` reads the ordinary human's effective selection and the protected
catalogue (`require_evidence=true`) for every allowed persona. A missing model,
candidate default, unavailable model, stale evidence or mismatched SDK revision
stops setup before native publication. Cleanup does not depend on model readiness.
The gateway independently repeats model readiness during root admission before
it creates Activity or work, so a later configuration change also refuses.
The Product UI's **Your GitLab agent models** guidance points to the same
**Settings → Agent Models** selection; repository readiness is shown separately.

Use the existing campaign allowance for any paid setup probe. Preserve its
history and reserve a conservative maximum before lowering the same Project's
ceiling; platform probe receipts are not Project usage settlements. Keep the
one-model Job's real outcome and provider request ID. A probe result or saved
selection does not establish that the GitLab agent completed its task.

## Prepare the Product through its owning API

Use an existing, active Product, active base ADP Project, private native
repository and ordinary human who already has Product write authority and
native Maintainer access. Preserve the Product, repository, issues, credentials
and prior evidence after testing. The fixture does not create users, grant
administrator access or copy the instance administrator token.

For a Product that has never enrolled, record the following authenticated
Product intent. If runtime already exists,
the Product must still be unenrolled; this route refuses any enabled or prior
ordinary enrollment.

```http
POST /v1/products/{product_id}/gitlab/automation/prepare-credentials
Content-Type: application/json
Authorization: Bearer <existing normal ADP human session>

{"native_project_id":8,"expected_revision":0}
```

For pre-admission qualification, use the explicit credential-preparation stage
after deploying the matching gateway (including migration 205) and preparing or
importing the existing [automation IAM prerequisites](../automation/README.md).
Run from the clean checkout of the selected release, with `--work-dir` outside
that checkout. A core deployment's generated configuration or journal can make
its prepared checkout unsuitable; do not bypass the clean-source check.
Preview it with `--plan-only`, review the saved Terraform and native previews,
then run the same command without `--plan-only`:

```bash
python3 modules/source-control/gitlab/scripts/deploy-gitlab-automation.py \
  --account 123456789012 --env test --region us-east-1 \
  --work-dir /private/gitlab-credential-preparation --prepare-credentials --plan-only
```

This reusable stage uses the original six-resource automation backend and
requires zero IAM changes. It verifies installed gateway source and schema,
derives the exact credential writer/readers from the original owning states,
and configures only the existing home reconciler through an owned optional
ConfigMap and an identity-fenced rollout. It refuses an already configured
ordinary automation runtime. No runtime table, producer role or webhook setting
is needed for credential preparation. Other Products are not enrolled; their
home reconciliation continues. Running the hosting installer without this
selection does not configure credential preparation.

The normal home reconciler discovers the exact owned private repository,
verifies there is no existing registration or actionable note hook, and uses
its existing credential store to prepare a project-only Developer bot. It
publishes neither a root registration nor a lease or ordinary webhook. Prepared
bot membership has a separate inert representation; it is never a root binding.
`GET /v1/products/{product_id}/gitlab/automation` reaches
`credentials_ready`; the public response exposes only bot/project IDs and
status. An operator binds the owning store's exact secret ARN **as metadata**
in the private fixture configuration. Never extract or copy that bot token.

Prepared bot retention checks current native identity/scope without reading or
renewing its token once the fixture may own a hook. Expiry is reported as
`credentials_expired`. After the fixture hook is stopped, the owner can repeat
preparation with the current revision. The canonical credential store preserves
bot identity and any durable replacement through retries. A revision-checked
normal `PUT .../gitlab/automation` with `enabled:false` cancels preparation even
before runtime configuration; later ordinary `enabled:true` enrollment reuses
the same stored bot through the established reconciler. The fixture must be
cleaned up before ordinary enrollment.

If preparation is interrupted, retain its private preview and receipt. Re-run
the stage to verify the same original state, role and ConfigMap ownership;
same-name foreign objects are refused. Cancel a Product's intent through the
revision-checked API before retiring its prepared bot. Never delete or restore
credential values as installer cleanup. A ready credential alone does not prove
an agent run or satisfy ordinary shared-worker qualification.

## Private configuration and dependencies

Prerequisites: Python 3 with boto3, Terraform 1.14+, AWS CLI/profile, kubectl,
pip and zip; the canonical Lambda packaging script installs its pinned Python
dependencies. The existing Wave2 ledger must be v2 and contain server-returned
Deployment UID and exclusively created queue nonce. The fixture gateway must
use the reviewed digest, and the original fixture edge lifecycle must already
own the control endpoint. Use a private artifact directory (0700), and private
plain-text files (0600) containing the existing normal ADP and GitLab human
Bearer tokens. Provider errors and token values are never printed by the helper.
Plans, state and tfvars may contain the **new fixture webhook token**; retain
these only in protected local storage and the encrypted isolated S3 backend.

The canonical platform IAM module gives the EKS cluster service role a narrow
`CreateRule` supplement for tagged fixture ALB listeners. Auto Mode's managed
policy accepts only EKS tag keys; fixture rules also retain their required
ownership tags. The supplement requires matching cluster, existing listener,
run, ingress stack and ownership markers, and accepts only the canonical tag
set. It creates no GitLab or fixture resources and grants no operator access.
Existing installations receive it through the normal reviewed platform upgrade.
Before the fixture ALB stage, verify this prerequisite is installed. If access is
still denied, retain the exact denial and owned fixture bindings for review;
do not remove ownership tags or widen an operator grant.

`gateway_origin` is the actual ADP API base supplied by the deployment or CLI,
including `/api` when present. `instance` is the GitLab base and may include
its own `/gitlab` prefix. The helper preserves those paths and normalizes a
trailing slash; it does not add `/api` to a naked base or remove an API prefix.
Both bases require HTTPS and reject userinfo, query strings, fragments and
unsafe path segments. Redirects remain refused.

The canonical Wave2 worker Job defaults to a 1,800-second deadline. A bounded
15-minute smoke may select `--worker-deadline-seconds 900` on
`10-create-fixture.sh`; use the same value for its `--prepare-worker-only` and
actual worker creation stages. Start the owner cancellation and budget observer
before posting the note, and record terminal state plus the exact Pod's exit.
The Job deadline is a separate backstop from the observer and from the producer
setup/admission expiry below; a note receipt or abort acknowledgment alone does
not prove termination.

### Stop a native invocation before bootstrap

If an admitted native note is still queued when qualification stops, disable
the owned hook first with `stop-hook`. Do not start a worker to empty the queue.
The ordinary human who owns the run can use the existing API command:

```text
POST /activity/invocations/{invocation_id}/agent/abort
{"command_id":"<original UUID>","reason":"<original reason>"}
GET /activity/invocations/{invocation_id}/agent/cancellation/{command_id}
```

Use the same command ID and body for every retry, including an abort already
recorded by the campaign observer. A successful synchronous response is HTTP 200
with `state=terminal`, `command_status=applied` and a durable `cancellation`
receipt. The receipt states `cancelled_before_bootstrap`; the Activity row is
`aborted` with `completed_at`. Each request rechecks the ordinary human's
current workspace and Product/Project access against protected root admission
and immutable Project attribution. A single transaction competes with bootstrap
on the pending execution, so a concurrently bootstrapped worker is refused by
this path and retains the existing live abort behavior. Conflicting command
IDs, changed bodies, claimed work, child/delegating roots and unverifiable
states refuse. Initial support covers unclaimed, monitor-only GitLab roots.
This retained-state stop and its receipt remain available when
`FEATURE_AGENT_CONTROL_ENABLED` or `AGENT_AUTHORITY_ENABLED` is off: stopping
already admitted work does not activate new admission or live-worker controls.
Both existing table names (`AGENT_AUTHORITY_TABLE` and `WEBHOOK_EVENTS_TABLE`)
and the gateway's existing transactional permissions must be configured. The
recovery path never discovers or creates storage, signs a live command, or
forwards to a worker. Missing or denied storage returns HTTP 503; unsupported
or raced executions do not gain an exception to the ordinary activation gates.
An expired but unchanged admission can be stopped without granting new runtime
authority. Repeated admission of a canceled run is refused; a publication that
already raced past admission still cannot bootstrap.

The receipt proves the bootstrap fence, not Pod absence, budget settlement or
queue deletion. Preserve independent complete Kubernetes Job/Pod observations,
the original observer failure/deadline and the cumulative budget evidence. After
reviewing that proof, retire only the exact canceled native envelope:

```bash
python3 platform/scripts/operator/wave2/11-gitlab-producer.py \
  retire-cancelled-message --config "$PRIVATE_CONFIG" --artifacts "$PRIVATE_ARTIFACTS" \
  --invocation-id "$INVOCATION_ID" --command-id "$ORIGINAL_ABORT_COMMAND_ID"
```

This uses the original producer backend, ownership ledger, fixture digest,
native note and queue nonce. It reads the authoritative cancellation receipt
through the existing ordinary `gateway_origin`; that gateway may have been
updated while the original fixture/artifact bindings remain unchanged. With
the hook stopped and no active worker/queue consumer, it receives at most
one message and compares the invocation, protected envelope digest, Product,
Project, human, note and nonce before acknowledging it. An unknown message is
left unacknowledged to become visible after 30 seconds. It never purges a queue,
starts a worker or changes IAM.

The original `cancelled_before_bootstrap` receipt remains supported. A receipt
of `cancelled_after_workload_exit_before_registration` instead requires the
exact retained Pod name/UID from protected cancellation state and its original
Wave2 ledger-owned Job. Both must still carry the fixture nonce; every worker
container must have exited, and the standalone Job must be terminal with
`backoffLimit: 0` and `restartPolicy: Never`. Missing or replaced resources,
another Pod, a retry-capable Job, or a ScaledJob consuming this queue blocks
retirement. The full live ownership/consumer inventory and cancellation receipt
are checked again immediately before the single acknowledgement. This path
preserves `runtime_authority_issued: null`: exit before registration does not
prove that no runtime authority was issued. It leaves the Pod and Job in place
for the subsequent canonical fixture cleanup.

A lost delete response retains its exact verified receive intent. After the
recorded visibility timeout expires, a retry either verifies the same message
or observes an empty bounded long poll and fresh queue counts. That latter
receipt explicitly reports `deletion_outcome=unconfirmed` and
`delete_acknowledged=false`; it does not invent a successful delete. A later
unexpected delivery requires review.

If the delivery is already unobservable and there is no prior retirement
intent, the operator records an absence-observation intent before two bounded
20-second empty long polls. Full ownership, stopped-hook, consumer, queue-count
and authoritative-receipt checks bracket those observations. It reports
`empty_observed_without_verified_receive`, `delete_attempted=false`,
`deletion_outcome=not_attempted` and `absence_cause=unknown`, without a message ID
or verified receive time. This does not establish deletion, expiration, worker
history or accounting. A lost receive response or interruption preserves the
pending observation and requires explicit review before any automated retry.
A message encountered during observation must pass the same exact-envelope
checks before acknowledgement; an unknown message remains unacknowledged.

Continue original producer cleanup only
after actual queue observations are 0/0/0 and independent worker/accounting
closure is complete, then destroy the fixture edge before the ALB.

The following is fictional example configuration. Obtain every identity,
nonce, ARN, digest and endpoint from the selected account's current owning
receipts; never reuse this example or another run's bindings.

```json
{
  "aws_profile": "customer-demo",
  "account_id": "123456789012",
  "operator_arn": "arn:aws:iam::123456789012:role/DeploymentOperator",
  "aws_region": "us-east-1",
  "environment": "dev",
  "source_sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "run_id": "w2-example",
  "run_nonce": "0123456789abcdef",
  "ledger": "/private/wave2/ledger.json",
  "state_bucket": "customer-example-terraform-state",
  "kube_context": "reviewed-customer-cluster",
  "namespace": "adp-gateway",
  "deployment": "adp-w2-example",
  "gateway_image": "123456789012.dkr.ecr.us-east-1.amazonaws.com/gateway@sha256:aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
  "control_endpoint": "https://exampleedge.execute-api.us-east-1.amazonaws.com/dev/internal/v1/agent",
  "queue_url": "https://sqs.us-east-1.amazonaws.com/123456789012/adp-dev-w2-fixture-example.fifo",
  "queue_arn": "arn:aws:sqs:us-east-1:123456789012:adp-dev-w2-fixture-example.fifo",
  "producer_role_arn": "arn:aws:iam::123456789012:role/adp-dev-glq-0123456789abcdef",
  "instance": "https://gitlab.example.test",
  "gateway_origin": "https://adp.example.test/api",
  "tenant_id": "example-tenant",
  "product_id": "example-product",
  "adp_project_id": "example-adp-project",
  "group_id": 5,
  "home_path": "example-tenant/example-product",
  "project_id": 8,
  "repo": "example-tenant/example-product/repository",
  "human_id": 12,
  "agent_user_id": 44,
  "issue_iid": 3,
  "credential_secret_arn": "arn:aws:secretsmanager:us-east-1:123456789012:secret:owned-product-credential-AbCdEf",
  "personas": ["agent-codex-developer"],
  "expires_at": 1795392000,
  "adp_token_file": "/private/adp-human-token",
  "gitlab_token_file": "/private/gitlab-human-token"
}
```

`expires_at` is a Unix timestamp 15 minutes to 24 hours ahead at preparation.
The source SHA must be the current committed checkout. The helper packages in
a temporary copy of webhook-ingress, preserving its ordinary `dist` output.
The new role can read only its new webhook secret, send to the exact fixture
FIFO, invoke the exact fixture root-admission route and write its own logs.
The queue's existing same-account policy need not change. The role does not
receive bot credentials, DynamoDB writes or ordinary gateway permissions.

## Saved-plan installation

Use `platform/scripts/operator/wave2/11-gitlab-producer.py` from the selected
checkout. Every command takes `--config /private/gitlab-fixture.json` and
`--artifacts /private/gitlab-producer`. The native/deployment review gates
belong to the operator; a generated plan or IAM handoff does not approve apply.

1. `prepare` packages the native producer and generates a new unpredictable
   webhook token locally. It makes no cloud or native writes.
2. `plan --stage container` initializes the isolated backend at
   `gitlab-qualification/<environment>/<account>/<nonce>/terraform.tfstate`,
   verifies same-profile identity and live fixture ownership, and saves a plan
   for one **empty** webhook secret container. Review it, then
   `apply --stage container --reviewed-sha256 <container.plan SHA256>`.
   This gives the later IAM plan an actual provider-assigned secret ARN.
3. `plan --stage full` materializes the final policy/trust/boundary JSON in
   `iam-prerequisites.json`. Have the access coordinator provision exactly the
   three reviewed IAM addresses, and exact operator `iam:PassRole` on the new
   role to `lambda.amazonaws.com`. The boundary and inline policy are identical;
   neither grants IAM edits. The helper does not grant operator permissions.
4. `import-iam --reviewed-sha256 <iam-prerequisites.json SHA256>` verifies the
   live role, trust, tags, boundary and policies; imports only missing original
   addresses; then automatically makes a **fresh** full plan. Review that plan.
   `apply --stage full --reviewed-sha256 <full.plan SHA256>` refuses unless all
   three IAM resources are no-op. Never replay the pre-import create plan.
5. `bind` generates `gateway-root.patch.json` with live UID/resourceVersion
   preconditions and `edge-caller-fragment.json`. Add the single exact producer
   role to **this nonce's** edge `allowed_caller_role_arns`, preserving existing
   fixture worker callers. Use the existing
   [fixture edge lifecycle](../../../gateway/infra/fixture-edge/RUNBOOK.md)
   saved-plan/apply controls. Do not patch the ordinary edge. Then run
   `bind --reviewed-sha256 <gateway-root.patch.json SHA256>`; it patches only
   the owned clone and verifies rollout plus the current fixture edge policy.
   The clone's inline root binding has one project and exact role/bot/credential
   metadata; inherited ordinary parameter and dynamic registry are cleared.
6. `install-hook` rechecks native human, Product/home/repository/issue/bot,
   credential metadata, Lambda package/config, fixture root/edge and **all
   project note hooks**. It creates one TLS-verified note hook to the newly
   created fixture API, authenticated by the project's new secret. Duplicate,
   foreign, ordinary or unknown actionable hooks are refused.
7. Write a bounded native note with the selected persona mention, then run
   `trigger --note-file /private/gitlab-note.txt`. The helper adds the nonce
   marker and posts as the exact ordinary human through the GitLab API.
   The real webhook Lambda obtains its own AWS session from the execution role,
   signs STS proof and root admission, and publishes only the gateway's returned
   canonical envelope. The helper never sends directly to SQS or seeds root rows.
   Observe the selected worker and real result; submission alone is not success.

No wildcard producer role or public Lambda invocation/Function URL is created.
The separate API Gateway can invoke only this Lambda, on its exact POST route.
API requests still require the real native project token inside the unchanged
handler. Ordinary webhook tokens cannot authorize the fixture project.

## Interrupted operations and owned cleanup

If `bind` completed its patch but failed during rollout observation or a
postcondition, retain the original reviewed `gateway-root.patch.json`. Use
`reconcile-bind --reviewed-sha256 <original patch SHA256>` to observe that
binding without replaying the patch. It checks the original Deployment UID,
the full reviewed environment, a completed current rollout, the fixture edge
policy, the producer package/config and original resource generations before
recording `gateway_bound` in the local ledger. A mismatch refuses without
changing the cloud. Kubernetes may omit `value` on the two intentional empty
root-source overrides; other environment entries must match exactly.
Policy reads accept ordinary JSON, one JSON string containing an object, or
API Gateway's escaped object without outer quotes, optionally URI-encoded once.
Malformed, duplicate-key, non-object and recursively wrapped policies refuse.

Reconciliation may run from a newer committed operator checkout with the
original config, artifact directory, package and source binding unchanged.
`gateway-bind-reconciliation.json` records the executing operator SHA separately
from the artifact source SHA. It does not repackage, import, apply, install a
hook or submit work. Preparation, plans, applies and cleanup still require the
original selected source checkout; the reconciliation receipt is not a canary
success or authorization for a later operation.

An unknown webhook create response records intent before the native operation.
Use `reconcile-hook` to resume an active fixture, or `stop-hook` to abort; do not
repeat create. Resume requires exactly one new hook at
this run's exclusively created API URL, excludes all prior hook IDs and foreign
note hooks, and resets only that candidate's token to the run's existing private
token before recording its immutable hook ID. Abort can recover and delete that
same uniquely identified hook without a ready bot, available runtime or unexpired
fixture. If there is no matching hook, abort waits for the 90-second native-write
settle window and then requires two fresh absence reads before closing the intent.
It preserves foreign hooks. An ambiguous outcome refuses and preserves the
evidence. `trigger` recovers only the exact body hash in its persisted intent or
the already-recorded immutable native note ID. It refuses unowned pre-existing
marker notes, changed input, replacement IDs and missing recorded notes, and
never reposts an unknown outcome.

An interrupted Terraform operation records allowed create/delete addresses
before executing. A handled failure captures its actual partial original state;
a process crash can be reconciled with `reconcile-state`. That read-only cloud
step refuses lineage changes, replacements or changes outside the recorded
operation. Ownership also retains IAM immutable IDs, Lambda generation evidence
and the log group's creation time; a same-name replacement is refused. Plans with
unexplained refresh drift, errors, deferred changes or unresolved checks cannot
execute. It does not invent ownership from a name. Make a fresh plan afterward.

1. `stop-hook` removes only the recorded hook after native repository/hook
   identity checks. It remains available when the prepared bot has expired or
   the automation runtime is unavailable. It preserves foreign hooks and the
   native note/issue/repository/credentials.
2. Let owned work finish through the normal worker controls. `plan --stage
   cleanup` requires zero queued/in-flight/delayed messages and no live pod
   owned by the ledger's worker Jobs. It also checks that the producer role and
   boundary have no retained Lambda/profile/policy consumers. Review the exact
   delete-only plan and obtain scoped cleanup prerequisites if needed.
3. `apply --stage cleanup --reviewed-sha256 <cleanup.plan SHA256>` rechecks
   ownership/consumers and original state, deletes only recorded resources and
   verifies the original isolated state is empty. The new webhook secret is
   scheduled for deletion with seven-day recovery, not force-deleted. Retain
   backend state, ledger, plans and native evidence; restore temporary operator
   IAM through the coordinator. No temporary operator IAM enters Terraform.
4. Use the existing edge lifecycle to destroy the fixture edge **before** its
   ALB/Ingress. Then run Wave2's UID/nonce-verified ledger cleanup. Preserve
   ordinary gateway/Lambda/queue/roles, shared KEDA, protected baseline resources
   and prepared Product bot evidence. Publish actual health and original-state
   reconciliation receipts through the owning qualification run.

The optional file-materialization route currently refuses with 503; this fixture
does not implement it or mark it passed. Other missing external qualification
inputs remain explicit inputs to the owning release run.
