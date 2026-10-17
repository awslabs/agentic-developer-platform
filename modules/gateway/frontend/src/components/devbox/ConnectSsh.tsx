/**
 * ConnectSsh — Issue #8094.
 *
 * One-time setup block for reaching the box over SSH. Deliberately contains no
 * call to `/cloud-desktops/{id}/ssh-access`: that route mints 15-minute AWS
 * credentials for the CLI's ProxyCommand, which fetches them per connection. The
 * browser only ever shows the alias and the commands.
 */
import { CopyButton } from '@/components/ui/CopyButton';
import type { DevBox } from '@/hooks/useDevBox';

/** Mirrors `host_alias()` in modules/gateway/cli/adp-devbox.py for a legacy/default deployment. */
export function sshAlias(box: Pick<DevBox, 'desktop_id' | 'name'>): string {
  const name = (box.name ?? '').toLowerCase().replace(/[^a-z0-9-]/g, '-').replace(/^-+|-+$/g, '') || box.desktop_id;
  return `adp-devbox-${name.slice(0, 100)}`;
}

export default function ConnectSsh({ box }: { box: DevBox }) {
  const target = box.name && box.name.trim() ? box.name : box.desktop_id;
  const alias = sshAlias(box);
  const setup = ['adp update', `adp devbox ssh-config ${target}`, `adp devbox ssh ${target}`].join('\n');
  const running = box.status === 'running' && box.observed_state === 'running';

  return <section aria-label="Connect via SSH" className="mt-6">
    <h2 className="font-semibold">Connect via SSH</h2>
    <p className="mt-1 text-sm">
      SSH alias: <code data-testid="ssh-alias">{alias}</code>. Named deployments prefix the deployment name
      (for example <code>adp-devbox-dev-{target}</code>); the CLI prints the exact alias it wrote.
    </p>
    {!running && <p role="note" className="mt-1 text-sm text-amber-700 dark:text-amber-300">
      The box must be running before a connection can be established.
    </p>}
    <h3 className="mt-3 font-medium">Prerequisites (on your laptop)</h3>
    <ul className="list-disc pl-5 text-sm">
      <li>OpenSSH (including <code>ssh-keygen</code>).</li>
      <li>AWS CLI v2 and the Session Manager plugin. They only carry the temporary grant the CLI receives from ADP:
        do not run <code>aws configure</code> or supply personal AWS keys.</li>
      <li>The ADP CLI signed in (<code>adp login</code>, then <code>adp status</code>).</li>
    </ul>
    <h3 className="mt-3 font-medium">One-time setup</h3>
    <pre className="mt-1 overflow-x-auto rounded bg-gray-100 p-3 text-sm dark:bg-gray-900"><code data-testid="ssh-setup">{setup}</code></pre>
    <CopyButton value={setup} label="Copy commands" aria-label="Copy SSH setup commands" />
    <ol className="mt-3 list-decimal pl-5 text-sm">
      <li><code>adp devbox ssh-config {target}</code> writes one <code>~/.ssh/config</code> entry whose ProxyCommand
        fetches a fresh short-lived grant on every connection. Nothing long-lived is stored, here or on your laptop.</li>
      <li>Make a terminal connection first (<code>adp devbox ssh {target}</code>) and verify the server host-key fingerprint
        against the value your operator supplies. Never bypass an unknown-host warning.</li>
      <li>VS Code: install Remote - SSH and pick <code>{alias}</code> in <em>Connect to Host</em>. Kiro IDE and Kiro Crew
        remote-host (SSH) mode take the same alias.</li>
    </ol>
  </section>;
}
