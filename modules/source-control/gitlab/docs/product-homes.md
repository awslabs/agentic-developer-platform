# Product GitLab homes

ADP Products can have private GitLab subgroups on the optional shared GitLab
instance. The Product page shows preparation status and opens its subgroup
through an authenticated, short-lived login handoff. Ordinary members need no
GitLab password or personal access token to open the home.

The dedicated home reconciler creates stable namespaces, pre-provisions users,
and synchronizes current ADP team membership. `member` and `lead` map to GitLab
Maintainer. Unknown team roles receive Reporter access. Parent
tenant groups are owned by the provisioning service; ordinary users belong to
Product subgroups, so access is not inherited across every Product in a tenant.

The worker reconciles existing and new Products automatically. Its 30-second
polling cadence includes the time spent reconciling; a longer pass pauses only
one second before starting again. Launches require a successful reconciliation no older than
three minutes and a matching current membership snapshot. Revocation in an
existing GitLab session follows the next successful reconciliation; monitor
worker failures rather than treating the polling interval as a hard latency
guarantee. Retiring or archiving a Product removes managed human access while
retaining the group and repository data. A removed member's other Product
memberships and shared GitLab account are preserved.

## Install or recover

The canonical installer runs the complete optional hosting setup. A fresh full
install with `--gitlab on` also selects Product profiles unless explicitly
configured incompatibly. To add GitLab to a current ADP deployment whose
Product profiles are enabled:

```bash
./deploy.sh --aws-profile customer --release <published-tag> --update --gitlab-only
```

The module discovers account-local VPC, cluster, database, Cognito and dashboard
bindings. It ignores the repository's account-specific GitLab tfvars. Defaults
are an `m6i.xlarge` host, 100 GiB gp3 storage, the release-pinned GitLab CE package,
and daily backups with 90-day retention. The existing CloudFront HTTPS origin
serves `/gitlab/`; no public certificate or hostname input is required. A private
DNS zone is created in the original VPC only when none exists there.

Optional `--gitlab-config /private/gitlab.json` accepts sizing, package pin,
private hostname/zone, optional private-listener certificate, an existing
`runner_ca_exporter_role_name`, and backup settings.
Account, gateway, database and operator bindings are discovered and cannot be
overridden through that file. Subsequent same-version runs preserve saved
configuration, keys, credentials and repositories. Changing the GitLab package
on an existing host requires the [supported upgrade procedure](upgrades.md).
An older installation without retained installer configuration must have its
original configuration and ownership reconciled before this path updates it.

For private runner TLS, select the existing certificate and isolated CA-exporter
role in that same file:

```json
{
  "certificate_arn": "arn:aws:acm:us-east-1:123456789012:certificate/12345678-1234-1234-1234-123456789abc",
  "runner_ca_exporter_role_name": "adp-dev-gitlab-ca-exporter"
}
```

Use the role's name, not its ARN or IAM path; the installer discovers its exact
ARN and identity, including any path. The certificate must belong to the target
account and region. An update can omit `certificate_arn` when one is already
retained. Other saved runner groups, registrar and manager bindings, DNS
ownership and backup settings remain intact. The exporter role must already
exist and remain separate from operators, gateway, instance, reconciler,
registrar and runner-manager roles. See [CA-exporter setup](runner-ca-exporter-infrastructure.md)
for its separately owned identity and CA export procedure.

`--gitlab-plan-only` (with `--update --gitlab-only`) creates the module's
infrastructure saved plan and IAM handoff in the printed private work directory.
It does not claim host, routing or runtime readiness. The apply path verifies
the required scoped IAM permissions before provisioning and refuses every
resource deletion/replacement. If prerequisites are provisioned by the account
owner, import only those reviewed resources into this module's original backend
and obtain a fresh plan; temporary operator policies never belong in its state.

When an exporter is selected, `ca-exporter-prerequisites.json` binds its observed
role ARN/ID, canonical inline policy and import ID to the source, saved plan,
inputs and original backend. Unknown policy values remain explicit until a
fresh plan can materialize them. Only the inline policy is owned by the GitLab
module; the exporter role and trust are never created, imported or changed by
this installer. Its identity is checked again before apply.

Backup task registration also depends on the account-shared
`AWSServiceRoleForAmazonSSM`. Plan-only reads its exact IAM identity and lists
`iam:CreateServiceLinkedRole` scoped to `ssm.amazonaws.com` whenever a task
registration using the implicit service role is planned. SSM can require this
permission even when the shared role already exists; a successful role read is
inventory evidence and does not replace authorization. The apply preflight
checks the scoped permission before any infrastructure changes and refreshes
the role inventory. Terraform's normal maintenance-window registration remains the
creation path; the installer never creates, imports or deletes this shared IAM
role itself. A denied role read or denied creation prerequisite stops deployment.

