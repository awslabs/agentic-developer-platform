/**
 * SetupInstructions — connect Claude Code, Codex, Hermes or Kimi to this gateway.
 *
 * Issue #4146 rewrote the content end-to-end (the previous AWS-SSO +
 * `bg-auth.sh` flow no longer worked). Issue #4159 made it tabbed. Issue #4852
 * put the `adp` CLI in front: the page now leads with
 * `install → login → status → setup → run`, four short verbs, and the raw-script
 * flow survives as a collapsed per-tab fallback.
 *
 * Principles, in the order they matter:
 *
 * 1. **The primary flow is `adp`.** Five copy-paste lines, none of them a file
 *    path or a heredoc. The scripts underneath are unchanged and still
 *    documented — under a `<details>`, for people who want to read what they run
 *    or who are pinned to a hand-installed helper.
 *
 * 2. **Each tab is fully self-contained.** A Codex user never reads a Claude
 *    Code prerequisite, nothing references a section "above", and each tab
 *    numbers its steps 1..N. Shared content is shared at the component level,
 *    so the tabs cannot drift apart.
 *
 * 3. **Sign-in matches the account.** GitHub users approve `adp login` in a
 *    browser (including on a separate computer for SSH). Native platform admins
 *    use `adp admin login`. Native members use the browser's Email login and
 *    import its refresh token. One login serves every tool.
 *
 * Invariants worth preserving on edit:
 * - The base URL is resolved at runtime from the real origin. Never a placeholder.
 * - The settings snippets are `JSON.stringify`'d from objects, so the rendered
 *   text cannot drift from the shape asserted in tests (or from `cli/examples/`).
 * - Step numbers are derived from array order — a reorder cannot mis-number them.
 * - `CODEX_PROXY_PORT` is the single source of the proxy port shared with
 *   `cli/adp` and `cli/bg-cognito-auth.sh`.
 */

import { Card, CardTitle, CopyButton, Tabs, TabsList, Tab, TabPanel } from '@/components/ui';
import { getGatewayBaseUrl } from '@/utils/gatewayUrl';
import { ScriptDownloadList } from '@/components/setup/ScriptDownload';
import { ConnectCliPanel } from '@/components/setup/ConnectCliPanel';

/**
 * The exact value `adp claude setup` writes (Issue #4852 D4, finished in #4859).
 *
 * ABSOLUTE, and the install dir rather than a bare `adp`: Claude Code may invoke
 * the helper from a non-login shell where ~/.adp/bin is not on PATH. It must stay
 * in step with `adp_path()` in cli/adp + DEFAULT_INSTALL_DIR in cli/install.sh —
 * a snippet that disagrees with what the command writes is the bug #4859 fixed.
 */
export const ADP_API_KEY_HELPER = '~/.adp/bin/adp token';

/**
 * The hand-installed equivalent, for the raw-script fallback only: someone who
 * curled the core helper into ~/bin has no ~/.adp/bin, so the snippet above would
 * point at a path they do not have.
 */
export const SCRIPT_API_KEY_HELPER = 'bash ~/bin/bg-cognito-auth.sh token';

/** Anthropic-format settings — mirrors cli/examples/claude-settings-cognito.json */
export function buildAnthropicSettings(baseUrl: string) {
  return {
    env: {
      ANTHROPIC_BASE_URL: baseUrl,
    },
    apiKeyHelper: ADP_API_KEY_HELPER,
    // 55 min — matches `cmd_token`'s refresh-on-expiry behaviour. NOT the
    // 300000 from the legacy cli/claude-settings.example.json (bg-auth.sh era).
    apiKeyHelperTtlMs: 3300000,
    permissions: { allow: ['WebSearch', 'WebFetch'] },
    model: 'global.anthropic.claude-opus-4-6-v1',
  };
}

/** Bedrock-format settings — mirrors cli/examples/claude-settings-bedrock-gateway.json */
export function buildBedrockSettings(baseUrl: string) {
  return {
    env: {
      AWS_REGION: 'us-east-1',
      CLAUDE_CODE_USE_BEDROCK: '1',
      CLAUDE_CODE_SKIP_BEDROCK_AUTH: '1',
      ANTHROPIC_BEDROCK_BASE_URL: baseUrl,
    },
    apiKeyHelper: ADP_API_KEY_HELPER,
    apiKeyHelperTtlMs: 3300000,
    permissions: { allow: ['WebSearch', 'WebFetch'] },
    model: 'global.anthropic.claude-opus-4-6-v1',
  };
}

