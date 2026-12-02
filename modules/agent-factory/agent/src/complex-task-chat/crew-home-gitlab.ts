/**
 * GitLab for agents in the Crew home (issue #9955).
 *
 * The owner shell gets `glab` and HTTPS Git from `prepare_shell.sh`, which runs
 * `adp gitlab setup` once per login as `ec2-user`. A Kiro Crew dashboard session runs as the
 * Crew agent user in `/mnt/crew`, a home that path never touches, so it had no GitLab
 * credential at all: asked to use GitLab, a session reported "nothing linked yet" and told
 * the owner to run a command the owner had already run. This is the same gap #9589 closed
 * for the ADP skills, #9628 for the Codex provider and #9655 for the home guidance.
 *
 * No new secret and no new privilege: the environment passed in is the one the entrypoint
 * already assembles and already hands to Kiro Crew, Claude Code, Codex and the ADP tools
 * shim. It carries `HOME=/mnt/crew` and the three `ADP_CREW_*` values the box CLI reads for
 * host-run mode, which is exactly what `adp gitlab setup` needs to mint a GitLab credential
 * for this owner. The CLI's own identity check, revoke-on-failure and exclusive-ownership
 * guard are untouched, so this home's grant is independent of the owner shell's: each is
 * revoked and reminted only by the path that recorded it.
 *
 * Advisory, like its neighbours: a failure is journaled and Kiro Crew still starts. It is
 * started before Kiro Crew and awaited after, so a slow GitLab never delays the dashboard
 * mint (a 60 s wait there once made "Open my EC2 Crew" fail, #8223).
 */

import { execFile as runFile } from 'node:child_process';
import { existsSync } from 'node:fs';
import { promisify } from 'node:util';

const execFile = promisify(runFile);

/** The box CLI and the `glab` it drives, both from the verified bundle. */
export const CREW_HOST_ADP_CLI = '/opt/adp/crew/current/host/adp/adp';
export const CREW_HOST_GLAB = '/opt/adp/crew/current/host/glab';

/** Minting a credential is two HTTPS round trips (ADP, then GitLab); allow for a cold box. */
export const CREW_GITLAB_TIMEOUT_MS = 120_000;

export type CrewGitLabRunner = (file: string, args: string[],
  options: { env: NodeJS.ProcessEnv; cwd: string; timeout: number; maxBuffer: number }) => Promise<unknown>;

/**
 * Sign this home in to the deployment's GitLab as the owner.
 *
 * Returns whether setup ran. It is skipped, not failed, on a bundle without `glab`: a box
 * whose deployment has no managed GitLab has nothing to sign in to.
 */
export async function setupCrewHomeGitLab(environment: NodeJS.ProcessEnv,
  report: (line: string) => void = line => process.stderr.write(`${line}\n`),
  runner: CrewGitLabRunner = execFile, glab: string = CREW_HOST_GLAB): Promise<boolean> {
  const home = environment.HOME;
  if (!home) throw new Error('Crew GitLab setup needs a home directory');
  if (!existsSync(glab)) {
    report(JSON.stringify({ event: 'crew_home_gitlab_skipped', message: 'the bundle ships no glab' }));
    return false;
  }
  try {
    await runner(CREW_HOST_ADP_CLI, ['gitlab', 'setup'],
      { env: environment, cwd: home, timeout: CREW_GITLAB_TIMEOUT_MS, maxBuffer: 16_384 });
  } catch (error) {
    // The CLI's own refusals are deliberately authored constants and safe to journal; a
    // child's other diagnostics are not, so only the message is kept and it is bounded.
    report(JSON.stringify({ event: 'crew_home_gitlab_unavailable',
      message: describe(error) }));
    return false;
  }
  report(JSON.stringify({ event: 'crew_home_gitlab_ready', home }));
  return true;
}

function describe(error: unknown): string {
  if (!(error instanceof Error)) return 'unknown';
  const streams = error as Error & { stderr?: string; stdout?: string };
  const text = (streams.stderr || streams.stdout || error.message || 'unknown').replace(/\s+/g, ' ').trim();
  return text.slice(0, 200) || 'unknown';
}
