/**
 * CLI Setup page (route `/setup`, unchanged).
 *
 * Issue #4159 restructured this page. It was titled "Claude Code Setup" while
 * actually covering two tools, and the reading order was convoluted: Codex was
 * buried inside the Claude Code numbered flow and the download buttons sat below
 * the step that told users to go find them. It is now a common "connect your
 * machine" section, tool tabs, and a shared verify step
 * — all owned by `SetupInstructions`, which also hosts the download cards and
 * the Connect CLI panel so nothing forward-references a later section.
 */

import { SetupInstructions } from '@/components/setup/SetupInstructions';
import { Card, CardTitle, Alert } from '@/components/ui';
import { useAuth } from '@/hooks/useAuth';


export default function ClaudeSetup() {
  const { user, isAuthenticated } = useAuth();

  return (
    <div className="space-y-8">
      <div>
        <h1 className="text-2xl font-bold text-gray-900 dark:text-white">
          CLI Setup
        </h1>
        <p className="text-gray-500 dark:text-gray-400 mt-1">
          Use Claude Code, Codex, Hermes or Kimi Code on your machine with the platform gateway as the backend.
        </p>
      </div>

      {/* Approval note (Issue #4146 / #4144): an approved-but-org-less user, or one
          whose CLI session outlived their org assignment, gets a 409 on every
          inference call. Make that self-explanatory rather than a support ticket. */}
      <Alert variant="warning" title="Waiting on approval?">
        Until a platform administrator approves your account and assigns it to an organization,
        inference calls are rejected with HTTP 409{' '}
        <code className="font-mono">user_not_assigned_to_org</code> — setup will look correct but
        every request will fail. You can request access from{' '}
        <a
          href="/settings/connections"
          className="underline text-primary-700 dark:text-primary-300"
        >
          Settings → Connections
        </a>
        .
      </Alert>

      {/* Sections 1-3: connect your machine → per-tool tabs → verify.
          Owns ScriptDownloadList and ConnectCliPanel (Issue #4159). */}
      <SetupInstructions />

      {/* Troubleshooting */}
      <Card>
        <CardTitle>Troubleshooting</CardTitle>
        <div className="mt-4 space-y-4 text-sm text-gray-700 dark:text-gray-300">
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              401 Unauthorized — token expired
            </h4>
            <p className="mt-1">
              Your stored refresh token is no longer valid, so the helper cannot mint a token.
              For GitHub accounts, re-run{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp login
              </code>{' '}
              and approve in the browser (use{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp login --no-browser
              </code>{' '}
              over SSH). Native platform administrators use{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp admin login
              </code>
              . This applies to Claude
              Code, Codex, Hermes and Kimi Code — they share the same ADP login.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              Hermes asks you to run setup
            </h4>
            <p className="mt-1">
              Run{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp hermes setup
              </code>{' '}
              to refresh the ADP configuration, then launch with{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp hermes
              </code>
              . If Hermes does not recognize the configuration commands, update Hermes first.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              Kimi ADP adapter is not installed
            </h4>
            <p className="mt-1">
              Ask your platform administrator to install and configure the Kimi ADP adapter on
              this machine, then run{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp kimi --version
              </code>{' '}
              to verify it. The adapter is a separate prerequisite for the ADP Kimi launcher.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              adp login fails — web sign-in not enabled
            </h4>
            <p className="mt-1">
              This deployment has not provisioned the CLI sign-in backend yet (an administrator
              needs to apply the gateway infrastructure). Until then, use the advanced token fallback in
              the Sign in step:{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                adp import
              </code>{' '}
              with a revealed refresh token.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              Codex sandbox — Operation not permitted
            </h4>
            <p className="mt-1">
              If Codex reports <code className="font-mono">bwrap: loopback</code> with
              <code className="font-mono"> Operation not permitted</code>, follow the Linux
              sandbox prerequisites in the Codex tab. Ubuntu 24.04 needs the distribution's
              Bubblewrap package and supplied AppArmor profile. Then repeat a local coding task
              with the sandbox enabled.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              503 Service Unavailable — shared ADP tools
            </h4>
            <p className="mt-1">
              If the registered adp-tools connection cannot list tools, ask a platform
              administrator to check the Tools backend readiness for this deployment. Model
              replies and local file or shell tools can work independently of shared ADP tools.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              409 Conflict — pending approval
            </h4>
            <p className="mt-1">
              A{' '}
              <code className="bg-gray-100 dark:bg-gray-700 px-1 rounded font-mono">
                user_not_assigned_to_org
              </code>{' '}
              error means your account is not yet approved and assigned to an organization. Your
              setup is fine — it will start working once an administrator approves you. Nothing to
              reconfigure.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              429 Too Many Requests — rate limit
            </h4>
            <p className="mt-1">
              You've hit your rate limit. Wait a moment and try again, or contact your administrator
              to increase your limits.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              402 Payment Required — budget exceeded
            </h4>
            <p className="mt-1">
              Your requests are being blocked by a budget cap. Contact your organization or
              department administrator to review your budget allocation.
            </p>
          </div>
          <div>
            <h4 className="font-semibold text-gray-900 dark:text-white">
              Connection Issues
            </h4>
            <p className="mt-1">
              Ensure you can reach the Gateway URL from your network. If you're behind a
              corporate firewall, you may need to configure proxy settings.
            </p>
          </div>
        </div>
      </Card>

      {/* Info alert */}
      <Alert variant="info" title="About the platform">
        The platform provides a secure, managed way to reach Amazon Bedrock from your CLI tools.
        It handles authentication, rate limiting, cost tracking, and usage monitoring automatically.
      </Alert>

      {/* User info if authenticated — reference material, so it sits at the bottom
          rather than between the user and the first setup step (Issue #4159). */}
      {isAuthenticated && user && (
        <Card>
          <CardTitle>Your Access Information</CardTitle>
          <div className="mt-4 grid grid-cols-1 md:grid-cols-2 gap-4">
            <div>
              <label className="text-sm font-medium text-gray-500 dark:text-gray-400">
                User ID
              </label>
              <p className="mt-1 font-mono text-sm text-gray-900 dark:text-white">
                {user.id}
              </p>
            </div>
            <div>
              <label className="text-sm font-medium text-gray-500 dark:text-gray-400">
                Role
              </label>
              <p className="mt-1 text-gray-900 dark:text-white capitalize">
                {user.role ? user.role.replace(/_/g, ' ') : '—'}
              </p>
            </div>
            {user.orgId && (
              <div>
                <label className="text-sm font-medium text-gray-500 dark:text-gray-400">
                  Organization
                </label>
                <p className="mt-1 font-mono text-sm text-gray-900 dark:text-white">
                  {user.orgId}
                </p>
              </div>
            )}
            {user.deptId && (
              <div>
                <label className="text-sm font-medium text-gray-500 dark:text-gray-400">
                  Department
                </label>
                <p className="mt-1 font-mono text-sm text-gray-900 dark:text-white">
                  {user.deptId}
                </p>
              </div>
            )}
          </div>
        </Card>
      )}

      {/* Support */}
      <Card>
        <CardTitle>Need Help?</CardTitle>
        <p className="mt-2 text-gray-600 dark:text-gray-400">
          If you're experiencing issues not covered above, contact your platform administrator
          or check the Log Viewer to see details about your API requests.
        </p>
      </Card>
    </div>
  );
}
