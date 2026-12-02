import { mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { CREW_GITLAB_TIMEOUT_MS, CREW_HOST_ADP_CLI, setupCrewHomeGitLab } from './crew-home-gitlab';

const runId = '11111111-2222-4333-8444-555555555555';
const secret = 'a'.repeat(64);

function crewEnvironment(): NodeJS.ProcessEnv {
  return { HOME: '/mnt/crew', KIROCREW_HOME: '/mnt/crew',
    ADP_CREW_TOOLS_URL: 'http://127.0.0.1:41234', ADP_CREW_TOOLS_TOKEN: secret, ADP_CREW_RUN_ID: runId };
}

function withGlab(body: (glab: string) => Promise<void>): Promise<void> {
  const directory = mkdtempSync(join(tmpdir(), 'crew-glab-'));
  const glab = join(directory, 'glab');
  writeFileSync(glab, '#!/bin/sh\n', { mode: 0o755 });
  return body(glab).finally(() => rmSync(directory, { recursive: true, force: true }));
}

test('setup runs the box CLI in the Crew home with this host run\'s binding (#9955)', async () => {
  await withGlab(async glab => {
    const calls: Array<[string, string[], { env: NodeJS.ProcessEnv; cwd: string; timeout: number }]> = [];
    const reported: string[] = [];
    const environment = crewEnvironment();
    await expect(setupCrewHomeGitLab(environment, line => reported.push(line),
      async (file, args, options) => { calls.push([file, args, options]); return undefined; }, glab)).resolves.toBe(true);
    expect(calls).toHaveLength(1);
    const [file, args, options] = calls[0];
    expect([file, args]).toEqual([CREW_HOST_ADP_CLI, ['gitlab', 'setup']]);
    // The credential must land in the home the dashboard session reads, and the CLI must
    // see the same host-run values Kiro Crew gets -- no separate secret is introduced.
    expect(options.cwd).toBe('/mnt/crew');
    expect(options.env).toBe(environment);
    expect(options.env.HOME).toBe('/mnt/crew');
    expect(options.env.ADP_CREW_RUN_ID).toBe(runId);
    expect(options.timeout).toBe(CREW_GITLAB_TIMEOUT_MS);
    expect(reported.some(line => line.includes('crew_home_gitlab_ready'))).toBe(true);
  });
});

test('a refusal is journaled with its reason and never throws at the caller (#9955)', async () => {
  await withGlab(async glab => {
    const reported: string[] = [];
    const refusal = Object.assign(new Error('Command failed'),
      { stderr: 'This GitLab host is managed by another ADP deployment. Use a separate GLAB_CONFIG_DIR.\n' });
    await expect(setupCrewHomeGitLab(crewEnvironment(), line => reported.push(line),
      async () => { throw refusal; }, glab)).resolves.toBe(false);
    expect(reported).toHaveLength(1);
    expect(reported[0]).toContain('crew_home_gitlab_unavailable');
    expect(reported[0]).toContain('managed by another ADP deployment');
    expect(reported[0]).not.toContain(secret);
  });
});

test('a bundle without glab is skipped, not failed: that deployment has no managed GitLab (#9955)', async () => {
  const reported: string[] = [];
  const runner = jest.fn();
  await expect(setupCrewHomeGitLab(crewEnvironment(), line => reported.push(line),
    runner, join(tmpdir(), 'crew-glab-absent', 'glab'))).resolves.toBe(false);
  expect(runner).not.toHaveBeenCalled();
  expect(reported[0]).toContain('crew_home_gitlab_skipped');
});

test('setup refuses an environment with no home rather than writing to an unknown one (#9955)', async () => {
  await withGlab(async glab => {
    await expect(setupCrewHomeGitLab({ ADP_CREW_RUN_ID: runId }, () => undefined, async () => undefined, glab))
      .rejects.toThrow('home directory');
  });
});