The installer performs host setup over SSM, stores the generated break-glass
credential directly in Secrets Manager, installs both browser and CLI handlers,
checks authenticated GitLab API readiness and reconciles Product memberships.
It adds the GitLab VPC origin and behavior through the original gateway Terraform
state, checking that other CloudFront configuration is preserved. Activation
follows those checks; a failed activation restores its previous runtime setting.
The private `gitlab-install.json` receipt records each stage, source, account,
gateway image and completion status. Keep that directory when a run fails.

The EC2 instance retains its original boot script. Updating that user data would
restart the stateful instance without rerunning cloud-init, so selected host
artifacts are applied explicitly over SSM instead. Terraform supplies the
selected bootstrap bytes and their SHA256; the installer verifies them before
execution. A normal same-release rerun verifies the installed package, handlers,
provider API, Product reconciliation and routing before reporting completion.
Same-package upgrades also verify completed installation history without
requiring the new release's first-boot template to match the historical one.
The original completed receipt stays byte-identical: it records the bootstrap
that actually ran. The installer checks the same host, immutable birth script,
installed package, retained secrets and selected portal/HTTP path configuration,
then converges and verifies the current browser/CLI handlers through their
normal maintenance stages. It never reruns first boot on a completed host.

The installer can complete the specific initial package-hook failure where
`EXTERNAL_URL` triggered ACME before HTTP/proxy configuration. Recovery requires
the original cached vulnerable script for the same portal/version, only the
matching cloud-init `scripts_user` failure, the half-configured package, the
matching CloudFront ACME error, and no prior install marker. It runs the selected
canonical bootstrap while retaining existing GitLab secret values, data and the
original cloud-init history. Private host evidence is recorded under
`/var/lib/adp-gitlab/first-boot.json`; matching completed recovery is verified
without replaying it, including its retained-secret baseline. A new release's
bootstrap hash alone does not invalidate that history. Other failures, changed
host or birth evidence, secret/configuration drift and package-version changes
still require their appropriate reviewed recovery path.

Use the steps below for reviewed recovery or to understand the automated stages;
they are not additional manual steps after a successful canonical installation.

Follow the repository's [deployment guide](../../../../docs/adp-platform-deployment/deploy-with-agent.md)
and confirm the target account before applying. Keep account-specific values,
plans, backups, and deployment receipts outside public source control.

For package maintenance on an existing host, follow the
[GitLab upgrade procedure](upgrades.md), including required version stops and
preservation of the ADP sign-in handlers.

1. Inventory the existing GitLab module's state, live instance, volumes, and
   backups. A restore must start on the backup's exact GitLab version. Keep the
   portal route disabled until restoration and authentication are verified.
2. Plan the GitLab Terraform module with the existing target configuration.
   Set `gateway_role_name`, `portal_operator_role_arns`, `eks_oidc_provider_arn`, and the exact
   `reconciler_database_resource_arn`. The module creates secret containers and
   separate gateway/reconciler permissions. Its instance root volume is retained
   on termination. Review the saved plan before applying it.
   If the VPC uses a private Secrets Manager endpoint, supply its security groups
   through `secretsmanager_endpoint_security_group_ids`; bootstrap needs HTTPS
   ingress from the GitLab instance to that endpoint.
3. Run `scripts/provision-jwt-keys.py --environment ENV --region REGION` from an
   authorized operator environment with boto3 and cryptography installed. It
   preserves an existing signing key and publishes its public key to SSM.
4. Restore GitLab's data and its matching `gitlab-secrets.json` if needed.
   Install `python3-boto3` on the host, then run `scripts/configure-portal-sso.py` as root on
   the GitLab host, with `--environment`, `--region`, `--portal-url` (the HTTPS
   ADP origin), and `--guard-file` pointing to
   `infra/templates/adp_jwt_validation.rb`. Place `adp_cli_oauth.rb` beside that
   guard (or pass `--cli-guard-file`). The script installs both receivers and
   creates or preserves the dedicated public ADP CLI OAuth application. It
   reconfigures GitLab and restarts
   Puma. Re-run it after GitLab package upgrades so the validation initializer
   and public runtime configuration remain installed. `portal_sso_enabled` also
   supports installing this configuration at first boot when the key is already
   provisioned; leave it false during an existing-data restore.
5. Run `scripts/seed-reconciler-token.py --environment ENV --region REGION` on
   the GitLab host. It creates a dedicated administrator service identity and
   stores its token directly in the module's secret. It never prints the token.
   The token expires after 90 days; operators must renew it before expiry. The
   bootstrap helper deliberately preserves an existing credential.
