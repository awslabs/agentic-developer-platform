# GitLab CLI and human API

## Use hosted GitLab after ADP login

Your ADP login needs a verified email and current membership of the Product's
team in the selected organization. Open **Products**, choose your Product and
wait for its GitLab home to be ready. Ask your ADP administrator for team access
if needed. If GitLab reports that an email is required, verify it with your
sign-in provider and sign in to ADP again. For GitHub sign-in, the ADP GitHub
App also needs **Email addresses: Read-only** permission; your administrator
can configure that permission.

Install GitLab CLI (`glab` 1.125.0 or newer) and Git, then run `adp login`.
ADP configures native glab OAuth and an HTTPS Git credential helper automatically.
There is no second GitLab login, password, PAT, or SSH key to copy. For an
existing ADP login, run `adp gitlab setup` once after upgrading the ADP CLI.

```sh
adp login
git clone https://adp.example.com/gitlab/tenant-example/product-example/service.git
cd service
git switch -c my-change
# Edit and commit your changes.
git push -u origin my-change
glab mr create
```

Use the real HTTPS clone URL from the Product's GitLab home. In the repository,
glab selects the host from its Git remote. Outside a repository, select that host
with glab's `--hostname` option where supported, or `GLAB_HOST`. SSH transport
uses GitLab's separate SSH authentication and is not configured by this flow.

ADP checks current human and Product membership before issuing a one-use,
60-second assertion with a CLI-specific audience. Only this assertion reaches
the configured GitLab receiver. GitLab issues user OAuth credentials with
`api read_user write_repository` scopes and a two-hour access-token lifetime;
native glab refreshes them automatically. Native Product membership, branch
protection and GitLab permissions still decide what the user may read or push.
Membership removal takes effect after successful home reconciliation, as for
browser sessions. An ADP login alone does not grant access to every Product.

Credentials are stored in glab's private mode-0600 configuration. ADP uses no
administrator token and never puts credentials in command arguments or Git
remote URLs. The Git helper answers only the configured HTTPS host/path and
leaves refresh-token handling to glab. Existing credentials for other GitLab
hosts are preserved. An existing independently authenticated account on the
same host is reported as a conflict; use a separate `GLAB_CONFIG_DIR` or log out
that glab host before adopting ADP authentication. Different ADP deployments
sharing a GitLab hostname require separate `GLAB_CONFIG_DIR` directories.

`adp logout` revokes this machine's native OAuth grant and clears its managed
local GitLab credentials. Use the same `GLAB_CONFIG_DIR` for login and logout.
If remote revocation fails, local credentials are cleared and the CLI reports
how to revoke ADP CLI under GitLab's Authorized Applications. GitLab's refresh
grant has its own lifecycle: merely expiring an ADP access token does not revoke
it. Server administrators can block the native user or revoke the application.

## Start Product agent work or CI

Open **Product → Profile → Manage connections → GitLab home** to check connected
repositories, allowed agents and your model readiness. Complete any required
selection in **Settings → Agent Models**. Once ready, include an allowed
mention shown in the Product panel in a GitLab issue or issue comment, for
example `@agent-codex-developer` with the task and acceptance criteria. AI-DLC
uses `@agent-aidlc`; request Reviewer work with `@agent-codex-reviewer` in a
merge request comment. See the [agent catalogue](../agent-catalogue.md) for the
supported mentions.

CI pipelines use the repository's `.gitlab-ci.yml` and require a group runner
configured for the Product's GitLab group. Ask your ADP administrator to confirm
runner availability before the first pipeline. GitLab hosting and agent setup
do not configure that runner fleet. Build/test jobs do not need an AWS
environment; authorize one in **Product → Profile → GitLab CI** only when a job
needs its connected AWS role.

## Repository associations

Source implementation for #5635. It supports administrator-selected, deployment-approved GitLab base URLs and operator-approved immutable project roots. It does not deploy GitLab, create OAuth consent, reuse workload credentials or send ADP tokens to a GitLab host.

## Existing integration inventory

