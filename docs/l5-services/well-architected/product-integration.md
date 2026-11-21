# Configure and trigger a Product architecture review

The Product UI and `adp service` use the same configuration, binding operations,
run admission and retained results. Native execution additionally requires an
eligible AWS account, a verified source-only role and an installed, qualified
worker. A saved draft or an accepted operation does not establish those conditions.

## Account and source prerequisites

Use the Product's selected AWS connection and Region. AWS documents Business+
Support or higher for the Well-Architected Agent; Developer and Business plans
are excluded. See [getting started][getting-started]. ADP does not purchase or
upgrade Support. A successful `ListAgentProfiles` response establishes API read
access only. Generation eligibility must come from the selected Profile and a
real accepted generation.

The source-only role must be separate from the connection role. It trusts
`wellarchitected.amazonaws.com`, restricts `aws:SourceAccount` and regional
Profile ARN, and reads only versioned objects in the installed private archive's
`l5/well_architected/work/` prefix. The existing archive must have versioning and
all public-access blocks enabled. The configuration selection endpoint checks
these properties and returns immutable role and store references; operators must
not construct their revision hashes themselves.

The Gateway must also receive the same archive selection. Set
`ADP_L5_ARCHIVE_BUCKET` in its existing protected deployment environment to the
archive named by the installed L5 worker manifest. The canonical Gateway deploy
validates it, renders `L5_ARCHIVE_BUCKET`, and checks the current Deployment and
ready pod declarations after rollout. The full deployment script accepts the
same explicit environment variable. When absent it remains empty; configuration
selection stays `source_store_unavailable` and no archive is inferred.
This wiring does not install resources or establish native qualification.
An operator can repeat the read-only declaration check with:

```sh
python3 modules/gateway/scripts/l5-archive-config.py verify --namespace adp-gateway
```

Use the same private `ADP_L5_ARCHIVE_BUCKET` environment value for readback.

The fixed [source prerequisite module][source-module] creates the source role,
its versioned-read policy and one service-specific inline policy on the selected
connection. It grants Profile setup/readback/generation, exact-role inspection
and PassRole, exact-bucket inspection and Support eligibility readback. It does
not enable resource discovery, create native Profiles or start reviews.

Use the [operator source installer](../product-source-setup.md) for normal service
setup, including new deployments. It creates these roles and connection grants
through Terraform using the active authorized operator; users do not hand-create
source roles or need a separate local provisioning role.

The optional [protected workflow][source-workflow] selects reviewed main history and the
existing `adp-gateway-deploy-{environment}` environment. Configure these protected
environment variables using private operator configuration:

- `ADP_L5_SOURCE_DEPLOY_ROLE_ARN`: the scoped source-prerequisite operator role.
- `ADP_L5_WELL_ARCHITECTED_SOURCE_CONFIG_JSON`: version 1 configuration below.

```json
{
  "schema_version": 1,
  "environment": "dev",
  "account_id": "000000000000",
  "region": "us-east-1",
  "state_bucket": "example-private-terraform-state",
  "role_arn": "arn:aws:iam::000000000000:role/example-source-prerequisite-operator",
  "selection": {
    "account_id": "000000000000",
    "region": "us-east-1",
    "tenant_id": "example-tenant",
    "product_id": "example-product",
    "project_id": "example-project",
    "connection_role_name": "ExampleSelectedConnection",
    "source_bucket": "example-installed-private-archive"
  }
}
```

For GitHub execution, the selected OIDC operator role must already exist under
the installation's approved trust and permissions boundary. Local operator setup
uses its existing active role instead. Effective permissions need to inspect and
manage the exact source role and its inline policy, manage the exact named
connection inline policy, and access its scoped Terraform state/lock objects.
The workflow does not edit operator trust or boundaries and does not substitute
the worker or Gateway deployment role. A missing role or explicit IAM denial
remains a prerequisite failure. Run `plan`, inspect the three expected resource
addresses, then run `apply` against the reviewed source. The driver rejects
unrelated resources and deletions/replacements and retains Terraform failure
receipts without publishing raw provider logs. This module has separate
Product-scoped state under `l5-services/{environment}/{region}/well-architected-sources/`.

