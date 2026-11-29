# Automatic Product GitLab agents

GitLab agents are provisioned automatically by the same worker that creates the
Product's GitLab space. No enable action or Product page visit is required.
In **Product → Profile → Manage connections → GitLab home**, view setup progress
and connected repositories, choose allowed agents, or pause/resume agents.
The Product's current human authority is checked before settings are saved.

The existing home reconciler discovers current and future repositories below
the verified Product group, including its subgroups. It installs a dedicated
Developer bot, a project-specific issue/note webhook, Product attribution and the
default Codex personas. New repositories use the active Base project; an
existing explicit ADP Project mapping is preserved. It does not create a starter
repository or change repository content. A repository needs an initial branch
before an agent can raise a merge request.

Existing active Products without automation settings are configured on their
next reconciliation pass. Explicit pauses, saved persona selections and existing
repository mappings are preserved. Archived or retired Products are not enabled.
Space and bot provisioning does not start an agent run; an authorized mention or
delivery-flow dispatch is still required.

Developer, Reviewer, Architect, Product, PM and Intent Refinement are selectable.
Operations continues to require a separately registered, expiring task scope;
the Product action does not grant infrastructure operations authority. Existing
bounded Operations registrations are not carried into the automatic persona
selection. Human Product/team checks, agent budgets and delivery-flow approvals
remain in force.

Pausing automation blocks each dedicated repository bot and revokes its
credentials when GitLab retains the bot's membership. Resuming restores the
same bot with a fresh token. This retirement requires proof that the bot belongs
only to that repository; human users and identities shared with other projects
are never blocked by this path.

## Credential lifecycle

Credentials stay in Secrets Manager, outside SQL, Terraform state and logs.
Project tokens last 30 days and are renewed within seven days of expiry. The
reconciler creates a replacement PAT for the same project bot, verifies it, then
stores and reads back the new value. The previous token expires naturally,
allowing existing jobs to finish. It does not use GitLab's immediately revoking
rotation endpoint. Failed candidate writes are reconciled before another
candidate is issued; hooks reuse their saved random token across retries.

The dedicated administrator token is similarly renewed within fourteen days of
its 90-day expiry. Normal renewal requires the reconciler to remain available.
After an outage lasting beyond the administrator token's expiry, restore the
dedicated credential using the existing instance-local provisioning procedure.
The administrator credential is never supplied to gateway requests or jobs.

The DynamoDB registry holds immutable bindings and webhook token **hashes**.
Only the isolated reconciler writes it; gateway/engine read bindings and ingress
reads one project. Registrations have a short health lease and current Product
controls are rechecked during execution. Tombstones are retained so disabling
automation cannot expose a superseded static registration. Adoption preserves
the original bot identity and allows already signed static runs to finish only
while their current Product and persona authority still holds.

## Delivery-flow review and merge

Workers keep Developer project bots. Gateway and the scheduled delivery-flow
engine use the accepting human's temporary native OAuth to inspect CI settings
and merge protected branches. The current accepted plan, repository binding,
Product membership and native permissions are rechecked; tokens are revoked
when each operation finishes. Native CI and branch protections still apply.

For the scheduled engine, set `flow_engine_role_name` in the existing GitLab
`infra` deployment to `adp-<environment>-orchestration-tick-role`. Review and
apply the signing-key resource policy and engine policy together. They grant
only the exact signing-key read and GitLab URL lookup, while denying key writes
and GitLab administrator credentials. Shared worker roles cannot be enrolled.
The engine uses its existing `ENVIRONMENT` setting; Gateway's `BG_ENVIRONMENT`
takes precedence when present. Browser-session secrets are not engine inputs.

## One-time platform deployment

Select GitLab in a full installation with hosted agents:

```bash
./deploy.sh --aws-profile customer --release <published-tag> --gitlab on
# For an existing platform:
./deploy.sh --aws-profile customer --release <published-tag> --update --gitlab on
```

The launcher prepares the original automation backend, passes its registry
bindings into the canonical gateway and webhook plans, verifies protected
workers, then activates and checks Product reconciliation. No manual fragment
merge, shared webhook secret, or separate activation command is needed.
Existing legacy webhook consumers retain their configuration and credentials.
The install starts no agent run; acceptance uses an authorized mention in an
initialized repository. A deliberate worker maintenance pause and each
Product's explicit disabled or credential-only intent remain unchanged.

`--gitlab-only` and agent-excluding maintenance scopes configure hosting only.
They do not establish native automation readiness. Use the full update command
above to complete missing worker or repository automation prerequisites.

### Advanced prerequisite preparation

All provisioning resources live in `automation/infra`, within the GitLab module.
The canonical preparation helper discovers the target's original platform,
gateway, webhook and GitLab state, and uses the automation module's own backend.
It creates a
registry and scoped policies on the existing home-reconciler, gateway, tick and
webhook roles. It creates no identity, trust, instance or runner resources.
Project secrets are created under `adp/<environment>/gitlab-automation/` with
ownership tags; explicit resource policies exclude shared workers. No per-repo
IAM deployment is needed afterward.

```bash
# AWS_PROFILE selects the already-confirmed target account.
python3 modules/source-control/gitlab/scripts/deploy-gitlab-automation.py \
  --account 123456789012 --env test --region us-east-1 \
  --work-dir /private/gitlab-automation --plan-only
```