/**
 * Default port of the `serve` proxy — DEFAULT_PROXY_PORT in cli/bg-cognito-auth.sh
 * and CODEX_PROXY_PORT in cli/adp. It must match the port in the config.toml
 * `base_url` below, so all of them come from here.
 */
export const CODEX_PROXY_PORT = 9191;

/**
 * Codex provider config — mirrors cli/README.md §"Using Codex: zero-touch auth
 * with serve", Step 3. Deliberately points at the local proxy, NOT at the gateway
 * directly: Codex has no apiKeyHelper hook, so a token put here goes stale in an
 * hour (Issue #4156). `adp codex setup` writes this same block.
 */
export function buildCodexConfigToml(port: number = CODEX_PROXY_PORT): string {
  return `model_provider = "adp-gateway"

[model_providers.adp-gateway]
name = "adp-gateway"
base_url = "http://127.0.0.1:${port}/openai/v1"
wire_api = "responses"
env_key = "ADP_GATEWAY_DUMMY"`;
}

/**
 * The one-line install (Issue #4852).
 *
 * The URL is passed explicitly as well as fetched from, because the download
 * route serves a STATIC file that cannot be templated per-request — so the
 * script cannot know which deployment it came from unless we tell it. It
 * persists the value, which is what lets every later `adp` command take no
 * flags. `sh -s --` is what forwards arguments to a script arriving on stdin.
 */
export function buildAdpInstallCommand(baseUrl: string): string {
  return `curl -fsSL ${baseUrl}/cli/install.sh | sh -s -- --gateway-url ${baseUrl}`;
}

/** One curl per file, into ~/bin — the raw-script fallback's install step. */
export function buildInstallCommand(baseUrl: string, files: string[]): string {
  const curls = files.map((file) => `curl -fsSL ${baseUrl}/cli/${file} -o ~/bin/${file}`);
  return ['mkdir -p ~/bin', ...curls, 'chmod +x ~/bin/bg-cognito-auth.sh'].join('\n');
}

/**
 * A paste-ready command that writes a config file, instead of "add this to
 * the file" — users should not need to know how to drive an editor to get set
 * up. The quoted 'EOF' heredoc delimiter keeps the shell from expanding
 * anything inside the content.
 */
export function buildFileWriteCommand(path: string, content: string): string {
  const dir = path.substring(0, path.lastIndexOf('/'));
  return `mkdir -p ${dir}\ncat > ${path} << 'EOF'\n${content}\nEOF`;
}

function CodeSnippet({ children, copyValue }: { children: string; copyValue?: string }) {
  return (
    <div className="relative mt-2">
      <pre className="p-3 pr-20 bg-gray-100 dark:bg-gray-800 rounded-lg text-sm overflow-x-auto">
        {children}
      </pre>
      <div className="absolute top-2 right-2">
        <CopyButton value={copyValue ?? children} />
      </div>
    </div>
  );
}

/** Step numbers are derived from array order — a reorder cannot mis-number them. */
function Step({ index, title, children }: { index: number; title: string; children: React.ReactNode }) {
  return (
    <div>
      <h3 className="font-semibold text-gray-900 dark:text-white flex items-center gap-2">
        <span className="flex items-center justify-center w-6 h-6 rounded-full bg-primary-100 dark:bg-primary-900 text-primary-700 dark:text-primary-300 text-sm">
          {index + 1}
        </span>
        {title}
      </h3>
      <div className="mt-2 ml-8 text-sm space-y-2">{children}</div>
    </div>
  );
}

function SectionHeading({ title, children }: { title: string; children: React.ReactNode }) {
  return (
    <div>
      <h2 className="text-lg font-semibold text-gray-900 dark:text-white">{title}</h2>
      <p className="text-sm text-gray-500 dark:text-gray-400 mt-1">{children}</p>
    </div>
  );
}

