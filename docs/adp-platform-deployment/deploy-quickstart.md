# Install and upgrade ADP

For interrupted runs and explicit recovery flags, see [deployment recovery](deployment-recovery.md).

Use this guide to deploy ADP into your own AWS account. Run commands from the
repository root. An AI agent should also follow the
[agent deployment instructions](deploy-with-agent.md), including confirmation
of the target AWS account before deployment.

Full installations include internal human Task execution and flow supervision.
The installer prepares the original storage and worker owners, checks every
gateway replica and the packaged supervisor, and opens admission only after
the selected model has exact runtime proof. Portable fresh defaults allow one
supervisor model probe per daily cycle, capped at $0.30 per cycle and attempt,
with 48-hour evidence validity. This does not enroll users or increase their
Task budgets; existing organization policy still controls who can run Tasks.
Upgrades preserve explicit probe limits, disabled selections and maintenance.
External Task ingress and optional domain agents retain their own setup.

Full installations also enable live run controls. The owning user can use a
running worker's supported pause, resume, steer and abort actions after tenant,
signed-authority and capability checks. Gateway visibility and worker controls
remain separate settings. Upgrades preserve explicit disables and maintenance
pauses; Terraform provisions the settings without manual SSM setup. See
[live-control upgrade behavior](platform_upgrades.md) for ownership and retention.

## 1. Prepare

You need an AWS profile with permission to provision the platform, AWS CLI v2,
Git, Python 3.12+ with `boto3`, Terraform 1.14+, kubectl, Node.js 22+ and npm. Release selection
also needs the GitHub CLI (`gh`) authenticated with read access to `aws-e/adp`.
Docker is required when using `--local` builds; the default uses AWS CodeBuild.
The underlying preflight checks the remaining requirements for your scope.

Deployment scripts require **Bash 4.4+ and `flock`**. On macOS, install them
with `brew install bash flock`, then put `$(brew --prefix bash)/bin` first in
`PATH` so both the launcher and its child scripts use Homebrew Bash. Stock
macOS Bash 3.2 is rejected before deployment starts, including for `--dry-run`.

```bash
gh auth status
gh repo clone aws-e/adp
cd adp

aws sts get-caller-identity --profile customer \
  --query '{Account:Account,Arn:Arn}' --output table
gh release list --repo aws-e/adp
```

Replace `customer` with your AWS profile and `v1.2.0` below with an existing
published GitHub Release tag. The launcher changes must be present in your
checkout. Release selection is covered by offline tests; those tests are not
live deployment acceptance for a published version.

`--aws-profile` overrides inherited profile and credential environment variables
for this invocation. If omitted, normal AWS credential discovery applies.
See [profile and release details](platform_upgrades.md) if your named profile
uses `credential_source = Environment`.

The examples use Terraform environment `dev` in `us-east-1`. The AWS profile
selects the account; `--env` selects resource names within that account. For
example, a demo account can still use `--env dev`.

