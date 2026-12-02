# Installation, sign-in and everyday use

[CLI guide](README.md) · [Command reference](command-reference.md)

## Prerequisites

- macOS or Linux with Bash, `curl`, `jq` and Python 3.11 or newer available as
  `python3` on `PATH`. The CLI uses Python's standard library, including `tomllib`.
- The URL of an existing ADP deployment and an account on it.
- Codex or Claude Code installed and available on `PATH` to use that launcher.
- AWS CLI v2 for direct AWS operations or the legacy Cognito login/import
  fallback. Creating AWS roles also requires an authorized AWS role session.
  ADP browser login, native administrator login and gateway token refresh do
  not require AWS CLI or local AWS credentials.

If you manage the tools with npm, install Node.js and npm first, then install
the tool you intend to use:

```bash
npm install -g @openai/codex
npm install -g @anthropic-ai/claude-code
```

Use the Node.js version supported by your chosen tool. You only need the tool
you intend to run.

## Install from your ADP deployment

The installer is downloadable before authentication. Obtain its URL from your
deployment's sign-in page or administrator.

```bash
curl -fsSL https://adp.example.com/api/cli/install.sh -o /tmp/adp-install.sh
less /tmp/adp-install.sh
sh /tmp/adp-install.sh --gateway-url https://adp.example.com/api
```

The default installation directory is `~/.adp/bin`. The installer adds it to
your shell configuration. Open a new terminal, or apply the printed `PATH`
instruction, then run `adp version` and `adp help`.

For a custom directory without editing your shell configuration:

```bash
sh /tmp/adp-install.sh --gateway-url https://adp.example.com/api \
  --prefix "$HOME/bin/adp-cli" --no-path-edit
export PATH="$HOME/bin/adp-cli:$PATH"
```

Installation remembers the gateway URL. It does not authenticate you or install
the ADP platform. Platform deployment has its own
[deployment guide](../adp-platform-deployment/deploy-with-agent.md).

## Sign in through the browser

```bash
adp login
adp status
```

The CLI opens an approval page and displays a short code. Sign in to ADP in the
browser and approve the matching request. GitHub sign-in can be used when the
deployment's administrator has configured it.

On an EC2 instance, SSH session or machine without a browser:

```bash
adp login --no-browser
```

Open the printed approval URL on your own computer and confirm that the short
codes match before approving. You do not need to copy a
password or token into the EC2 terminal for this flow.

To explicitly configure a gateway on a single-deployment installation:

```bash
adp login --gateway-url https://adp.example.com/api
```

That installation has one shared session. Use a build with
[named deployments](environments.md) for simultaneous environments.

## Sign in as an administrator

Administrators with native Cognito accounts can enter their Cognito username
and password directly:

```bash
adp admin login
adp admin setup --org example-org
```

`admin login` checks that the account has platform-administrator privileges. It
supports password-change and SMS/authenticator MFA challenges. If further
enrollment is required, follow the browser action it reports and rerun login.

`admin setup` checks Bedrock and GitHub configuration and offers to resume
pending setup. On an interactive terminal it can also prompt for native login
when you have no session; it does not require an existing tenant selection.
Use `--org` to select the organization for provider setup. ADP administrator privileges do not grant AWS role-creation or
GitHub organization-owner privileges. Use a download handoff or an existing
GitHub App when someone else controls those systems.