const CODE = 'bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono';
const SUMMARY = 'cursor-pointer text-primary-600 dark:text-primary-400';
const USAGE_VERIFICATION_COMMAND = `usage_start=$(python3 -c 'from datetime import UTC, datetime, timedelta; print((datetime.now(UTC) - timedelta(minutes=15)).isoformat())')
usage_end=$(python3 -c 'from datetime import UTC, datetime; print(datetime.now(UTC).isoformat())')
adp usage requests --start "$usage_start" --end "$usage_end" --page-size 20 --max-pages 1 --json`;

interface SetupStep {
  title: string;
  body: React.ReactNode;
}

/**
 * Shared prerequisites for the `adp` flow. Deliberately does NOT list the `aws`
 * CLI: browser approval and admin login use the gateway. The compatibility
 * token-import fallback lists its AWS CLI prerequisite separately.
 */
function AdpPrereqItems() {
  return (
    <>
      <li>
        Bash, <code className={CODE}>curl</code>, <code className={CODE}>jq</code> and{' '}
        Python 3.11 or newer (<code className={CODE}>python3</code>) on your PATH
      </li>
      <li>Signed in to this dashboard — you already are, or you could not see this page</li>
    </>
  );
}

/** Fresh Ubuntu 24.04 x86-64 install, verified against the official Node 22 archive. */
const UBUNTU_NODE_INSTALL = `sudo apt-get update
sudo apt-get install -y bash curl jq python3 ca-certificates xz-utils
(
  set -eu
  test "$(uname -m)" = x86_64
  node_install_tmp=$(mktemp -d)
  trap 'rm -rf "$node_install_tmp"' EXIT
  cd "$node_install_tmp"
  curl -fsSLo SHASUMS256.txt https://nodejs.org/dist/latest-v22.x/SHASUMS256.txt
  node_archive=$(awk '$2 ~ /^node-v22\\..*-linux-x64\\.tar\\.xz$/ {print $2}' SHASUMS256.txt)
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
npm --version`;

const UBUNTU_CODEX_SANDBOX_SETUP = `sudo apt-get update
sudo apt-get install -y --no-install-recommends bubblewrap apparmor-profiles apparmor-utils
if test ! -e /etc/apparmor.d/bwrap-userns-restrict; then
  sudo install -m 0644 /usr/share/apparmor/extra-profiles/bwrap-userns-restrict /etc/apparmor.d/bwrap-userns-restrict
fi
sudo apparmor_parser -r /etc/apparmor.d/bwrap-userns-restrict
bwrap --version`;

function NpmToolPrerequisites({ tool, packageName }: { tool: string; packageName: string }) {
  return (
    <>
      <ul className="list-disc space-y-1">
        <AdpPrereqItems />
        <li>
          Install Node.js 22 or newer with npm from the{' '}
          <a
            href="https://nodejs.org/en/download"
            target="_blank"
            rel="noopener noreferrer"
            className="text-primary-600 dark:text-primary-400 underline"
          >
            official Node.js download page
          </a>
          . Check with <code className={CODE}>node --version</code> and{' '}
          <code className={CODE}>npm --version</code>.
        </li>
        <li>
          <strong>Shared ADP tools:</strong> your administrator must enable the Tools backend for
          this deployment. Setup registers the <code className={CODE}>adp-tools</code> connection
          automatically; model access and local file or shell tools work independently.
        </li>
      </ul>
      <details className="mt-1">
        <summary className={SUMMARY}>Fresh Ubuntu 24.04 x86-64 machine (EC2 or SSH)</summary>
        <div className="mt-2 space-y-2">
          <p>
            Install the system prerequisites and a verified Node.js 22 archive in your home
            directory. Use this when Node.js is not installed.
          </p>
          <CodeSnippet>{UBUNTU_NODE_INSTALL}</CodeSnippet>
        </div>
      </details>
      {tool === 'Codex' && (
        <details className="mt-1">
          <summary className={SUMMARY}>Codex on Linux: prepare the sandbox before running local tasks</summary>
          <div className="mt-2 space-y-2">
            <p>
              Install your distribution's <code className={CODE}>bubblewrap</code> package. On
              Ubuntu 24.04, also load its supplied AppArmor profile:
            </p>
            <CodeSnippet>{UBUNTU_CODEX_SANDBOX_SETUP}</CodeSnippet>
            <p>
              This enables sandboxed local commands with Ubuntu's user-namespace restriction
              still enabled. After setup, verify with a task that reads a local file and runs a
              command; a model reply alone does not test the sandbox. Other Linux distributions
              should follow the{' '}
              <a
                href="https://developers.openai.com/codex/concepts/sandboxing/"
                target="_blank"
                rel="noopener noreferrer"
                className="text-primary-600 dark:text-primary-400 underline"
              >
                Codex sandboxing guide
              </a>
              .
            </p>
          </div>
        </details>
      )}
      <p>Install {tool} using a directory owned by your user:</p>
      <CodeSnippet>{`npm config set prefix "$HOME/.local"
export PATH="$HOME/.local/bin:$PATH"
npm install -g ${packageName}`}</CodeSnippet>
      <p className="text-gray-500 dark:text-gray-400">
        Keep <code className={CODE}>~/.local/bin</code> on your PATH in future sessions. If your
        shell does not load it automatically, add the export line to its startup file.
      </p>
    </>
  );
}

