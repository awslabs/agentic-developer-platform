# First-time optional Dev Box setup

Add Dev Box to an existing compatible ADP gateway through the normal release
installer. It provisions the module's EC2 image builder, encrypted storage,
networking, IAM, launch template, controller
and admission policy. The first image build includes the pinned Crew profile,
Claude Code, Codex and ADP CLI through the existing Crew release pipeline.
Owner login and host enrollment happen through ADP after installation.

## Customer configuration

Use the target AWS profile and an existing ADP organization owned by the intended
user. Obtain the VPC/private subnet IDs, gateway security group, API execution
ARN and run-registry ARN from that target's deployed platform. The subnet list
must cover the guest and image builder. Private subnets need the platform's
normal egress for image builds. Choose a model already usable through this
target's gateway and explicit infrastructure limits/rates for this organization.
The Dev Box infrastructure budget does not supply or expand model budgets.

Keep this JSON outside source control. The following values are illustrative;
replace them with your target bindings and chosen limits. Monetary rates must
be decimal strings, and disk/hour/count limits must be JSON integers. This input
path does not copy development configuration. Omitted `max_live_boxes` defaults
to 100; running capacity, storage, hours and budget remain explicit inputs.

```json
{
  "account_id": "111122223333",
  "environment": "dev",
  "region": "us-east-1",
  "foundation": {
    "deployment_id": "customer-dev-box",
    "policy_org_id": "customer-org",
    "vpc_id": "vpc-00000000000000000",
    "private_subnet_id": "subnet-00000000000000000",
    "gateway_security_group_id": "sg-00000000000000000",
    "gateway_execute_arn": "arn:aws:execute-api:us-east-1:111122223333:abc123/dev",
    "run_table_arn": "arn:aws:dynamodb:us-east-1:111122223333:table/adp-dev-webhook-events",
    "crew_model_id": "replace-with-qualified-gateway-model",
    "instance_size": "m6i.xlarge",
    "template_revision": "r1",
    "workspace_disk_gb": 50,
    "max_disk_gb": 50,
    "max_live_boxes": 100,
    "max_running_boxes": 100,
    "max_storage_gb": 15000,
    "max_running_hours": 400,
    "lease_mode": "inactivity",
    "max_lease_minutes": 30,
    "idle_stop_minutes": 4320,
    "budget_usd": "250",
    "instance_hour_rate_usd": "0.2",
    "disk_gb_hour_rate_usd": "0.0001",
    "snapshot_gb_hour_rate_usd": "0.0001",
    "snapshot_retention_count": 2,
    "snapshot_max_gb_per_owner": 100,
    "dashboard_enabled": true
  },
  "platform": {
    "vpc_id": "vpc-00000000000000000",
    "vpc_cidr_block": "10.23.0.0/16",
    "endpoint_subnet_ids": ["subnet-00000000000000000"],
    "build_subnet_id": "subnet-00000000000000000",
    "create_ssm_endpoints": true
  }
}
```

The 100 live slots include running and stopped boxes, plus released boxes with
retained resources. This is capacity; installation does not create 100 EC2
instances. The example admits up to 100 running boxes while independently
enforcing storage, cumulative running hours and infrastructure budget. Those
limits may be reached before all live or running slots are used. Its 15,000 GB
storage ceiling allows 100 workspace disks of 50 GB plus two snapshots each;
choose explicit lower values for a smaller installation. Existing explicit
limits always take precedence over defaults.

New canonical installations use `lease_mode="inactivity"`: a box shuts down after
72 hours without developer or assistant activity. Command starts, observable CPU or I/O progress from tracked shell jobs, and
active assistant operations count as activity. An open idle terminal, a silent
sleep or remote wait, or background daemon presence alone does not. The controller renews the same host run in
30-minute budget windows; renewal itself never resets the inactivity clock.
`lease_expires_at` reports the current authorized window, while
`inactivity_shutdown_at` reports the inactivity deadline. Storage, cumulative
running-hour and dollar limits can stop a box sooner. Missing infrastructure
accounting, revoked host authority or failed renewal also lets that short window
expire safely; a 72-hour setting does not reserve 72 hours of compute in advance.