- `src/auth/gitlab_sso.py`: authenticated `/auth/gitlab-sso` mints a one-minute JWT for the platform GitLab instance from SSM `/adp/<environment>/gitlab/url`; `/.well-known/jwks.json` publishes its verification key. Neither endpoint manages project connections.
- `frontend/src/services/gitlabSso.ts`: browser SSO entry point. Source-control infrastructure in `modules/source-control/gitlab/infra` supplies the URL, signing-key integration and separate test-project parameters.
- `webhook-ingress/lambda/gitlab/handler.py`: verifies GitLab delivery. Protected mode requires an instance/project-qualified webhook token registry and immutable numeric GitLab user ID. Shared legacy tokens cannot authenticate protected project roots.
- `src/agentauth/external_roots.py`: operator-owned `ADP_MODEL_ROOT_BINDINGS` authorizes exact ingress producer role, tenant, GitLab instance, numeric project ID, repository path and personas. A verified `gitlab` identity is keyed as `https://instance#NUMERIC_USER_ID`. This producer/worker authority is not exposed to CLI callers.
- There was no human project lifecycle API. The new `/gitlab` adapters use existing tenant settings, vault metadata and identity rows; no second credential store or schema migration is introduced.

Platform base URLs come from the SSO SSM parameter. External base URLs are admitted only when already present in the deployment's protected root registrations. Each base URL receives a stable provider ID and revision. CLI flags accept those IDs, never arbitrary URLs. External GitLab SSO remains unverified by this adapter.

## Commands

```sh
adp gitlab status --json
adp admin gitlab status --json
adp admin gitlab configure --provider PROVIDER_ID --expect-provider-revision PROVIDER_REVISION \
  --operation-id UUID --dry-run
# First configuration omits --expected-revision. Later writes require the revision from status.
adp credential add --service gitlab --label project-access --type api_key \
  --value-file ./private-pat --operation-id UUID --yes
adp gitlab status --repo group/project --credential CREDENTIAL_ID --json
adp gitlab connect --repo group/project --project-id 42 --credential CREDENTIAL_ID \
  --expect-provider-revision PROVIDER_REVISION --expected-revision TENANT_REVISION \
  --operation-id UUID --dry-run
adp admin gitlab revalidate --repo group/project --credential CREDENTIAL_ID --json
adp gitlab disconnect --repo group/project --project-id 42 \
  --expect-provider-revision PROVIDER_REVISION --expected-revision TENANT_REVISION \
  --operation-id UUID --dry-run
```

All six commands support `--json`. Replace `--dry-run` with `--yes` after reviewing a mutation. Previews read ADP metadata only; they do not resolve secret values or contact GitLab. Configuration requires platform administrator privileges. Connect and disconnect require the signed-in human and selected tenant. Status can run with no GitLab provisioned and reports an empty approved-provider list.

Use an owned user-scope GitLab vault credential. The referenced token needs provider API read access (`read_api` where supported); the corresponding human must have GitLab Maintainer access to the project. Shared bot/org/workload credentials are refused. The gateway calls only the approved base URL's `/api/v4/user` and `/api/v4/projects/<encoded-id-or-path>`, with redirects disabled. It verifies numeric identity, project ID, exact namespace/path and provider permission before binding. Tokens are never returned or saved by this helper. The verified identity provenance is `credential_verified`, not fabricated OAuth approval.

Connect reuses an operator-approved project/root and existing webhook. If exact instance/project/tenant/namespace admission is absent, the server refuses with an operator-approval action. An operator must provision the intended webhook and protected ingress registry using the existing deployment procedures; this CLI cannot grant producer roles or mint webhook authority. There is no duplicate webhook creation path. For a rename, the operator first updates the root registration for the same numeric project. The owner then connects that ID with its newly verified path and current tenant revision; admission refuses a stale managed path until this reconciliation completes.

Disconnect leaves an owned association tombstone that denies new protected model roots for that project. It retains the external project, hooks, credential and identity. Already-running work is not canceled; use Activity remote controls separately. Untouched legacy integrations are unchanged. Only the association owner can disconnect it. A provider change requires disconnecting active managed projects first; older tombstones remain effective.

## Human HTTP contract and recovery

| Method/path | Purpose |
|---|---|
| `GET /gitlab/status?repo=...&credential_id=...` | Own metadata; optional live project readback using an owned vault reference |
| `GET /gitlab/admin/status` | Approved providers and selected tenant configuration |
| `POST /gitlab/admin/configure` | Select an approved provider; UUID operation and provider/tenant revision expectations |
| `GET /gitlab/admin/revalidate?repo=...&credential_id=...` | Read provider project state; no mutation |
| `POST /gitlab/connect` | Verify and bind exact `project_id`, `repo`, `credential_id` |
| `POST /gitlab/disconnect` | Tombstone exact owned `project_id` and `repo` |

