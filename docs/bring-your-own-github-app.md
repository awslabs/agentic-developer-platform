# Bring Your Own GitHub App

How to connect a GitHub App you created yourself (or recovered from a failed
registration) to an ADP deployment, so that **agents can operate on your
repos** and **users can sign in with GitHub**.

ADP normally creates this App for you via the manifest flow (Settings →
Connections → *Set up GitHub App*), which bakes in every setting below
automatically. Use this guide when that flow isn't an option: you already have
an App, your org requires Apps to be created by a specific admin process, or a
registration attempt failed after the App was created on GitHub (the App
exists but ADP never captured its credentials).

> **One App does both jobs.** Since #2607, ADP uses a single GitHub App for
> the agent pipeline (webhooks, tokens, check runs) **and** for "Sign in with
> GitHub" (the App's *user authorization* / OAuth feature). There is no
> separate OAuth App. If you bring your own App, configure both halves or
> login will not work even though agents do.

The authoritative source for everything on this page is the manifest builder
in `modules/gateway/src/admin/connections/service.py::_build_app_manifest` —
if this doc and the code disagree, the code wins.

---

## 1. Values you need from your deployment

Every URL below is deployment-specific. Collect these first (your platform
operator has them; they are also in SSM / the deploy-instance issue):

| Placeholder | What it is | Where it comes from |
|---|---|---|
| `<WEBHOOK_URL>` | Webhook ingress endpoint, e.g. `https://<api-id>.execute-api.<region>.amazonaws.com/<env>/github` | SSM `WEBHOOK_URL` param published by the webhook-ingress apply |
| `<DASHBOARD_URL>` | CloudFront domain of the admin dashboard, e.g. `https://dxxxxxxxxxxxx.cloudfront.net` | SSM `/adp/<env>/gateway/cloudfront-domain` |
| `<AUTH_BROKER_URL>` | GitHub auth-broker endpoint, e.g. `https://<api-id>.execute-api.<region>.amazonaws.com/<env>/auth/github` | Gateway API GW (`/auth/github/{proxy+}` route) |

The API GW invoke URL that `<AUTH_BROKER_URL>` and §2.4's Callback URL are built
from is in SSM — this is the same value the manifest flow reads, so it is the
authoritative source for both:

```bash
aws ssm get-parameter --name /adp/<env>/gateway/apigw-invoke-url \
  --query Parameter.Value --output text
```

## 2. Create the App (or open your existing one)