/** Step 2, shared by all tabs: the one-line install. */
function InstallAdpStep({ baseUrl }: { baseUrl: string }) {
  return (
    <>
      <p>
        One line. It installs <code className={CODE}>adp</code> into{' '}
        <code className={CODE}>~/.adp/bin</code>, remembers this gateway's URL so nothing later needs
        a flag, and updates your Bash or Zsh configuration:
      </p>
      <CodeSnippet>{buildAdpInstallCommand(baseUrl)}</CodeSnippet>
      <p>Make the commands available in this terminal, including SSH and SSM sessions:</p>
      <CodeSnippet>{'export PATH="$HOME/.adp/bin:$HOME/.local/bin:$PATH"\nadp version'}</CodeSnippet>
      <p className="text-gray-500 dark:text-gray-400">
        Later, <code className={CODE}>adp update</code> pulls a newer
        version from this same gateway, and <code className={CODE}>adp update --rollback</code>{' '}
        undoes it.
      </p>
      <details className="mt-1">
        <summary className={SUMMARY}>Rather read it before you run it?</summary>
        <div className="mt-2 space-y-2">
          <p>Download, inspect, then run — the installer is a short POSIX shell script:</p>
          <CodeSnippet>{`curl -fsSL ${baseUrl}/cli/install.sh -o install.sh
less install.sh
sh install.sh --gateway-url ${baseUrl}`}</CodeSnippet>
        </div>
      </details>
    </>
  );
}

/**
 * Step 3, shared by all tabs (rendered from this one component so the tabs
 * cannot drift). Account-specific sign-in, shared by every tool.
 */
function SignInStep() {
  return (
    <>
      <p>
        <strong>GitHub accounts:</strong> run this, then sign in with GitHub and click Approve in
        the browser tab it opens:
      </p>
      <CodeSnippet>{'adp login'}</CodeSnippet>
      <p>
        On an EC2 instance, SSH session or other headless machine, use this instead and open the
        printed URL on your own computer:
      </p>
      <CodeSnippet>{'adp login --no-browser'}</CodeSnippet>
      <p className="text-gray-500 dark:text-gray-400">
        Confirm that the approval page and terminal show the same short code, then approve.
        No inbound EC2 port or token paste is needed. Your machine receives a credential that
        refreshes automatically; sign in again when the session expires.
      </p>
      <p>
        <strong>Native platform administrators:</strong> if you sign in with a Cognito username
        and password, enter them at this command's prompts:
      </p>
      <CodeSnippet>{'adp admin login'}</CodeSnippet>
      <p className="text-gray-500 dark:text-gray-400">
        This command requires platform-administrator privileges.
      </p>
      <p>
        <strong>Native members:</strong> use <strong>Sign in with Email</strong> in this dashboard,
        then expand the token import fallback below and use <strong>Connect CLI</strong>.
        This fallback requires AWS CLI on the machine running ADP.
      </p>
      <p>Confirm it worked:</p>
      <CodeSnippet>{'adp status'}</CodeSnippet>
      <p className="text-gray-500 dark:text-gray-400">
        That prints who you are signed in as, which gateway, and how long the current token is good
        for. <strong>One login covers every tool</strong> — if you set up a second tool later, you
        sign in once, not again.
      </p>
      <details className="mt-1">
        <summary className={SUMMARY}>
          Browser approval unavailable? Advanced token import fallback
        </summary>
        <div className="mt-2 space-y-2">
          <p>
            For native members or deployments without browser approval, seed the CLI from this
            browser session. This compatibility flow requires AWS CLI. Run{' '}
            <code className={CODE}>adp import</code> and paste the revealed refresh token when
            prompted.
          </p>
          <ConnectCliPanel />
        </div>
      </details>
    </>
  );
}