6. Deploy the gateway code and migration `150_gitlab_product_homes`. Render
   `infra/home-reconciler.yaml` with the reviewed gateway image digest and
   Terraform's `home_reconciler_role_arn`, then apply it to the existing EKS
   cluster. The worker uses the existing gateway ConfigMap for database
   connection settings and its own service account for AWS authority.
7. Restore the existing gateway module's GitLab CloudFront origin and
   `/gitlab/*` behavior using the discovered ALB configuration. Preserve other
   origins and behaviors. Verify a real GitLab response through the public URL,
   not just a 200 response from the ADP frontend.
8. After configuration and reconciliation succeed, apply
   `infra/portal-runtime.yaml` in the target cluster and roll out the gateway.
   Its Deployment reads `FEATURE_GITLAB_ENABLED` from this GitLab-owned
   ConfigMap. An installation without this ConfigMap stays disabled; ordinary
   gateway releases preserve the optional module's activation. Avoid an
   imperative `kubectl set env` flag that the next gateway release can remove.
   Publish the matching frontend. Verify the full
   authenticated browser journey and cross-Product access before announcing
   availability. Record the deployed source/image, migrations, infrastructure
   plan, reconciliation results, and acceptance evidence privately.

## Identity and permissions

Users are resolved through ADP's current workspace membership and canonical
login links. Existing GitLab OIDC accounts are linked only by an exact Cognito
subject. Email collisions require operator resolution; no email-based account
takeover or duplicate identity workaround is performed. Blocked GitLab users
are not automatically unblocked.

GitLab just-in-time account creation and automatic email linking are disabled.
The receiver pins RS256, issuer, audience, timestamp bounds, and the signed
relative destination. Redis consumes each login identifier once. Repeated claim
reads within the same authentication request remain valid. Access logs omit
query strings and Rails filters the `jwt` parameter.

The gateway reads only the signing key and is explicitly denied the reconciler's
administrator secret. The dedicated worker can read that administrator secret
and connect to the configured database. Secret resource policies also deny
access from other principals, including legacy agent roles with broad secret
read permissions. Explicitly configured operator IAM roles retain recovery access.
Managed groups forbid subgroup creation by ordinary members. Reconciliation
removes unmanaged direct project grants and project/group shares in managed
homes; these namespaces are not intended for independent GitLab-only access
administration.

Repository connections and agent execution retain their existing explicit,
instance-qualified project approvals. Creating a Product home does not move
existing repositories, create a new repository, or authorize an agent producer.
ADP CLI login also bootstraps native GitLab OAuth for `glab` and HTTPS Git;
see [the terminal workflow](../../../../docs/adp-cli/gitlab.md#use-hosted-gitlab-after-adp-login).
Browser and terminal assertions have different audiences and cannot be exchanged
for one another. The terminal receiver issues credentials only for pre-provisioned,
active, external human users with managed group membership. Normal GitLab OAuth
refresh and revocation own the resulting grant lifecycle. The existing Product
source-binding workflow still requires its explicit project approvals.

## Create a repository

In Product Profile, **Create and add repository** creates one private GitLab
repository with a README and saves its verified source binding. The creation
request explicitly disables Auto DevOps and instance runners
(`auto_devops_enabled=false`, `shared_runners_enabled=false`) rather than
inheriting the instance or group's defaults. Group runners remain enabled
(`group_runners_enabled=true`): a team can later add an explicit
`.gitlab-ci.yml` and use its separately configured group runner fleet.
Creating the repository does not provision that fleet or add CI configuration.

Before saving the binding, ADP independently reads the owned repository and
requires those exact settings. Hidden, missing or unexpected settings leave the
creation unfinished; ADP does not patch the repository or report it as verified.
Retry an interrupted request with the same name and idempotency key. Completed
request replays preserve later CI configuration, and linking or reading an
existing repository does not impose these creation defaults.

## Verification

Backend tests cover Product scope, retries, removal, role downgrade, archive,
namespace ownership conflicts, and identity conflicts against a GitLab HTTP fixture.
PostgreSQL tests cover binding constraints and migration rollback/re-upgrade.
Browser tests cover the Product action, preparation/error states, navigation
after unmount, and prevention of redirect-following with ADP credentials.

Terraform tests use mocked providers. The standalone Ruby receiver test uses
the actual JWT library version shipped with GitLab 19.1.2:

```bash
gem install jwt -v 2.10.3 --no-document
gem install minitest -v 5.25.5 --no-document
ruby modules/source-control/gitlab/infra/tests/portal_sso_test.rb
```

These tests do not replace live GitLab acceptance: sign into ADP through GitHub,
open the selected Product home without another credential prompt, verify the
landing group and native permissions, then remove membership and verify access
is denied in an already-open GitLab session. Repeat with a second Product and
a second tenant. A failed or stale reconciliation must disable new launches.
