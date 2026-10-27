# Installation, sign-in and everyday use

[CLI guide](README.md) · [Command reference](command-reference.md)

## Prerequisites

- macOS or Linux with Bash, `curl`, `jq` and Python 3.11 or newer (`python3`).
- The URL of an existing ADP deployment and an account on it.
- Codex or Claude Code installed and available on `PATH` to use that launcher.
- To use shared ADP tools, an administrator must enable the separate Tools
  backend for the deployment. Model access and local file or shell tools work
  independently.
- AWS CLI for the [refresh-token import fallback](#refresh-token-import-fallback).
  Creating AWS roles directly also requires AWS CLI v2 and an authorized AWS
  role session. Ordinary ADP browser login and tool use do not require local
  AWS credentials.

For npm installations, install **Node.js 22 or newer with npm** from the
[official Node.js download page](https://nodejs.org/en/download). Current Claude
Code requires Node.js 22 or newer; this runtime also supports Codex. Check your
installation with `node --version` and `npm --version`.

<details>
<summary>Fresh Ubuntu 24.04 x86-64 workstation (EC2 or SSH)</summary>

Install the system prerequisites and Node.js 22 from an official archive,
checking its SHA-256 checksum before extraction. This recipe installs Node in
your home directory and assumes Node is not already installed:

```bash
sudo apt-get update
sudo apt-get install -y bash curl jq python3 ca-certificates xz-utils
(
  set -eu
  test "$(uname -m)" = x86_64
  node_install_tmp=$(mktemp -d)
  trap 'rm -rf "$node_install_tmp"' EXIT
  cd "$node_install_tmp"
  curl -fsSLo SHASUMS256.txt https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt
  node_archive=$(awk '$2 ~ /^node-v22\..*-linux-x64\.tar\.xz$/ {print $2}' SHASUMS256.txt)
  test -n "$node_archive"
  curl -fsSLO "https://nodejs.org/dist/latest-v22.x/$node_archive"
  awk -v filename="$node_archive" '$2 == filename' SHASUMS256.txt | sha256sum -c -
  mkdir -p "$HOME/.local/lib/node22" "$HOME/.local/bin"
  tar -xJf "$node_archive" -C "$HOME/.local/lib/node22" --strip-components=1
  ln -s ../lib/node22/bin/node "$HOME/.local/bin/node"
  ln -s ../lib/node22/bin/npm "$HOME/.local/bin/npm"
  ln -s ../lib/node22/bin/npx "$HOME/.local/bin/npx"
)
export PATH="$HOME/.local/bin:$PATH"
node --version
npm --version
```

Ubuntu's default `nodejs` package is too old for current Claude Code. Use the
official download page for other operating systems or architectures.

</details>

Choose an npm installation directory owned by your user, then install the tool
you intend to run:

```bash
npm config set prefix "$HOME/.local"
export PATH="$HOME/.local/bin:$PATH"
npm install -g @openai/codex
# Or, for Claude Code:
npm install -g @anthropic-ai/claude-code
```

Keep `~/.local/bin` on your `PATH` in future sessions. If your shell does not
load it automatically, add the export line to its startup file. You can install
both tools; they share one ADP login.

### Codex on Linux

Install your distribution's `bubblewrap` package before running local coding
tasks. On Ubuntu 24.04, also install and load the distribution's AppArmor
profile as described in the [Codex sandboxing guide](https://developers.openai.com/codex/concepts/sandboxing/):

```bash
sudo apt-get update
sudo apt-get install -y --no-install-recommends bubblewrap apparmor-profiles apparmor-utils
if test ! -e /etc/apparmor.d/bwrap-userns-restrict; then
  sudo install -m 0644 /usr/share/apparmor/extra-profiles/bwrap-userns-restrict /etc/apparmor.d/bwrap-userns-restrict
fi
sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns-restrict
bwrap --version
```

This setup was verified on Ubuntu 24.04.5 with Bubblewrap 0.9.0 and Codex 0.164.0;
Ubuntu's user-namespace restriction remained enabled. It resolves the observed
`bwrap: loopback: Failed RTM_NEWADDR: Operation not permitted` error. For other
Linux distributions, follow the sandboxing guide's distribution-specific steps.

After ADP sign-in and client setup, verify with a bounded coding task that reads
and edits a local file and runs its tests with the Codex sandbox enabled. A
model-only reply or `bwrap --version` does not establish sandbox execution.

## Install from your ADP deployment

The installer is downloadable before authentication. Obtain its URL from your
deployment's sign-in page or administrator.

```bash
curl -fsSL https://adp.example.com/api/cli/install.sh -o /tmp/adp-install.sh
less /tmp/adp-install.sh
sh /tmp/adp-install.sh --gateway-url https://adp.example.com/api
export PATH="$HOME/.adp/bin:$HOME/.local/bin:$PATH"
adp version
```

The default installation directory is `~/.adp/bin`. The installer adds it to
your Bash or Zsh configuration. The explicit `PATH` command makes it available
immediately, including in SSH and SSM shells. Run `adp help` to see the commands.

For a custom directory without editing your shell configuration:

```bash
sh /tmp/adp-install.sh --gateway-url https://adp.example.com/api \
  --prefix "$HOME/bin/adp-cli" --no-path-edit
export PATH="$HOME/bin/adp-cli:$PATH"
```

Installation remembers the gateway URL. It does not authenticate you or install
the ADP platform. Platform deployment has its own
[deployment guide](../adp-platform-deployment/deploy-with-agent.md).

## Sign in with a GitHub account

Use browser approval for accounts that sign in to the ADP dashboard through
GitHub. Native platform administrators use [`adp admin login`](#sign-in-as-an-administrator).

```bash
adp login
adp status
```

The CLI opens an approval page and displays a short code. Sign in with GitHub
in the browser and approve the matching request. The deployment's administrator
must have configured GitHub sign-in.

On an EC2 instance, SSH session or machine without a browser:

```bash
adp login --no-browser
```

Open the printed approval URL on your own computer, sign in with GitHub and
approve the matching code. No inbound EC2 port or token paste is needed.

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
adp status
adp admin setup --org example-org
```

`admin login` authenticates through the ADP gateway without local AWS CLI or AWS
credentials and checks that the account has platform-administrator privileges. It
supports password-change and SMS/authenticator MFA challenges. If further
enrollment is required, follow the browser action it reports and rerun login.

Native members use **Sign in with Email** in the ADP dashboard, then open
**CLI Setup → Browser approval unavailable? Advanced token import fallback →
Connect CLI**. Follow the [refresh-token import fallback](#refresh-token-import-fallback),
which requires AWS CLI on the machine running ADP. `adp admin login` remains
limited to platform administrators.

`admin setup` checks Bedrock and GitHub configuration and offers to resume
pending setup. ADP administrator privileges do not grant AWS role-creation or
GitHub organization-owner privileges. Use a download handoff or an existing
GitHub App when someone else controls those systems.

For automation, use `--credentials-file /private/admin.json` or
`--credentials-stdin`; see [protected inputs](scripting-and-troubleshooting.md#protected-inputs).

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

Arguments after a launcher go to that tool:

```bash
adp codex exec --skip-git-repo-check "Explain this directory"
adp claude --print "Explain this directory"
```

These commands can invoke a model and incur usage charges. Model availability,
permissions, budgets and Bedrock destinations are controlled by the selected
ADP deployment. Use `adp bedrock status` to inspect the configured destination.

`adp codex` starts its local authentication proxy when needed. After Claude
setup, bare `claude` also works. Prefer the ADP launchers when choosing among
named environments, because they pin the tool to the selected deployment.

For an always-running proxy on macOS, `adp daemon install` enables a launchd
service so bare `codex` can work; `adp daemon uninstall` removes that service.
The daemon commands are not supported on Linux. `adp serve` runs the proxy in
the foreground and stops with Ctrl-C.

### Shared ADP tools

Both client setup commands automatically register the `adp-tools` connection.
Using it requires the deployment's separately enabled Tools backend and your
account's tool permissions and consent. Registration does not deploy that
backend or confirm that tools can be discovered.

Verify model access with a reply. For local coding, use a small test project:
ask the assistant to read and edit a file and run its tests, then independently
inspect the changes and test results. Check your own gateway request history
for the last 15 minutes:

```bash
usage_start=$(python3 -c 'from datetime import UTC, datetime, timedelta; print((datetime.now(UTC) - timedelta(minutes=15)).isoformat())')
usage_end=$(python3 -c 'from datetime import UTC, datetime; print(datetime.now(UTC).isoformat())')
adp usage requests --start "$usage_start" --end "$usage_end" --page-size 20 --max-pages 1 --json
```

Match the request time, model and status to your test. This reads at most 20
records for your own identity in the selected deployment. A page can be
incomplete; narrow the time window or follow the continuation cursor using the
[usage guide](usage.md). Recorded costs are estimates, not settled charges.

Verify shared tools separately: ask the assistant to list the tools
available from `adp-tools` without calling any of them. Confirm that it lists
available tools; a successful model reply alone does not establish this.

If the registered connection returns HTTP 503 during discovery, ask a platform
administrator to check the Tools backend readiness for the selected deployment.
See the [shared tools guide](../tools/README.md) for tool access and verification.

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
catalog. `adp update --rollback` restores the previous local executable copies,
leaving session data in place. `--rollback --to VERSION` checks that the locally
saved previous version matches.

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

Native members and accounts without browser approval can seed the CLI session
from a browser refresh token. Install AWS CLI on the machine running ADP first.
Native members sign in to the dashboard with **Sign in with Email**. Open
**CLI Setup**, expand **Browser approval unavailable? Advanced token import
fallback**, and use **Connect CLI** to reveal the token and copy the import command:

```bash
adp import --gateway-url https://adp.example.com/api
```

Paste the token at the hidden prompt. Import discovers Cognito settings where
possible; explicit `--client-id`, `--user-pool-id` and `--region` are also
supported. Use a refresh token issued for the matching Cognito client. The
implementation also accepts `--refresh-token`, but prefer the prompt or stdin
to avoid storing credentials in shell history. The import fallback uses AWS CLI;
the primary `adp login --no-browser` flow does not require it.