/**
 * The pre-#4852 flow, kept per-tab and collapsed. Two audiences: people who want
 * to read the scripts they run, and anyone already set up this way who should not
 * be told their working install is wrong.
 *
 * `files`/`configPath`/`configBody` keep it tool-specific — the Claude Code tab
 * must not leak the Codex proxy into view, and vice versa.
 *
 * `configNote` exists because `configBody` is the same object the primary flow
 * shows, and that one names `adp`'s installed path. Where the two differ for a
 * hand-installed setup, this is where we say so.
 */
function RawScriptFallback({
  baseUrl,
  files,
  configPath,
  configBody,
  configNote,
  runCommand,
}: {
  baseUrl: string;
  files: string[];
  configPath: string;
  configBody: string;
  configNote?: React.ReactNode;
  runCommand: string;
}) {
  return (
    <details className="mt-2">
      <summary className={SUMMARY}>
        Prefer to run the scripts yourself, without <code className={CODE}>adp</code>?
      </summary>
      <div className="mt-2 space-y-3">
        <p className="text-gray-500 dark:text-gray-400">
          The same flow, unchanged — <code className={CODE}>adp</code> is a wrapper around these
          scripts, not a replacement for them. Use this if you want to read what you run, or if you
          already have a working hand-installed setup.
        </p>
        <p>Fetch the {files.length > 1 ? 'scripts' : 'script'} into ~/bin:</p>
        <CodeSnippet>{buildInstallCommand(baseUrl, files)}</CodeSnippet>
        <p>For a GitHub account, approve sign-in in the browser:</p>
        <CodeSnippet>{`~/bin/bg-cognito-auth.sh login --web --gateway-url ${baseUrl}`}</CodeSnippet>
        <p>
          Write <code className={CODE}>{configPath}</code>:
        </p>
        <CodeSnippet>{buildFileWriteCommand(configPath, configBody)}</CodeSnippet>
        {configNote}
        <p className="text-gray-500 dark:text-gray-400">
          This replaces the file. If you already have one you care about, merge the content shown
          above into it instead — which is the difference <code className={CODE}>adp</code> makes:
          its setup verbs merge, and re-running them changes nothing.
        </p>
        <p>Then run it:</p>
        <CodeSnippet>{runCommand}</CodeSnippet>
        <div>
          <ScriptDownloadList files={files} />
          <p className="mt-2 text-gray-500 dark:text-gray-400">
            Prefer the browser? Save the {files.length > 1 ? 'files' : 'file'} to{' '}
            <code className={CODE}>~/bin</code> and{' '}
            <code className={CODE}>chmod +x ~/bin/bg-cognito-auth.sh</code>.
          </p>
        </div>
      </div>
    </details>
  );
}