The private directory contains the saved plan, exact four IAM policy documents,
role bindings and import identifiers in `iam-prerequisites.json`. No PassRole
grant is needed. The plan refuses deletions and replacements. Re-run without
`--plan-only` to apply a freshly generated plan within the reviewed scope. If
scoped prerequisites were provisioned separately, add `--import-existing-iam
--require-no-iam-changes`: the helper verifies every policy against the canonical
JSON before importing into the original backend, retains the old plan as
evidence, and creates a fresh plan. It never replays the create plan.

When only some prerequisites were provisioned, use
`--iam-import-manifest /private/selected-imports.json --import-only`. The manifest
contains `schema_version: 1`, the exact `account_id`, `region`, `environment`,
`principal_arn` and `backend` from the reviewed handoff, plus an `imports` array.
Each selected entry contains its exact `address`, import `id`, `role_arn` and
materialized `policy` object. These must match the newly generated canonical
plan and the live policy document. Other missing policies are not imported.
The helper preserves the prior plan, imports only the selected addresses,
requires their new plan actions to be unchanged, and verifies prerequisite owner
states. Status **imported** means the fresh plan is ready for review; no apply or
activation occurred. Re-run without import flags to apply remaining resources.

The standalone helper result is **prepared**, with `activation_performed=false`.
Preparation does not establish live worker qualification, enable Product story
dispatch, accept a flow or start agents. The full deployment command above
automatically consumes these prerequisites and completes runtime configuration.

For an isolated GitLab qualification before shared-worker admission, select
`--prepare-credentials` on this helper instead of activating the ordinary
runtime. This separate optional stage requires the matching deployed gateway,
unchanged IAM, and the original automation backend. It configures only the
reconciler's exact credential-store access and processes explicit Product owner
requests. Use `--plan-only` for its native and Terraform preview. The
[qualification guide](../qualification/README.md#prepare-the-product-through-its-owning-api)
gives the complete command and owner API sequence. This advanced stage remains
inert when the full installer later activates ordinary Product automation:
an explicit credential-only Product request is preserved.

For an already enrolled runtime that needs the native AWS DevOps credential
reader configuration or reconciler source update, use the separate maintenance
mode after deploying the matching committed Gateway source:

```bash
python3 modules/source-control/gitlab/scripts/deploy-gitlab-automation.py \
  --account "$ACCOUNT_ID" --env "$ENVIRONMENT" --region "$AWS_REGION" \
  --work-dir /private/gitlab-native-credentials-refresh \
  --refresh-native-credentials --plan-only
```

Earlier enrolled installations may predate `/adp/{env}/gitlab/enabled`.
Only this explicit maintenance mode accepts an absent marker, and only with
both original state lineages, all six original automation resources, the exact
enrolled runtime output, and the same strict live registry, role, source and
runtime proofs. An explicit value other than `true` still stops maintenance.
The installer rechecks the selection before writes and never creates or changes
the marker. Ordinary installation and `--plan-only` without this mode retain
their canonical hosting/SSO gate.

Review the private `native-credentials-refresh-preview.json` and complete
original-backend Terraform plan, then run the same command without `--plan-only`.
Every invocation generates a fresh plan. All six managed resources must be
unchanged; no IAM, Terraform apply/import, worker activation or provider
reconciliation pass occurs in this mode. The only permitted Terraform output
delta is the exact addition of `ADP_GITLAB_NATIVE_CREDENTIAL_READERS` to the
existing runtime output. It is reported as an output-only delta, not a zero-change
plan. To reconcile that recorded output, use a separate fresh normal helper
plan/apply with `--require-no-iam-changes` against the same original backend,
after the ordinary canonical hosting gate is satisfied, then generate a new
maintenance preview. A pre-marker maintenance run retains the harmless output
delta without writing state. Do not replay an older plan or create a marker by hand.

The maintenance action adds only that missing key to the original
`adp-gitlab-runtime` ConfigMap and rolls only `gitlab-home-reconciler` to the
immutable image read from the deployed, source-verified Gateway. Gateway updates
intentionally do not roll this reconciler. This mode verifies the old reconciler's
health and original role before changing its image, and verifies matching source
in both runtimes after rollout. There is no caller-supplied image override.
It uses Kubernetes UID/resourceVersion checks and a deterministic rollout annotation.
It refuses different readers, shadowing environment sources, uncommitted or
unhealthy source, and changed ownership. Runtime readback confirms the exact
reader pair, existing automation configuration, Product intent and worker pauses.
Existing reconciler work continues under its saved owner intent; the installer
does not create credentials, call a bot API, change Product settings or start a
Task. A partial or uncertain patch requires a fresh preview; an already installed
matching key and rollout converge without another mutation.

After the full installer succeeds, create a repository in its GitLab home and
initialize its default branch. Mention an allowed agent in a real issue;
verify Product/Project attribution, activity, the resulting update and merge
request. Model explanation status `not-configured` means no personal override;
a selectable, proven system default remains usable.

For API clients, `GET /v1/products/{id}/gitlab/automation` returns status and a
revision. `PUT` accepts `enabled`, `personas`, and `expected_revision`. Repeating
an identical selection is idempotent; stale conflicting changes receive HTTP
412. Neither endpoint accepts credentials, webhook URLs, tenant IDs or provider
project IDs from the caller.