An update that omits `lease_mode` preserves the published mode. Older stages
without a published mode remain `fixed`, with their existing explicit timeouts
or legacy Terraform defaults. Select inactivity explicitly to opt in. Bounded
tests can keep `lease_mode="fixed"` and their approved `max_lease_minutes`; fixed
leases always stop at that deadline even when work is active. Existing enrolled
hosts need a Crew image containing the renewal helper and matching receipt reader
before inactivity mode can extend their windows.

For existing private-DNS SSM endpoints, set `create_ssm_endpoints=false` and add
`existing_ssm_endpoint_security_group_id` to `platform`; preserve their original
owner. Optional foundation inputs are `max_live_boxes`, `private_subnet_ids`,
`allowed_sizes`, `fallback_sizes`, `instance_hour_rates_usd`, `rds_resource_id`, `rds_username` and
`snapshot_schedule`. Each additional admitted instance size requires its own
explicit rate. The installer discovers the live gateway IRSA role, EKS OIDC,
RDS resource, registry encryption key and private STS endpoint groups as before.
An alternate RDS username must be supplied explicitly. Leave identity/image
outputs to the module rather than adding arbitrary Terraform variables.

## Install or update

The operator needs the usual [deployment prerequisites](deploy-quickstart.md),
plus Python `boto3`, `tar` and `sha256sum` for the Dev Box release/runtime checks.
The canonical build runs in CodeBuild; local Packer, a local Crew installation
and guest API-key copying are unnecessary.

```bash
AWS_PROFILE=customer aws sts get-caller-identity

# Add the optional module to a compatible existing gateway:
ADP_DEV_BOX_VERIFY_LIVE=false ./deploy.sh --aws-profile customer \
  --release <exact-release> --env dev --region us-east-1 --update \
  --dev-box-only --dev-box-config /private/dev-box.json
```

For an existing target's full platform update, use
`--update --dev-box on --dev-box-config /private/dev-box.json` instead of
`--dev-box-only`. This configuration path requires the gateway's actual network,
API, organization and qualified model to exist already; it does not discover
future bindings for a fresh full-platform installation. Pass the same reviewed
JSON on future published-release Dev Box updates; the launcher does not copy a dirty checkout's
inputs. `--dev-box off` skips the module and cannot combine with its config.

With `dashboard_enabled=true`, the installer also updates the existing gateway
and frontend through their normal release checks. It creates the Crew dashboard
edge through gateway Terraform, using CloudFront's hostname for a first setup,
and reuses an existing configured Crew edge on updates. The selection and origin
are retained for later upgrades. Dev Box works independently of the chat surface;
the account's chat settings are preserved. Keep the release checkout and wait
for the complete installer result before opening the Dev Box.

The JSON's account, environment and region must match the active target before
any provisioning. The release checkout retains rendered private inputs and the
module's receipts under `.adp-dev-box/<env>/release`. The existing canonical
states remain `<env>/modules/dev-box-platform/terraform.tfstate` and
`<env>/modules/dev-box/terraform.tfstate`. Updates use fresh saved plans and the
normal destructive-change checks.

The stage builds the bundle and Crew AMI using `release-crew-image.sh --pin`
when no image/profile is published or the committed guest build inputs change.
Normal full updates automatically deliver changes to guest helpers, Crew runtime,
clients, CLI, assets and build pins. A verified AMI with the same guest inputs is
reused across unrelated gateway changes. Both builds verify the complete committed
source archive, and the AMI records its guest source fingerprint. Legacy images
without that fingerprint are reused only when their recorded source is available
and proves the same inputs; otherwise they are rebuilt. Ownership or release-pin
mismatches stop the stage before the foundation runs.