## Review allowance

Read or set the selected Product project's native review allowance through
`GET` or `PUT /v1/products/{product_id}/projects/{project_id}/services/well_architected/budget/{period}`,
where `period` is `daily`, `weekly` or `monthly`. The Product owner or a platform
administrator can write a positive `budget_amount_usd` and a nonempty `reason`.
Create with `If-None-Match: *`; update with the ETag from the current read in
`If-Match`. Save the returned immutable `policy_ref` in the configuration's
`limits.policy_ref`, with an explicit per-review `limits.max_cost`.
The same API is available through `adp service budget show` and
`adp service budget set --input allowance.json`, selecting `--service well_architected`,
the Product, project and `--period`. Set requires `--if-none-match` for creation
or `--if-match` with the current ETag for an update.

This allowance covers only Well-Architected reviews for that Product and project.
It requires no organization-wide budget. All configured calendar-period caps
apply, including when the request selects another period's policy reference.
Current-period admitted upper allowances and earlier active or unknown native
work count against the cap. A verified native terminal observation ends prior
carryover; completion does not establish AWS billing cost. Actual native cost
remains unknown. Replaying the original request preserves its reservation, and
changing or replacing a policy does not erase existing exposure.

## Product UI

1. Open the Product's Well-Architected service and save selected immutable
   repository/documents, AWS connection, Region, pillars and source-only mode.
   Validate the source-role ARN and installed archive, then save the returned
   references. Review classification and explicit run/spend limits before enabling.
2. Review Owner consent for the current configuration and binding action.
3. In Runs and results, read the retained setup receipt. Create a source-only
   Profile, or select Link existing source-only profile, validate its ARN under
   the Product connection, review the returned state and link it.
4. Read the setup operation and current binding. Check reads the native Profile;
   Update revalidates the binding against saved settings; Resume rechecks a
   suspended binding. Each action uses the current binding ETag and exact consent.
5. Enable a manual `architecture_review` trigger with the ready binding, refresh
   the configuration and review the resulting execution consent. Check readiness,
   trigger the review, and inspect the original run until its native outcome and
   collection settle. Read recommendations and publication status from that run.

Setup, binding controls and manual review triggers retain their original request before sending it.
After a lost response, explicitly replay the original request with its retained
key/body/version. Do not request a replacement while the original operation is
unresolved. A manual admission with a lost response remains recoverable after
reloading the page using Replay original review request. Changing configuration
does not clear an older uncertain request. Readback remains available after a binding appears. Native setup
and generation are separate operations.

## ADP CLI

All commands below also require the same `--product`, `--project` and
`--service well_architected` options. JSON inputs are private files populated
from current Product/configuration readback.

| Operation | Command and input |
| --- | --- |
| Read current configuration | `adp service config show` |
| Validate source resources | `adp service config select-provider --input provider.json`; input is `connection_ref`, `region`, `execution_role_arn`, `source_bucket` |
| Save returned source references and choices | `adp service config update --input configuration.json --if-match '"current-config-hash"' --idempotency-key reviewed-config-request` |
| Validate an existing Profile | `adp service binding select-profile --input profile.json`; input is `configuration_revision`, `profile_arn` |
| Create or link | `adp service binding create` or `binding link`, with `--input setup.json --idempotency-key reviewed-setup-request`; input contains matching `action`, current `configuration_revision`, and the server-returned `native_resource_ref` for link |
| Read setup | `adp service binding status --operation-id original-operation-id`, then `binding list` and `binding show --binding-id selected-binding-id` |
| Check, update or resume | `adp service binding check`, `update` or `resume`, with `--input control.json --if-match '"binding-revision"' --idempotency-key reviewed-control-request`; input contains matching `action`, `binding_id`, `configuration_revision` |
| Check readiness | `adp service check` |
| Trigger | `adp service run --input run.json --idempotency-key reviewed-manual-review`; input contains current `configuration_revision`, `binding_id`, `capability: architecture_review`, and exact selected `sources` |
| Wait and read findings | `adp service wait --run-id original-run-id --wait-seconds 300`, `results`, `result show --result-id retained-result-id`, `findings --result-id retained-result-id` |
| Read publication | `adp service result publication --result-id retained-result-id` |