Create at **your org** → Settings → Developer settings → GitHub Apps → New
GitHub App (or open the existing App's settings page). App names are globally
unique — prefix with your org name, e.g. `<your-org>-adp-agent-platform`.

**Where each setting lives.** On the *New GitHub App* form, everything below
is one page. On an **existing App's** settings page the sections are split
across tabs in the left sidebar:

| Doc section | Existing-App location |
|---|---|
| §2.1 webhook config, §2.4 callback URL + client secret | **General** tab |
| §2.2 permissions, §2.3 event subscriptions | **Permissions & events** tab — separate **Save changes** button; permission changes send existing installations a consent prompt that an org admin must accept before they take effect |
| §2.5 visibility | **Advanced** tab |
| §2.6 private key | **General** tab → *Private keys* |

### 2.1 Basic settings

| Field | Value |
|---|---|
| Homepage URL | anything (e.g. `https://github.com/apps/<app-slug>`) |
| Webhook → Active | ✅ checked |
| Webhook URL | `<WEBHOOK_URL>` |
| Webhook secret | generate one (`openssl rand -hex 32`) and keep it — ADP needs the same value (§4) |
| Setup URL | `https://dxxxxxxxxxxxx.cloudfront.net/api/admin/connections/github/install-callback` — your `<DASHBOARD_URL>` followed by **exactly** `/api/admin/connections/github/install-callback` |
| "Redirect on update" | ✅ checked (GitHub calls this *Setup on update*) |

Without the Setup URL + redirect-on-update, GitHub leaves the browser on
github.com after an install and the installation never attaches to an ADP
tenant (bug #2823). This is the single most commonly missed setting.

### 2.2 Repository permissions (for agents to operate on repos)

> **The manifest is authoritative.** The core permission table below is derived
> from `_build_app_manifest()` in `service.py`. Both the Connections UI and
> `register-github-app.sh` validate live App config against that function's
> output. If this table and the code disagree, the code wins.

The core permissions support the agent loop, including reading CI results,
dispatching or rerunning workflows, and publishing workflow repairs. They match
what the manifest flow requests. Repository administration remains separate.

Everything in this section is a **repository** permission: defined on the
App, but granted per installation and scoped to **only the repos selected at
install time** (§3) — even Contents: write is not org-wide. The org-wide
scopes (all read-mostly) are the separate organization-permissions table at
the end of this section. This distinction is usually what gets an enterprise
admin to approve: they pick the repos, and adding/removing repos later never
re-prompts for permissions.

**Core (required — the agent loop does not work without these):**

| Permission | Access | Why |
|---|---|---|
| Contents | **Read and write** | agents clone, branch, commit, push |
| Issues | **Read and write** | agents read task issues, comment progress, open child issues. Also covers conversation comments on issues *and* PRs — GitHub has no separate "comments" permission |
| Pull requests | **Read and write** | agents open/update PRs, post inline review comments |
| Checks | **Read and write** | agents publish check runs (pass/fail gates) |
| Actions | **Read and write** | agents inspect workflow runs, logs and artifacts, and dispatch, rerun or cancel CI workflows |
| Workflows | **Read and write** | agents publish workflow repairs under `.github/workflows/` |
| Deployments | **Read** | Engineering Insights reads deployment environments, commit references and outcomes |
| Metadata | **Read** | mandatory baseline (GitHub forces it) |

Agent tokens are narrowed to the repository assigned to the run. `Actions`
authorizes workflow execution and run/log/artifact access; `Workflows` authorizes
publishing changes under `.github/workflows/`. These are separate GitHub grants.
Accepted orchestration policies and independent reviewer tokens retain their
narrower permission sets; enabling the default does not override those policies.

For an existing App, enable missing permissions in **Permissions & events** and
**Save changes**. Then an installation owner must approve the requested update
under **Settings → GitHub Apps → Installed GitHub Apps → Configure**. Selecting
repositories alone does not request or approve new permissions. An App's configured
permissions and its installation's approved permissions must both include the
new grants. Existing agent tokens need renewal (or a new run) after the gateway
update. The Connections configuration check identifies missing App grants.

**Optional — self-hosted-runner (ARC) deployments:**

| Permission | Access | Why |
|---|---|---|
| Administration | **Read and write** | ARC registers repo-scoped self-hosted runners |

**Organization permissions (optional):**

| Permission | Access | Why |
|---|---|---|
| Members | **Read** | the login path's tenant matcher calls the org-membership API to map a signing-in user to your org's tenant. Without it, GitHub answers with a 302, the platform logs `check_org_membership: 302 … app likely lacks 'Organization members: read'`, and users don't auto-match to your org tenant (a platform admin can still approve them manually). |
| Projects | **Read and write** | only if you use the PM agent's project-board features |

No other organization or account permissions are required. Permissions can
also be added later — existing installations just get a consent prompt for
the addition — so starting with the core set and expanding when a feature
needs it is a sound strategy with a cautious admin.

### 2.3 Event subscriptions

Subscribe to exactly these events:

- `issues`
- `issue_comment` ← this is the one that triggers agents (`@agent-<persona>` mentions)
- `pull_request`
- `pull_request_review`
- `pull_request_review_comment`
- `label`

There is no "webhooks" permission — delivery is governed by the webhook
config (§2.1) plus these subscriptions. But each event needs its backing
permission from §2.2: `issues`/`issue_comment` need Issues read,
`pull_request*` need Pull requests read, `label` needs Metadata. The core
set covers all of them. If an event checkbox is greyed out, or a
subscription silently disappears after a permission change, a backing
permission was removed.

### 2.4 User authorization — the OAuth half (for "Sign in with GitHub")

On the same App settings page:

| Field | Value |
|---|---|
| Callback URL | `https://<api-id>.execute-api.<region>.amazonaws.com/<env>/auth/github/callback` |
| "Request user authorization (OAuth) during installation" | ❌ **unchecked** |
| "Expire user authorization tokens" | leave default |

Substitute only `<api-id>`, `<region>`, and `<env>` (from the SSM invoke URL in
§1) — **the path is written out in full above; do not assemble it from other
values on this page.** Every segment is required, and `/github` is the one
readers drop: `.../<env>/auth/callback` is a different, wrong URL. GitHub's
field is labelled **Callback URL** (under *Identifying and authorizing users*);
some UIs and readers call the same field the **Redirect URI** — they are the
same field.

If this URL is wrong, **ADP shows you nothing.** The broker only sends the
callback at the GitHub *authorize* step, so GitHub rejects the redirect before
ADP is ever invoked — there are no broker logs and no ADP error page to check.
The error appears **on github.com**, on the authorize page itself.

#### Which callback goes where

Two different URLs in this system end in `callback`, and only one of them is
ever typed into GitHub. Getting these backwards is the most common BYO login
failure.

| URL | Who uses it | Do you type it into GitHub? |
|---|---|---|
| `https://<api-id>.execute-api.<region>.amazonaws.com/<env>/auth/github/callback` | the auth broker, on API Gateway — GitHub redirects here after the user authorizes | ✅ **yes — this, and only this, goes in the Callback URL field above** |
| `https://<cloudfront-domain>/auth/callback` | the dashboard SPA route the broker redirects the browser to, once it has minted a session | ❌ never — it is not a GitHub setting at all |

The second row is a **single** SPA route with two producers (the broker, and
Cognito's hosted UI when that path is enabled), which is why you may see it in
two different places in the infrastructure. It is one URL, and it is not
something you configure on your App.

> ⚠️ **Do not use `/oauth2/idpresponse` here.** `docs/admin/github-sign-in.md`
> tells you to put a
> `https://<cognito-domain>.auth.<region>.amazoncognito.com/oauth2/idpresponse`
> URL into a callback field. That belongs to the **separate, superseded OAuth
> App + Cognito-IdP flow** (off by default: `enable_github_oauth = false`), not
> to the GitHub App flow on this page. It is the only other URL in ADP's docs
> that a reader pastes into a GitHub callback field, so it is the easiest one to
> paste into the wrong one. If you are following this page, your Callback URL is
> the API Gateway URL above.

Notes:

- OAuth **scopes are not configured on the App** — the auth broker requests
  `user:email read:org` at runtime.
- The login flow needs a **second credential pair**: the App's **Client ID**
  (shown at the top of the settings page) and a **client secret** (click
  *Generate a new client secret*). These are different from the App ID +
  private key used by the agent pipeline. Keep both pairs.

### 2.5 Visibility: private vs public

| | Private App | Public App |
|---|---|---|
| Who can complete the sign-in page | **only the App's owner org members with access** — everyone else gets GitHub's 404 | any GitHub user |
| Who can install it | owner org only | any org/user with the link |
| ADP platform access control | unchanged — still gated by ADP onboarding approval | unchanged |

If anyone outside the owner org should log in to the dashboard, the App must
be **public** (App settings → Advanced → *Make public*). Making it public
does **not** open your platform: new users still land in a pending access
request that a platform admin approves, and agent triggering is governed by
the per-tenant trigger policy (#3134). A private App is fine for a
single-org deployment where every user belongs to the owner org.

### 2.6 Generate the signing key

App settings → *Private keys* → **Generate a private key**. This downloads a
`.pem` file — this plus the **App ID** (top of the settings page) is what the
agent pipeline uses to mint installation tokens.

## 3. Install the App

App settings → *Install App* → pick your org → **Only select repositories** →
choose every repo agents should work on. You can add repos later from
GitHub → Org settings → GitHub Apps → Configure.

An installed-but-uncovered repo is the most common "agents don't trigger"
cause: mentions in a repo the installation doesn't cover never reach ADP.

## 4. Hand the credentials to ADP

You now hold four secrets:

1. **App ID** (number)
2. **Private key** (`.pem`) — agent pipeline
3. **Client ID + client secret** — login (OAuth)
4. **Webhook secret** — delivery signature verification

### Preferred: the Connections UI

Dashboard → Settings → Connections → **Connect an existing App** → paste App
ID, private key, webhook secret, and the OAuth client ID + secret. ADP
validates the App ID/key pair against `GET /app`, checks the App's webhook
URL, permissions, and events against this deployment's expectations (warns on
mismatch — see §2.2/§2.3), and stores everything in the right places.

### Alternative: CLI fallback (`register-github-app.sh`)

```bash
modules/agent-factory/webhook-ingress/scripts/register-github-app.sh <GITHUB_ORG> \
  --app-id <APP_ID> --pem-path /path/to/key.pem --client-secret <SECRET>
```

The script stores credentials, then validates permissions and events against
`_build_app_manifest()` (warnings only — never fails registration).

### Manual seeding (platform operator, per environment)

```bash
ENV=dev  # your environment

# 1+2 — agent pipeline credentials (per-tenant secret; <tenant> = your ADP org slug)
aws secretsmanager put-secret-value \
  --secret-id "adp/${ENV}/tenants/<tenant>/github-app" \
  --secret-string "{\"app_id\":\"<APP_ID>\",\"private_key\":\"$(cat app.pem | awk 1 ORS='\\n')\"}"

# 3 — login (OAuth) credentials read by the auth broker
aws secretsmanager put-secret-value \
  --secret-id "adp/${ENV}/cognito/github-oauth-credentials" \
  --secret-string '{"client_id":"<CLIENT_ID>","client_secret":"<CLIENT_SECRET>"}'

# 4 — webhook signature secret read by the ingress Lambda
aws secretsmanager put-secret-value \
  --secret-id "adp/${ENV}/webhook-ingress/github-webhook-secret" \
  --secret-string '<WEBHOOK_SECRET>'
```

## 5. Verify

Run these in order; each isolates one half of the integration.

**Agent half:**

```bash
# unsigned probe must be rejected (proves the ingress is up and verifying)
curl -s -o /dev/null -w "%{http_code}\n" -X POST "<WEBHOOK_URL>"   # expect 401
```

Then post a comment containing `@agent-developer` on an issue in a covered
repo. Within ~1 minute the App should reply "Agent started"; within ~5 you
should have a PR. If nothing happens, check GitHub → App settings → Advanced
→ Recent Deliveries: `403 invalid signature` means webhook-secret mismatch
(§4 item 4); no delivery at all means the repo isn't covered by the
installation (§3) or the webhook URL is wrong (§2.1).

**Login half:**

Open `<DASHBOARD_URL>`, click *Log in with GitHub*, complete the GitHub
authorize page, and confirm you land back on the dashboard authenticated (a
brand-new user lands on a pending-approval page — that's correct; a platform
admin approves the request). A GitHub 404 on the authorize page means the App
is private and you're not an owner-org member (§2.5). An error **on the GitHub
authorize page** about the redirect URI — never reaching ADP at all — means the
App's Callback URL doesn't match §2.4; check it on GitHub, not in the ADP logs.
Bouncing back to the ADP login page with `?error=` in the URL is a *different*
failure: the callback reached the broker, but state verification, the token
exchange, or the org allowlist rejected it.

## 6. Quick reference — what breaks when something's missing

| Missing/wrong setting | Symptom |
|---|---|
| Webhook URL wrong | mentions do nothing; App's Recent Deliveries show a different target or errors |
| Webhook secret mismatch | every delivery `401 invalid signature` |
| `issue_comment` event not subscribed | mentions do nothing; no delivery attempted |
| Contents/PR permission missing | agent starts but fails to push / open PR |
| Checks permission missing | agent works but no check runs appear |
| Workflows permission missing | agent pushes touching `.github/workflows/**` rejected with "refusing to allow a GitHub App to create or update workflow" |
| Issues/PR permission removed after setup | matching event subscriptions silently dropped; mentions do nothing (see §2.3) |
| Setup URL missing | install "succeeds" on GitHub but never appears in ADP Connections (#2823) |
| OAuth callback URL wrong/missing | GitHub's authorize page shows a redirect-URI error; the request never reaches ADP, so there are no broker logs (§2.4) |
| Client ID/secret not seeded | login button errors or Cognito rejects the identity |
| App private + outside user | GitHub 404 on the sign-in authorize page |
| Repo not in installation | agents work in covered repos, silent no-op in this one |
| Org "Members: Read" permission missing | login works but users don't auto-match to the org tenant; gateway logs `check_org_membership: 302` |

## Related

- Issue #3354 — "Connect an existing App" import UI (this doc is its companion)
- Issue #2985 — multiple Apps per deployment (deferred; today one App per deployment)
- `docs/design-notes/2951-github-org-to-adp-tenant.md` — tenant model the install flow attaches into
- `modules/agent-factory/webhook-ingress/README.md` — webhook ingress internals