Deliberate rebuilds remain `deploy-dev-box.sh --build-image`. Existing
`user-data` deployments retain their persisted mode and pinned-bundle path when
the JSON is rendered again. The config renderer leaves bootstrap mode omitted;
the stage uses the live SSM selection and defaults to image only when absent.
No recursive stage apply or manual second image command is needed for a
first image-mode install.

The image release can publish `crew-model-id` before the foundation exists.
The installer verifies that pin against the selected account, model, image,
profile and image source, then adopts only that parameter into the original
foundation state before planning. Adoption leaves its live value, version and
metadata unchanged; the normal plan adds the foundation ownership tags.
Already-managed parameters follow ordinary Terraform updates, including an
explicit model change. Conflicting pins are refused without overwriting them.
The private release directory retains `crew-model-pin-adoption.json`.

## Owner setup and a real query

The command above disables the automatic lifecycle smoke so the owner's first
box remains available for a query. The default `verify-dev-box.py` smoke can
release/delete a workspace and does not enroll the host. The deeper
`verify-owner-paths.py` exercises stop/start and, by default, replacement; use
those tests only when that lifecycle is intended.

1. Sign in to the installed gateway as the normal owner of `policy_org_id`.
   Use the existing owner browser or isolated ADP CLI session. Open **Settings →
   Dev Box** (`/settings/dev-box`) and choose **Provision and open my Dev Box**
   (or **Open my Dev Box** for an existing box). The former Runtime page is now
   part of this page. Browser access needs no local CLI installation. The normal
   APIs are `GET /cloud-desktops/policy` and idempotent
   `POST /cloud-desktops/ensure` with `{"template":"assistant","profile":"crew"}`.
2. Wait for that box and machine generation to reach `running`; match its EC2
   ownership tags and SSM `Online` status. **Open my Dev Box** performs the owner
   enrollment: fetch `/cloud-desktops/{id}/host-enrollment-key`, create the
   enrollment, seal its challenge with the published RSA key, and submit it to
   `/cloud-desktops/{id}/host-enrollment/{device_id}/sealed`. The bounded
   `enroll()` helper in `verify-owner-paths.py` implements this same handshake
   without logging challenge material. Do not copy an enrollment from another
   owner, environment or generation.
3. Require `/crew/target` to report ready with `target_kind=ec2-instance` and the
   exact box/generation. Open the Crew dashboard through the normal owner
   handoff before the first model query over SSH. For SSH, install the ADP CLI on
   the owner's laptop from this gateway's **Apps & CLI Setup** (`/setup`), open a
   new terminal for its PATH change, and follow the Dev Box page's **Connect via
   SSH** instructions. They include OpenSSH (with `ssh-keygen`), AWS CLI v2, the
   Session Manager plugin, normal `adp login`/`adp status`, and
   `adp devbox ssh-config <box-name-or-id>` / `adp devbox ssh <box-name-or-id>`.
   For SSH-only use, local Claude Code, Codex and Node.js are unnecessary.
   The guest already has the tools, and its managed wrapper provides the
   enrolled host's model binding; a guest `adp login` or tool reinstallation is
   unnecessary. In the first guest shell, run `adp status --json` before either
   client and require `mode: host-run`. Check `claude --version` and
   `codex --version`, then use the bundled client commands.
4. Run a short real query on that host, for example
   `claude --print --max-turns 1 --tools '' 'Reply with exactly: ADP-DEVBOX-OK'`.
   Require the actual reply plus matching owner/host-run usage in the gateway.
   Operator tests can use the [controlled Claude acceptance example](../kiro-crew/ssh-audit.md#model-reply-acceptance).
   Also submit a short message in the Crew dashboard if testing that surface.
   Installed binaries, EC2 readiness and HTTP success alone do not prove a
   model answered. The transport-only `owner_paths_host.py` probe is supplemental.
5. Record release/source, image/profile, box/generation, ready target, actual
   query response, usage/cost and retained health. Keep credentials, enrollment
   challenges and handoff URLs out of receipts. Stop or release the box through
   the normal owner controls according to its intended retention policy.

Installation and owner acceptance are separate results: report the real query
as passed only after these owner checks succeed.