Mutation requests contain `operation_id`, `expected_provider_revision`, and `expected_revision` (null only for the initial tenant configuration). Tenant-row locking serializes local changes. Exact operation replay returns the stored receipt and current revision; changed payloads or stale expectations are refused. Up to 256 operation receipts are retained without pruning; reaching the bound requires operator archival. A lost acknowledgement reports pending/unknown and never auto-replays. Inspect status and reuse the same UUID and input; a superseded receipt remains pending rather than claiming the old state is current.

Status reports `sso`, `identity_linked`, `project_access`, `webhook_delivery` and `agent_runtime` separately. A successful project API read establishes project access only. Webhook delivery and runtime remain `unverified` until independent live evidence is collected; no ping or local association marks a hosted task successful.

E30 joins the existing `story-reads`/default nightly harness. It checks served-CLI discovery, truthful unverified delivery/runtime, and invalid project refusal without provider writes. Full #5635 acceptance remains held for dedicated-project consent/connect, denied scope and rename drift, real delivered webhook/run/artifact, disconnect and verified cleanup. No shared GitLab changes are required for E30.

Self-hosted installations beneath a canonical path are supported, for example
`https://example.test/gitlab`. Provider identity retains that path, and API calls
use `/gitlab/api/v4/...`. Trailing slashes normalize to one provider; dot segments,
encoded paths, repeated slashes, userinfo, query/fragment and control characters
are refused. Paths never replace the approved authority; redirects remain disabled.

## Opt in protected projects without replacing legacy delivery

The webhook Lambda supports an explicit, default-off `gitlab_project_registry_enabled` Terraform option (`ADP_GITLAB_PROJECT_REGISTRY_ENABLED`). It uses a version 1 envelope in the existing protected webhook SecretString; it does not introduce another credential store. Keep the legacy token unchanged and give every opted-in numeric project a distinct random token of at least 32 characters:

```json
{
  "version": 1,
  "legacy_token": "EXISTING_SHARED_TOKEN_RETAIN_UNCHANGED",
  "projects": [
    {
      "instance": "https://approved.gitlab.example",
      "project_id": 123,
      "token": "OWNED_RANDOM_PROJECT_TOKEN_AT_LEAST_32_BYTES"
    }
  ]
}
```

This is protected operator configuration, not input to `adp gitlab configure` and not a file to commit with real tokens. With the new option off, existing scalar-token behavior remains unchanged, including JSON-shaped scalar values. The existing global `gitlab_model_policy_enabled` mode still accepts its project-list format and still refuses every legacy token. Enabling mixed mode cannot weaken that global setting.

In mixed mode a registered token authenticates only its exact immutable project ID and instance. An actionable event also requires an immutable numeric human ID; the existing gateway root-admission path then validates tenant, approved repository path, producer and persona before publication. A shared token is refused for any opted-in numeric project ID; it cannot downgrade that project to legacy handling. Other projects keep legacy handling, with no fabricated model root. Unknown tokens, malformed registries and duplicate or shared project tokens fail closed. Numeric project IDs are blocked from shared-token fallback across all registered instances, since a shared token alone cannot prove an instance.

The option enables the same existing Lambda-producer `execute-api:Invoke` policy for the exact `/roots/admit` endpoint as global protected mode. It changes no worker role or permission. Both options default false. Source changes do not apply infrastructure, switch a shared secret or install a project webhook. An operator must coordinate secret-format/flag activation and Lambda cache refresh; rollback must restore the matching original format and flags. No zero-downtime secret transition is claimed.

Readiness remains separate: even after provider project access succeeds, CLI status continues to report webhook delivery and agent runtime as `unverified` until actual delivery/run evidence exists. Regression scenarios cover an unchanged legacy project alongside an opted-in project, shared-token downgrade refusal, wrong numeric project, missing human, malformed registry, global-mode strictness and default-off compatibility. Dedicated live GitLab project approval, hosted delivery/artifact evidence and owned cleanup remain required for #5635 acceptance.