Review the selected environment overlays before provisioning a new account.
Published-release deployment automatically selects portable configuration.
Bare source deployment can inherit checked-in `dev` bindings and worker
activation attestations; changing account IDs does not make these valid for a
customer deployment. Follow the
[environment overlay checks](deploy-with-agent.md#check-environment-overlays-before-provisioning).

## 2. Install or upgrade

```bash
# First installation into a new account (use your real operator email):
export ADP_BOOTSTRAP_ADMIN_EMAIL='operator@your-company.example'
./deploy.sh --aws-profile customer --release v1.2.0

# Upgrade an existing deployment:
./deploy.sh --aws-profile customer --update --release v1.2.0

# Preview release selection and AWS identity without deploying:
./deploy.sh --aws-profile customer --release v1.2.0 --dry-run
```

Add `--update` to the preview command to preview an upgrade. A dry run does not
create a Terraform plan or prove that the account is ready to deploy.

The launcher fetches the release's exact source into a clean checkout. A fresh
install bootstraps the Terraform state backend and runs the full deployment.
An upgrade uses the existing backend and guarded update procedure. **An upgrade
does not fall back to a fresh installation when prerequisites are missing.**

Fresh installs use an [operator-selected administrator](bootstrap-administrator.md)
and a Cognito temporary-password invitation. Portable releases do not create
shared test accounts. Updates preserve existing administrator configuration.

A successful full installation leaves the hosted agent workers ready to start
jobs. Worker preparation, runtime checks and startup are automatic parts of the
installer; there is no separate worker activation procedure. The installer also
initializes missing Developer and Reviewer model defaults while preserving
existing administrator and personal selections. Connect the GitHub App and
repository after deployment as described below. If worker startup cannot
complete, the installation fails with a resumable checkpoint instead of reporting
success. `--skip-agents` explicitly selects a partial deployment.

Release upgrades also retain the target's chat and assistant UI enablement and
model-root bindings. For older releases that omitted these inputs from their
saved configuration, the upgrader recovers the target's Terraform-managed
parameters. Fresh installations keep the module defaults until those settings
are configured for the account.

Both paths build from the selected release's source in the target account;
they do not consume prebuilt GitHub release assets. The original checkout stays
untouched. The printed working directory contains the deployment journal and a
`release-install.json` or `release-upgrade.json` receipt. Keep these private and
retain them for diagnosis.

Common options:

| Option | Purpose |
|---|---|
| `--env dev --region us-east-1` | Select environment and AWS region; retain the existing values for upgrades. |
| `--skip-agents` | Select platform + gateway only; this is a partial deployment. |
| `--local` | Build container images with local Docker. |
| `--anthropic-use-case FILE` | Supply real organization details if Bedrock first-use registration is needed. |

Bedrock access preparation and verification run during deployment. If first-use
registration or an organization Marketplace policy blocks access, follow
[Bedrock readiness](bedrock-first-run.md).

Prefer the published-release path for customers: it prepares portable
configuration in an isolated checkout automatically. For a fresh installation
from a reviewed unpublished commit, create a new isolated checkout and prepare
portable defaults **before** adding target overrides or retained-resource imports:

```bash
# Only in a new isolated checkout, before target customization:
python3 platform/scripts/prepare-release-config.py \
  --root "$PWD" --env dev --region us-east-1

# Review/customize target inputs before deploying:
ADP_PORTABLE_RELEASE_CONFIG=true ./deploy.sh \
  --aws-profile customer --env dev --region us-east-1
```

Preparation replaces platform, gateway and webhook environment `.tfvars`; it
is not an operation to run over existing customer configuration. Read the
[source preparation details](deploy-with-agent.md#select-the-source-and-install-mode)
for backup location, JSON overlay restrictions and retained-resource handling.
The source launcher uses the current checkout and includes bootstrap.

For a direct source upgrade, retain its reviewed target-specific configuration:

```bash
./deploy.sh --aws-profile customer --env dev --region us-east-1 --update
```

See [advanced upgrades](platform_upgrades.md) for module scope, retained inputs,
plan gates and recovery. Do not rerun manual phases after a successful full install.

### Chat mode

Step 10 decides what happens to Chief-of-Staff chat (`--chat`, or
`ADP_CHAT_MODE`; passed through by `deploy.sh`). The default, `--chat retire`,
is today's behaviour: the legacy credentialed `chat-agent-worker` is drained and
removed and chat becomes unavailable. `--chat keep-legacy` leaves that worker
running and skips every retirement step (the journal records that a credentialed
worker remains). `--chat delegated --chat-exception <record>` deploys delegated
chat (supervisor + sandbox ScaledJob with Kiro Crew in the sandbox image) with
no GitHub Actions environment: both images are built, the sandbox gateway TLS
endpoint is provisioned (`platform/scripts/apply-chat-tls.sh`; a dev-only
issuer is generated into Secrets Manager `adp/<env>/chat-sandbox-gateway/issuer`
when none exists), the ScaledJob and Crew controls are applied, and the legacy
worker is retired only after the delegated ScaledJob is Ready. Delegated chat is
gated on the #6937 qualification, so the record reference is mandatory and is
written to the deployment journal; the run refuses before any build without it.

```bash
./deploy.sh --aws-profile customer --env dev --region us-east-1 --update \
  --chat delegated --chat-exception "#6937 evidence <id>"
```

### Dev Box (optional module)

The EC2 developer desktop is not part of the core platform. `--dev-box on` (or
`ADP_DEV_BOX=on`; passed through by `deploy.sh`) runs its stage after the agent
factory; `--dev-box-only` adds it to an existing environment, including the
gateway and frontend rollout when its dashboard is selected. Both call
`modules/user-services/dev-box/scripts/deploy-dev-box.sh`. For a customer release
on an existing compatible gateway,
pass `--dev-box-config FILE` with the target's network, owner organization,
approved model and capacity/cost limits. Published releases discard bundled
development Dev Box inputs; the module is off unless selected. The installer
renders the two module `.tfvars`, builds and pins a Crew AMI when missing, and
continues through the foundation, controller and policy setup in the same run.
See [first-time Dev Box setup](dev-box-setup.md) for the configuration and owner
enrollment/query checks. Source checkouts still honor their own `stage_enabled`.

```bash
./deploy.sh --aws-profile customer --env dev --region us-east-1 --update \
  --release <exact-release> --dev-box-only --dev-box-config /private/dev-box.json

# Upgrade a published release while leaving Dev Box uninstalled and chat retired:
./deploy.sh --aws-profile customer --env dev --region us-east-1 --update \
  --release v1.2.0 --dev-box off --chat retire
```

### Product profiles (optional)

Select Product profile creation in the same install or upgrade invocation:

```bash
./deploy.sh --aws-profile customer --release v1.2.0 --product-profile on
```

Fresh installs default to off unless GitLab is selected, which requires Product
profiles and selects them automatically. Omitted upgrades retain the account's selection;
`--product-profile off` explicitly disables it. Terraform owns the selection in
`/adp/<env>/gateway/product-profile-enabled` and adopts an existing parameter.
Malformed values or unreadable settings stop the installer before applying.

The installer keeps the new backend's Product admissions closed until the
`product-profile` checkpoint verifies the selected source/image, database schema,
and served frontend and CLI artifacts. Enabled profiles require the frontend
stage. Product onboarding and chat retain their separate selections. Hosted
workers start automatically when agents are included in the installation.

If this checkpoint fails, retain the release checkout and its private
`.adp-deploy-checkpoints/` receipts. Diagnose the mismatch, then use the same
checkout, target and original options with `platform/scripts/deploy-all.sh --resume`.
If frontend publication must be repeated, use `--from frontend` instead. A
timed-out activation patch requires readback before retrying; the checkpoint can
verify an already enabled matching Deployment without patching again.

### Guided Product onboarding (optional)

Select guided setup in the same installation or full upgrade:

```bash
./deploy.sh --aws-profile customer --update --release v1.2.0 --product-onboarding on
```

This also selects Product profiles. An explicit `--product-profile off` conflicts
with onboarding enabled. Fresh installations default onboarding to off; updates
preserve the installed selection. Use `--product-onboarding off` to close new
onboarding admissions while retaining saved sessions and history. Terraform owns
`/adp/<env>/gateway/product-onboarding-enabled` and adopts an existing parameter.

The Product checkpoint verifies both selections, the migrated database, and the
matching frontend and CLI before opening admissions. Basic guided forms require
an authenticated Product member; optional model guidance and connected-source
actions retain their own access requirements. Selecting onboarding does not
activate agent workers or GitLab CI runners.

### GitLab (optional)

GitLab is off for fresh installations unless selected. Selecting it includes
the GitLab host, backups, ADP sign-in, Product membership reconciliation, the
dashboard's `/gitlab/` route and CLI OAuth configuration in the same run.
When hosted agents are selected in a full installation or update, the same
command also prepares native GitLab ingress and automatic Product repository
setup, verifies protected workers, and activates the existing reconciler.
Existing Product pauses, selected personas and credential-only preparation
remain intact. Installation does not trigger an agent or accept a delivery flow.

In addition to the common deployment tools above, the operator's selected
`python3` needs `boto3` and `cryptography`. Prepare a virtual environment once,
then keep it active while running the deployment:

```bash
python3 -m venv "$HOME/.venvs/adp-deploy"
source "$HOME/.venvs/adp-deploy/bin/activate"
python3 -m pip install boto3 cryptography
```

The installer installs the GitLab host's `python3-boto3` dependency automatically.

```bash
# Include GitLab with a new platform installation:
./deploy.sh --aws-profile customer --release v1.2.0 --gitlab on

# Add GitLab and its hosted-agent integration to an existing platform:
./deploy.sh --aws-profile customer --update --release v1.2.0 --gitlab on

# Maintain GitLab hosting without reconfiguring or verifying hosted agents:
./deploy.sh --aws-profile customer --update --release v1.2.0 --gitlab-only

# Prepare private module plans for review without provisioning:
./deploy.sh --aws-profile customer --update --release v1.2.0 \
  --gitlab-only --gitlab-plan-only
```

Use a release containing the GitLab installer. `--gitlab-only` requires an
existing compatible gateway and its original platform/gateway Terraform state.
It retains the target's gateway configuration and verifies existing integrations
after setup. It does not build or redeploy the core platform.
Use `--update --gitlab on` without `--gitlab-only` for the full upgrade and to
complete missing worker or Product automation prerequisites. A successful
`--gitlab-only` result establishes hosting readiness, not agent execution.
In full updates, omitting `--gitlab` retains the installed selection; `--gitlab off` skips this
module's stage and preserves its existing service and data. Uninstallation is a
separate, explicitly reviewed operation.

The installer discovers the account's VPC, EKS, Cognito and dashboard bindings;
it does not reuse another account's checked-in GitLab settings. Optional
`--gitlab-config /private/gitlab.json` supplies reviewed sizing, private DNS,
certificate and backup choices. Invalid configuration and missing local
dependencies fail before provisioning. Scoped IAM prerequisites must be
available to the deployment identity; the installer never expands its own
access. The plan-only path records the exact GitLab infrastructure plan and IAM
prerequisites. Routing and runtime steps remain deferred: the normal deployment
plans routing with concrete load-balancer/origin identifiers and verifies the
running service. An infrastructure preview alone does not establish deployment
readiness.

The command configures the host, signing keys and reconciler credential, waits
for service readiness, applies the Product reconciler, and verifies routing and
runtime activation before reporting success. Retain its printed private plan
and receipt directory. Failed or interrupted runs must be diagnosed and then
rerun through the same entrypoint; existing repositories and credentials are
preserved, and a fresh saved plan is checked before any apply. Full-install
recovery also has a `gitlab` checkpoint after frontend/Product activation.

GitLab hosting does not select CI runners. A full installation with agents
selected automatically enrolls current and future repositories below each
active Product's GitLab home. Initialize a repository's default branch and use
an authorized agent mention in a real issue to start work; normal membership,
model and budget checks still apply. No manual configuration-fragment merge or
webhook-token setup is needed for native Product repositories. Existing legacy
webhooks are retained; native setup does not create an unused shared secret.
GitLab Product homes depend on Product profiles: a fresh
`--gitlab on` installation automatically selects Product profiles when their
mode is omitted, and rejects an explicit `--product-profile off`. Guided Product
Onboarding remains independent. Existing installations retain their Product
selection; if profiles are disabled, use a full
`--update --gitlab on --product-profile on` to enable both in the same run.
`--gitlab-only` requires compatible, enabled Product profiles and never changes
core Product admissions itself.
See [GitLab Product homes](../../modules/source-control/gitlab/docs/product-homes.md)
for the authentication and membership contract.

## 3. Sign in and connect GitHub

Full deployment includes the gateway, frontend, broker, first administrator,
agent factory and webhook stack. Use the dashboard URL and administrator setup
reported by the deployment.

**GitHub App setup comes after installation.** As `platform_admin`, open
Settings → Connections → **Set up GitHub App**, then complete the browser flow
and installation. Existing upgrades preserve the App configuration. Source
repository access through `gh` is separate from this runtime App connection.

Reviewer CI and merge delivery require the App's **Commit statuses: Read-only**
and **Administration: Read-only** repository permissions. These let ADP read
commit-status checks and branch protection. New App registration requests both.
For an existing App, its owner must add any missing permissions in GitHub App
Settings → Permissions and accept the updated permissions on its installation.
Then use Settings → Connections → **Re-validate config** to check the App again.
A reviewer reporting `review_checks_unavailable` can be waiting for these
permissions; after they are accepted, its existing CI-observation retry can
continue without a new agent run. Do not remove CI or branch-protection checks.

## 4. Verify and recover

Check the deployment's exit status and receipt. Verify the dashboard loads and
its `/api/health` response contains `{"status":"healthy"}`; an HTTP 200 alone
can be the frontend fallback page. Full deployment also requires ready factory
and hosted coding workers, with new-job startup enabled. The installer checks
this before reporting success. Use the [phase reference](deployment-reference.md) and
[resource manifest](deployment-manifest.md) for detailed checks.

A real GitHub issue-to-agent round trip is a separate smoke test after App setup;
it posts to GitHub and runs a model. Agents need explicit authorization for that
external test.

If a run fails, retain its output and journal, diagnose the failed phase, and
retry the same version after resolving the cause. Do not automatically add
`--confirm-destructive` to bypass an upgrade refusal. See
[upgrade recovery](platform_upgrades.md#8-failure-handling-and-rollback).
Deploying older code is not an automatic database rollback.

## Remove a deployment

Preview teardown and validate the destroy plans:

```bash
./platform/scripts/undeploy.sh --aws-profile customer --dry-run
```

After reviewing it, run without `--dry-run` and follow its account confirmation.
The Terraform backend, GitHub credentials and their encryption key survive by default.
Teardown stops at the first failure; retain its private evidence and rerun after
resolving the reported cause. See the
[teardown reference](deployment-reference.md#teardown) before removing those.

Before reinstalling after teardown, reconcile retained resources with Terraform
state; retained resources detached from state may require reviewed imports. See
[agent reinstall guidance](deploy-with-agent.md#reinstall-after-teardown).

For maintainers publishing prebuilt artifacts through integration-test and
pre-production, use [internal release promotion](release-promotion.md). That
pipeline is separate from customer GitHub Release selection.
