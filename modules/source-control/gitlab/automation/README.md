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

## One-time platform deployment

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

The result is **prepared**, with `activation_performed=false`. Preparation does
not establish live worker qualification, enable Product story dispatch, accept a
flow or start agents. Complete these remaining stages through the platform's
canonical deployment controls:

For an isolated GitLab qualification before shared-worker admission, select
`--prepare-credentials` on this helper instead of activating the ordinary
runtime. This separate optional stage requires the matching deployed gateway,
unchanged IAM, and the original automation backend. It configures only the
reconciler's exact credential-store access and processes explicit Product owner
requests. Use `--plan-only` for its native and Terraform preview. The
[qualification guide](../qualification/README.md#prepare-the-product-through-its-owning-api)
gives the complete command and owner API sequence. Basic `--gitlab on` remains
the hosting selection; it does not claim shared agents are qualified.

1. Review the saved plan and apply the registry/access prerequisites as above.
2. Deploy the reviewed gateway (including its migration and home-reconciler
   image), frontend and GitLab webhook code through the normal source gates.
3. Preserve existing release inputs and merge the generated `gateway.tfvars.json`
   and `webhook-ingress.tfvars.json` fragments into their canonical release
   configuration. They select GitLab ingress and wire the registry. The webhook
   module also grants only the existing protected root-admission route; automatic
   registration does not enable legacy shared-token modes. Both webhook packages
   are published by source deployment; release deployment uses its verified
   immutable artifacts.
4. Complete [protected-worker qualification and admission](../../../../docs/security/terraform-worker-rollout.md).
   Merge `runtime-configmap-data.json` into the GitLab-owned `adp-gitlab-runtime`
   ConfigMap in `adp-gateway`, preserving existing entries. Roll out the gateway
   and home reconciler with the reviewed image. The home deployment consumes
   this optional ConfigMap; deployments without automation retain their current
   behavior.
5. Verify automatic Product setup, then create a repository in its GitLab home and
   initialize its default branch. Mention an allowed agent in a real issue;
   verify the root, Product/Project attribution, activity, update and MR. Verify
   credential renewal without revoking the prior token and confirm repeat
   reconciliation creates no extra bot or hook.

For API clients, `GET /v1/products/{id}/gitlab/automation` returns status and a
revision. `PUT` accepts `enabled`, `personas`, and `expected_revision`. Repeating
an identical selection is idempotent; stale conflicting changes receive HTTP
412. Neither endpoint accepts credentials, webhook URLs, tenant IDs or provider
project IDs from the caller.