The two selection commands are read-only POSTs. They neither save configuration
nor create/adopt native resources. Profile selection requires current binding
authority and rechecks configuration, connection and consent after native reads.
Only the normal binding operation can adopt the returned Profile reference.

For an expired review with `recovery_blocked`, use `adp service reconcile` on
the original run. If its execution consent has expired, first renew Owner
consent for the unchanged configuration and binding. Reconciliation derives a
read-only grant lasting at most 15 minutes from that consent. It keeps the
original admission, pinned source, native attempt and allowance reservation.
Revoked consent, changed configuration, changed source access or a changed
binding cannot authorize this recovery. The broker checks the current grant and
work lease on each read; recovery cannot start another architecture review.
An empty generation list after an uncertain Start is still an unknown outcome,
not proof that AWS created no review.

AWS's [architecture review guide][architecture-review] and [Start API][start-api]
describe `types: ["ARCHITECTURE"]`, pillar scope and an `additionalContext`
object containing `s3Uri`, optional `s3VersionId` and `lensArns`. ADP supplies the
pinned version of its Terraform/CDK source ZIP in the Profile's Region. The
documented ZIP limit is 25 MB. Source-only architecture generation and scheduled
resource generation have separate eligibility; a missing schedule eligibility
flag does not establish a source-only request error. A provider HTTP 500 must be
reconciled using retained request and native readback evidence, without changing
request fields or permissions speculatively.

Manual and scheduled review admission recheck the current Product selection and
inherited Product revision before native readback. Product edits return
`profile_revision_stale`; deselecting Well-Architected also returns
`capability_not_selected`. Refresh the configuration and review its resulting
consent before retrying. Verified successful L5 configuration handoffs, including
another service's link, remain valid. Binding setup and recovery remain available
while inherited inputs need refreshing.

Use a current AWS SDK with Well-Architected Agent endpoint rules for independent
operator readback. Agent operations use the `wellarchitected-agent` endpoint.
An SDK/CLI routing them to the older Tool endpoint may return `Unknown Operation`;
that response does not prove missing Agent eligibility. See the [API quickstart][api].

## Required live evidence

After code and prerequisites are installed, retain UI and CLI receipts for the
same Product, actual native Profile/generation identities and terminal readback,
source archive provenance, retained recommendations, and publication receipts.
`SubscriptionRequiredException` is reported as `provider_subscription_required`.
Resolve the account prerequisite before native setup; do not convert it into
readiness. An empty Profile or run list is not a successful review.

The readiness evaluator no longer emits the obsolete catalog-mapping placeholder
for the mapped `architecture_review` capability. Older saved configuration
versions may still contain that historical gap; refresh/save through the normal
configuration API after rollout. Native qualification remains required.
The broader [qualification procedure](qualification.md) and WA07 acceptance
evaluator still require genuine live observations; passing offline tests alone
does not complete native acceptance or the delivery flow.

[getting-started]: https://docs.aws.amazon.com/wellarchitected/latest/userguide/agent-getting-started.html
[api]: https://docs.aws.amazon.com/wellarchitected/latest/userguide/agent-api-quickstart.html
[architecture-review]: https://docs.aws.amazon.com/wellarchitected/latest/userguide/agent-architecture-reviews.html
[start-api]: https://docs.aws.amazon.com/wellarchitected/latest/APIReference/API_StartAgentRecommendationGeneration.html
[source-module]: ../../../modules/L5-services/infra/well-architected-sources/main.tf
[source-workflow]: ../../../.github/workflows/l5-well-architected-sources.yml