export function SetupInstructions() {
  const baseUrl = getGatewayBaseUrl();
  const anthropicSettings = JSON.stringify(
    { ...buildAnthropicSettings(baseUrl), apiKeyHelper: SCRIPT_API_KEY_HELPER }, null, 2
  );
  const bedrockSettings = JSON.stringify(buildBedrockSettings(baseUrl), null, 2);
  const codexConfigToml = buildCodexConfigToml();

  // --- Claude Code tab: one self-contained flow, numbered from 1 -------------
  const claudeCodeSteps: SetupStep[] = [
    {
      title: 'Prerequisites',
      body: <NpmToolPrerequisites tool="Claude Code" packageName="@anthropic-ai/claude-code" />,
    },
    {
      title: 'Install the adp CLI',
      body: <InstallAdpStep baseUrl={baseUrl} />,
    },
    {
      title: 'Sign in',
      body: <SignInStep />,
    },
    {
      title: 'Connect Claude Code',
      body: (
        <>
          <CodeSnippet>{'adp claude setup'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            That merges the gateway settings into{' '}
            <code className={CODE}>~/.claude/settings.json</code> — your existing permissions, hooks
            and MCP servers are left alone. It sets{' '}
            <code className={CODE}>apiKeyHelper</code> so Claude Code fetches a fresh token by
            itself, and it is safe to re-run.
          </p>
          <details className="mt-1">
            <summary className={SUMMARY}>What it writes</summary>
            <div className="mt-2 space-y-2">
              <p>
                The Bedrock env block plus the token helper. Base URL is this deployment's real
                gateway URL (no <code className={CODE}>/v1</code> suffix — Claude Code appends the
                API path itself):
              </p>
              <CodeSnippet>{bedrockSettings}</CodeSnippet>
            </div>
          </details>
        </>
      ),
    },
    {
      title: 'Run Claude Code',
      body: (
        <>
          <CodeSnippet>adp claude</CodeSnippet>
          <p>
            Claude Code calls <code className={CODE}>adp token</code> automatically via{' '}
            <code className={CODE}>apiKeyHelper</code> and refreshes on its own — you should not need
            to run anything by hand again.
          </p>
          <RawScriptFallback
            baseUrl={baseUrl}
            files={['bg-cognito-auth.sh', 'adp_deployments.py']}
            configPath="~/.claude/settings.json"
            configBody={anthropicSettings}
            configNote={
              <p className="text-gray-500 dark:text-gray-400">
                This hand-installed configuration points <code className={CODE}>apiKeyHelper</code>{' '}
                at the script you fetched:{' '}
                <code className={CODE}>{SCRIPT_API_KEY_HELPER}</code>
              </p>
            }
            runCommand="claude"
          />
        </>
      ),
    },
  ];

  // --- Codex tab: one self-contained flow, numbered from 1 -------------------
  const codexSteps: SetupStep[] = [
    {
      title: 'Prerequisites',
      body: <NpmToolPrerequisites tool="Codex" packageName="@openai/codex" />,
    },
    {
      title: 'Install the adp CLI',
      body: <InstallAdpStep baseUrl={baseUrl} />,
    },
    {
      title: 'Sign in',
      body: <SignInStep />,
    },
    {
      title: 'Connect Codex',
      body: (
        <>
          <CodeSnippet>{'adp codex setup'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            That merges a provider block into <code className={CODE}>~/.codex/config.toml</code> —
            any other providers, MCP servers and model settings you have are preserved, and it is
            safe to re-run.
          </p>
          <p className="text-gray-500 dark:text-gray-400">
            Switching models with Codex's in-app picker just works — the proxy adds the{' '}
            <code className={CODE}>openai.</code> prefix the gateway expects if the picker writes a
            bare model name.
          </p>
          <details className="mt-1">
            <summary className={SUMMARY}>What it writes</summary>
            <div className="mt-2 space-y-2">
              <p>
                A provider pointed at the local proxy, not at the gateway directly: Codex reads its
                credential once at launch and never asks again, so a token written here would go
                stale within the hour. Existing model settings are preserved. This shows the
                default proxy port; the ADP launcher selects the active port for your session.
              </p>
              <CodeSnippet>{codexConfigToml}</CodeSnippet>
            </div>
          </details>
        </>
      ),
    },
    {
      title: 'Run Codex',
      body: (
        <>
          <CodeSnippet>{'adp codex'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            One command, one terminal. It starts the local auth proxy if it is not already running,
            reuses it if it is, and hands you into Codex — arguments and flags pass straight through
            (<code className={CODE}>adp codex --model …</code>). The proxy injects a
            freshly-refreshed token into every call, so a session can outlive the one-hour token.
          </p>
          <p className="text-gray-500 dark:text-gray-400">
            Want the bare <code className={CODE}>codex</code> command to work too? Run{' '}
            <code className={CODE}>adp daemon install</code> once (macOS) to keep the proxy always
            up; <code className={CODE}>adp daemon uninstall</code> removes it. For Claude Code there
            is an <code className={CODE}>adp claude</code> for symmetry, but it is optional — bare{' '}
            <code className={CODE}>claude</code> already works, because it refreshes its own token
            per request.
          </p>
          <p className="text-gray-500 dark:text-gray-400">
            Codex sends <code className={CODE}>ADP_GATEWAY_DUMMY</code> as its bearer token, and the
            proxy requires it to be the one-per-session capability it publishes to{' '}
            <code className={CODE}>~/.bedrock-gateway/proxy.json</code> (readable only by you). That
            is what stops a website you visit from driving the proxy: a web page can reach{' '}
            <code className={CODE}>127.0.0.1</code>, but it cannot read that file. The proxy discards
            the capability and injects your real token, so it never reaches the gateway.{' '}
            <code className={CODE}>adp codex</code> handles this for you; nothing secret ever reaches
            your shell history.
          </p>
          <RawScriptFallback
            baseUrl={baseUrl}
            files={['bg-cognito-auth.sh', 'bg-gateway-proxy.py', 'adp_deployments.py', 'adp_native_test.py', 'adp_common.py']}
            configPath="~/.codex/config.toml"
            configBody={codexConfigToml}
            configNote={
              <p className="text-gray-500 dark:text-gray-400">
                This raw-script recipe uses the default single-deployment configuration. For
                named deployments or tenant selection, use the full installer and{' '}
                <code className={CODE}>adp codex</code> so the active proxy is selected for you.
              </p>
            }
            runCommand={`~/bin/bg-cognito-auth.sh serve --port ${CODEX_PROXY_PORT}  # foreground; Ctrl-C to stop
# in a second terminal — each 'serve' publishes a new capability:
ADP_GATEWAY_DUMMY="$(jq -r .capability ~/.bedrock-gateway/proxy.json)" codex`}
          />
        </>
      ),
    },
  ];

  const hermesSteps: SetupStep[] = [
    {
      title: 'Prerequisites',
      body: (
        <ul className="list-disc space-y-1">
          <li>
            Hermes Agent installed — follow the{' '}
            <a
              href="https://github.com/NousResearch/hermes-agent"
              target="_blank"
              rel="noopener noreferrer"
              className="text-primary-600 dark:text-primary-400 underline"
            >
              Hermes installation guide
            </a>
          </li>
          <li>
            <code className={CODE}>git</code> on your PATH. On Amazon Linux 2023, also install{' '}
            <code className={CODE}>libatomic</code> for Hermes' bundled Node.js runtime.
          </li>
          <AdpPrereqItems />
        </ul>
      ),
    },
    {
      title: 'Install the adp CLI',
      body: <InstallAdpStep baseUrl={baseUrl} />,
    },
    {
      title: 'Sign in',
      body: <SignInStep />,
    },
    {
      title: 'Connect Hermes',
      body: (
        <>
          <CodeSnippet>{'adp hermes setup'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Run this once to configure Hermes for ADP. It preserves your other Hermes settings
            and selects <code className={CODE}>sonnet45</code> as the default model.
          </p>
        </>
      ),
    },
    {
      title: 'Run Hermes',
      body: (
        <>
          <CodeSnippet>{'adp hermes'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Start an interactive session using your ADP login. The launcher starts or reuses the
            local proxy for your selected deployment, including one already running for Codex.
            Your ADP model access and budgets apply to requests through the gateway.
          </p>
          <p>For a single prompt:</p>
          <CodeSnippet>{'adp hermes --oneshot "Explain this repository"'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Always launch with <code className={CODE}>adp hermes</code> so it uses the current
            ADP connection.
          </p>
          <details className="mt-1">
            <summary className={SUMMARY}>Choose a deployment or model</summary>
            <div className="mt-2 space-y-2">
              <p>
                If you have registered a deployment named <code className={CODE}>dev</code>,
                select it for this session:
              </p>
              <CodeSnippet>{'adp --deployment dev hermes'}</CodeSnippet>
              <p>
                Switching deployments requires no setup changes. Use{' '}
                <code className={CODE}>--model</code> to choose another model available to your
                selected deployment.
              </p>
            </div>
          </details>
        </>
      ),
    },
  ];

  const kimiSteps: SetupStep[] = [
    {
      title: 'Prerequisites',
      body: (
        <ul className="list-disc space-y-1">
          <li>
            Kimi Code and the ADP Kimi adapter installed and configured on your machine. Ask your
            platform administrator to provision the adapter if it is not already available.
          </li>
          <li>Your ADP deployment must provide access to the Kimi model configured in the adapter.</li>
          <AdpPrereqItems />
        </ul>
      ),
    },
    {
      title: 'Install the adp CLI',
      body: <InstallAdpStep baseUrl={baseUrl} />,
    },
    {
      title: 'Sign in',
      body: <SignInStep />,
    },
    {
      title: 'Check the Kimi connection',
      body: (
        <>
          <CodeSnippet>{'adp kimi --version\nadp kimi doctor'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Confirm that Kimi starts and review its diagnostics. The adapter is configured
            separately from the ADP CLI and uses your existing ADP login.
          </p>
        </>
      ),
    },
    {
      title: 'Run Kimi',
      body: (
        <>
          <CodeSnippet>{'adp kimi'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Start an interactive Kimi Code session through the configured ADP adapter. Your
            selected deployment supplies the gateway connection and authentication.
          </p>
          <p>For a single prompt:</p>
          <CodeSnippet>{'adp kimi --prompt "Explain this repository"'}</CodeSnippet>
          <p className="text-gray-500 dark:text-gray-400">
            Launch with <code className={CODE}>adp kimi</code> to use your ADP connection.
            For Kimi's available options, run <code className={CODE}>adp kimi --help</code>.
          </p>
          <details className="mt-1">
            <summary className={SUMMARY}>Choose a deployment</summary>
            <div className="mt-2 space-y-2">
              <p>
                If you have registered a deployment named <code className={CODE}>dev</code>,
                select it for this session:
              </p>
              <CodeSnippet>{'adp --deployment dev kimi'}</CodeSnippet>
              <p>The selected deployment must allow the model configured in your Kimi adapter.</p>
            </div>
          </details>
        </>
      ),
    },
  ];

  const renderToolSteps = (steps: SetupStep[]) => (
    <div className="space-y-6 text-gray-700 dark:text-gray-300">
      {steps.map((step, index) => (
        <Step key={step.title} index={index} title={step.title}>
          {step.body}
        </Step>
      ))}
    </div>
  );

  return (
    <div className="space-y-8">
      <section className="space-y-4">
        <SectionHeading title="Set up your CLI">
          Pick your tool — each tab is the complete recipe, start to finish.
        </SectionHeading>
        <Card>
          <Tabs defaultValue="claude-code">
            <TabsList className="flex-wrap">
              <Tab value="claude-code">Claude Code</Tab>
              <Tab value="codex">Codex</Tab>
              <Tab value="hermes">Hermes</Tab>
              <Tab value="kimi">Kimi Code</Tab>
            </TabsList>
            <TabPanel value="claude-code">{renderToolSteps(claudeCodeSteps)}</TabPanel>
            <TabPanel value="codex">{renderToolSteps(codexSteps)}</TabPanel>
            <TabPanel value="hermes">{renderToolSteps(hermesSteps)}</TabPanel>
            <TabPanel value="kimi">{renderToolSteps(kimiSteps)}</TabPanel>
          </Tabs>
        </Card>
      </section>

      <section className="space-y-4">
        <SectionHeading title="Verify">
          One check, whichever tool you set up.
        </SectionHeading>
        <Card>
          <CardTitle>Verify it works</CardTitle>
          <p className="mt-2 text-sm text-gray-700 dark:text-gray-300">
            Confirm that your assistant replies. For local coding, use a small test project:
            ask it to read and edit a file and run the tests, then inspect the changes and test
            results. Check your own gateway request history for the last 15 minutes:
          </p>
          <CodeSnippet>{USAGE_VERIFICATION_COMMAND}</CodeSnippet>
          <p className="mt-2 text-sm text-gray-700 dark:text-gray-300">
            Match the request time, model and status to your test. This reads at most 20 records
            from your selected deployment. A page can be incomplete; narrow the time window or
            follow the returned continuation cursor. Recorded costs are estimates.
          </p>
          <p className="mt-2 text-sm text-gray-700 dark:text-gray-300">
            <strong>Verify shared ADP tools separately:</strong> ask your assistant to list the
            tools available from <code className={CODE}>adp-tools</code> without calling any of
            them. Confirm that it lists available tools. A registered connection or a successful
            model reply does not confirm tool discovery.
          </p>
        </Card>
      </section>
    </div>
  );
}