Without a Bedrock routing rule for the organization, the Bedrock setup step
stays pending. Model calls can still use the platform default. Run
`adp bedrock status` to inspect your route, then send a prompt with your
configured Claude Code or Codex tool to verify model access. See
[Bedrock routing](aws-and-bedrock.md#check-the-result) for what status verifies.

For automation, use `--credentials-file /private/admin.json` or
`--credentials-stdin`; see [protected inputs](scripting-and-troubleshooting.md#protected-inputs).

## Choose an organization when you have more than one

ADP calls an organization a tenant. If your login belongs to more than one,
select an organization before launching a tool:

```bash
adp tenant list
adp tenant use TENANT_ID
adp tenant current
```

Replace `TENANT_ID` with an ID from the list. This saves a local default for
your login and gateway; it does not grant membership or change anyone's role.
With one organization, ADP selects it automatically. Without a selection,
multiple memberships produce `tenant_selection_required`.

Launch through `adp claude` or `adp codex` to use the selected organization.
Existing sessions keep their original organization when you change the default.
See [tenant selection](tenant.md) for choosing different organizations in
concurrent terminals.

## Set up and run your tools

```bash
adp codex setup
adp claude setup
adp codex
# Or, when you want Claude Code:
adp claude
```

Setup merges ADP settings into `~/.codex/config.toml` or
`~/.claude/settings.json`, preserving unrelated settings. It uses your existing
ADP session. Setting up a second tool does not require another login.

The installer also downloads and verifies the skills archive into
`~/.adp/skills/`. Each setup command copies skills intended for that client into
`~/.codex/skills/` or `~/.claude/skills/` and marks each ADP-owned directory.
Re-running setup refreshes unchanged ADP skills, but leaves directories without
an ADP marker or with local changes untouched and prints their paths. If an
older deployment does not serve a skills archive, setup notes this and
continues without installing skills. The CLI may include no skills until a
deployment publishes them.

To get the latest published skills without updating the CLI or rebuilding a
Crew bundle, run:

```bash
adp codex setup --skills-only
adp claude setup --skills-only
```

These commands download the skills archive from your selected ADP Gateway,
verify its SHA-256 checksum and archive contents, and install into your home.
They leave model settings and locally edited skills untouched. The archive and
matching shared templates are cached under `~/.adp/skills-cache/`, separately
for each Gateway. If that Gateway is unavailable, a verified cached copy is
used; without a cache, the bundled skills seed missing installations. Refreshed
skills survive subsequent login seeding from an older Crew bundle. Restart
your coding-agent session after refreshing so it discovers the new skills.

Existing DevBoxes with an older CLI need the small updater once, instead of a
Crew rebuild. After the Gateway release containing this updater is deployed,
download it from the same trusted Gateway used for ADP login:

```bash
mkdir -p "$HOME/.adp/bin"
curl --fail --silent --show-error --proto '=https' \
  https://adp.example.com/api/cli/adp_skills.py \
  -o "$HOME/.adp/bin/adp-skills-update.py.tmp" && \
  mv "$HOME/.adp/bin/adp-skills-update.py.tmp" "$HOME/.adp/bin/adp-skills-update.py"
python3 "$HOME/.adp/bin/adp-skills-update.py" --refresh --client codex --home "$HOME" \
  --gateway-url https://adp.example.com/api
```

Replace the example Gateway with your deployment. For later refreshes, rerun
only the Python command; use `--client claude-code` for Claude. Omitting
`--gateway-url` uses the installed CLI's selected deployment or managed owner
session. No login token is sent to the public archive endpoints. The old pinned
CLI's `--skills-only` command still only seeds its bundled copy; use this helper
until that CLI is upgraded. Old CLIs also leave refreshed skills on logout;
`python3 "$HOME/.adp/bin/adp-skills-update.py" --remove --home "$HOME"` removes
unchanged ADP skills from both clients while preserving local edits.

Publishing changed skills still requires publishing the Gateway's archive.
It does not require replacing users' DevBoxes. Downloaded skills and shared
templates are retained together so preserved local edits can keep using their
original resources.

Arguments after a launcher go to that tool:

```bash
adp codex exec --skip-git-repo-check "Explain this directory"
adp claude --print "Explain this directory"
```

These commands can invoke a model and incur usage charges. Model availability,
permissions, budgets and Bedrock destinations are controlled by the selected
ADP deployment. Use `adp bedrock status` to inspect the configured destination.

`adp codex` starts its local authentication proxy when needed. After Claude
setup, bare `claude` also works with its configured target. Prefer the ADP
launchers when choosing among deployments or organizations, because each new
session resolves and retains your selected target.

For an always-running proxy on macOS, `adp daemon install` enables a launchd
service so bare `codex` can work; `adp daemon uninstall` removes that service.
The daemon commands are not supported on Linux. `adp serve` runs the proxy in
the foreground and stops with Ctrl-C.

### macOS apps

The dashboard's **Apps & CLI Setup → macOS apps** section covers Claude App and
compatible Codex-based ChatGPT App builds. They can reuse your existing ADP
login, but desktop configuration depends on the installed app's capabilities.
See [macOS app setup](macos-apps.md) for connection steps, current support limits
and troubleshooting. Automatic ChatGPT desktop setup is not yet available.

### Claude Desktop

After signing in, install a credential helper tied to the selected ADP deployment:

```bash
adp claude-desktop setup
adp claude-desktop setup --check
```

The first command prints the proposed provider (ADP gateway), Anthropic Messages
base URL (`<your gateway>/api`), bearer authentication scheme, absolute helper
path (`~/.adp/bin/adp-claude-desktop-token`), and the endpoint listing models
available to your deployment and account. The helper uses ADP's existing login
and refreshes tokens as needed. Setup also resolves your tenant (`adp tenant
use TENANT_ID` first if your login can see more than one) and pins it in the
helper beside the deployment. A subsequent `adp deployment use` or `adp tenant
use` does not retarget it; rerun setup under a new selection to change its
target. Setup is
repeatable and does not modify Claude Desktop or Claude Code settings. Use
`--json` for `helper_path`, `base_url`, `deployment`, and `settings_written`
(`false`).

`--check` makes one authenticated request to the selected gateway's models
endpoint and prints only the HTTP status and number of entitled models. It does
not print a token; a failed login requires `adp login`. This checks ADP gateway
authentication, **not** whether a particular Claude Desktop build accepts a
custom gateway or invokes a credential helper. Anthropic has not publicly
documented a writable Desktop gateway settings format; apply the printed
values only if your Desktop build exposes compatible settings. Do not paste a
short-lived access token into Desktop settings. See the
[Desktop contract research](../research/claude-desktop-6850/desktop-contract.md)
for the public documentation checked and the remaining GUI uncertainty.

### Hermes Agent

[Hermes Agent](https://github.com/NousResearch/hermes-agent) (Nous Research)
uses the same local authentication proxy as Codex. Install Hermes with support
for `hermes config set` and `hermes config get --json --raw`, then configure it:

```bash
adp hermes setup
adp hermes
```

Setup uses Hermes' own configuration writer, preserving unrelated settings;
ADP does not require PyYAML in the system Python. It stores environment references
for the endpoint and credential. Each `adp hermes` launch supplies the selected
deployment's verified proxy endpoint through `ADP_HERMES_BASE_URL` and its local
credential through `ADP_GATEWAY_DUMMY`. It reuses that deployment's Codex proxy
when available, or starts one. Changing deployments needs no setup rewrite:

```bash
adp hermes --oneshot "Explain this directory"   # single prompt
adp hermes --tui                                # full TUI
adp --deployment dev hermes                     # select the ADP deployment
```

Always launch with `adp hermes`, including when an ADP daemon is running.
The launcher rejects stale transport settings and provider/profile overrides.
For a separate Hermes home, set `HERMES_HOME` to the same directory for both
setup and launch. Re-run `adp hermes setup` to migrate an older configuration
that contains a literal proxy port.

Hermes needs `git` to install; on Amazon Linux 2023 also install `libatomic`
for its bundled Node.js runtime. Model requests through the ADP proxy's
`/v1/chat/completions` route are budgeted, rate-limited and logged against your
ADP identity. Setup selects `sonnet45`; use `--model` or `model.default` in the
Hermes configuration to choose another model exposed by your ADP deployment.

## Browser tool access

Browser needs the deployment’s tools service and separate organization permissions.
Check your current access with `adp tools status --access --json`.

`browser.start`, `browser.inspect` and `browser.close` let you open, inspect and
close a session. Following links, scrolling or waiting for content also requires
`browser.step` (Interact with page). An administrator enables it in Tool access;
team restrictions, cost limits and your consent in Settings → Tools still apply.

The initial view may show a loading screen. Inspect reads the last captured view;
an enabled wait action captures a later view. Browser does not support text entry
or form submission. Close the session when finished.

## Dev Box SSH prerequisites

The Settings → Dev Box page shows your box's SSH alias and these commands; it
never shows credentials. Each connection fetches a fresh 15-minute grant through
the CLI's `ProxyCommand`.

- OpenSSH with `ssh-keygen`.
- AWS CLI v2 and the Session Manager plugin, used only as transport for the
  grant the CLI receives from ADP. Do **not** run `aws configure` or supply
  personal AWS keys.
- A signed-in CLI (`adp login`, `adp status`) and a running box.

```bash
adp update
adp devbox ssh-config <box-name>   # writes ~/.ssh/config Host adp-devbox-<box-name>
adp devbox ssh <box-name>          # terminal session; verify the host-key fingerprint
```

VS Code Remote - SSH, Kiro IDE and Kiro Crew remote-host mode take the printed
alias. Details, host-key verification and named-deployment prefixes:
[Connect from your laptop to an ADP Dev Box](../kiro-crew/connect-from-laptop.md).

## Refresh, log out and update

```bash
adp status
adp refresh
adp logout
adp update
adp version
```

Refresh normally happens automatically. `status` reports the local session and
expiry; it is not a model call or a live permissions check. If refresh fails
because the refresh session expired, run `adp login` again.

`adp update` downloads from the configured gateway. `adp update --to 1.0.0`
requires that exact version to be served; it is not a historical release
catalog. The update also refreshes the verified skills archive; re-run
`adp codex setup` or `adp claude setup` to copy updated skills into either
client, or use `setup --skills-only` for an independent refresh.
`adp doctor --checks skills` compares the bundled archive version with the CLI
version; it does not inspect independently refreshed client copies.
`adp update --rollback` restores the previous local
executables and skills archive, leaving session data in place. The option
`--rollback --to VERSION` checks that the locally saved previous version matches.

`adp tools logout` removes only unchanged skills marked as ADP-owned from both
clients, preserving unmarked or locally modified skill directories. It also
unregisters ADP tool configuration and revokes an active session; use
`adp logout` instead to clear local session data without removing client skills.

To uninstall, use the downloaded installer and the same prefix used to install:

```bash
sh /tmp/adp-install.sh --uninstall
# Custom-prefix installation:
sh /tmp/adp-install.sh --uninstall --prefix "$HOME/bin/adp-cli"
```

Uninstall removes CLI files, not your session. Run `adp logout` first if you
also want to clear it, and uninstall an installed daemon before removing the
CLI. There is no `adp uninstall` command.

## Refresh-token import fallback

When browser approval is unavailable, the compatibility import flow can seed
the session from a refresh token supplied by the ADP browser setup flow:

```bash
adp import --gateway-url https://adp.example.com/api
```

Paste the token at the hidden prompt. Import discovers Cognito settings where
possible; explicit `--client-id`, `--user-pool-id` and `--region` are also
supported. Use a refresh token issued for the matching Cognito client. The
implementation also accepts `--refresh-token`, but prefer the prompt or stdin
to avoid storing credentials in shell history. The import fallback uses AWS CLI;
the primary `adp login --no-browser` flow does not require it.
