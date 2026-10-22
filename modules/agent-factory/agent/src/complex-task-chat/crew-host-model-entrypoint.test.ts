import { EventEmitter } from 'node:events';
import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { ChildProcess } from 'node:child_process';
import { DELIVERED_TOKEN_WAIT_MS, currentCrewHostModel, currentCrewModelToken, currentCrewModelTokenExpiry, probeClaudeBackend, startCrewHostModel, verifyCrewHostModelProfile, waitForDeliveredToken } from './crew-host-model-entrypoint';
import type { currentCrewHostAuthority } from './crew-host-entrypoint';

const runId = '11111111-2222-4333-8444-555555555555';
const modelId = 'us.anthropic.example-v1:0';
const gatewayUrl = 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev';
const config = { run_id: runId, lease_generation: 2,
  gateway_execute_arn: 'arn:aws:execute-api:us-east-1:000000000000:exampleapi/dev', model_id: modelId };

it('accepts only root-managed model policy matching the verified current host receipt', () => {
  const directory = mkdtempSync(join(tmpdir(), 'crew-model-'));
  const file = join(directory, 'model.json');
  const authority = () => ({ runId, generation: 2 } as ReturnType<typeof currentCrewHostAuthority>);
  try {
    writeFileSync(file, JSON.stringify(config), { mode: 0o640 });
    const read = () => currentCrewHostModel(file, authority, process.getuid!());
    expect(read()).toEqual({ runId, modelId, region: 'us-east-1', gatewayUrl });
    writeFileSync(file, JSON.stringify({ ...config, run_id: '00000000-0000-0000-0000-000000000000' }));
    expect(read).toThrow('stale');
    writeFileSync(file, JSON.stringify(config));
    chmodSync(file, 0o666);
    expect(read).toThrow('untrusted');
    chmodSync(file, 0o640);
    writeFileSync(file, JSON.stringify({ ...config, gateway_execute_arn: 'https://elsewhere.example' }));
    expect(read).toThrow();
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

it('boots Crew with only an ephemeral loopback key and refuses model calls after rotation', async () => {
  let active = true;
  const send = jest.fn(async (url: string | URL | Request) => String(url).includes('/model-token/refresh')
    ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ content: [{ type: 'text', text: 'yes' }],
    stop_reason: 'end_turn', usage: { input_tokens: 2, output_tokens: 1 } })));
  let environment: NodeJS.ProcessEnv = {};
  let command: string[] = [];
  const renderTools = jest.fn(async () => undefined);
  const awaitDeliveredToken = jest.fn(async () => 7);
  const reported: string[] = [];
  const probeBackend = jest.fn(async (env: NodeJS.ProcessEnv) => [
    `probe saw ${env.CLAUDE_CODE_EXECUTABLE}`, 'Crew host model: claude-agent-acp --version failed (ENOENT)']);
  const child = Object.assign(new EventEmitter(), { kill: jest.fn(() => true) }) as unknown as ChildProcess;
  const supervisor = await startCrewHostModel({ probeBackend, report: line => reported.push(line), config: () => {
    if (!active) throw new Error('rotated');
    return { runId, modelId, region: 'us-east-1', gatewayUrl };
  }, credentials: async () => ({ accessKeyId: 'TESTACCESSKEY', secretAccessKey: 'synthetic', sessionToken: 'temporary' }),
  send, modelToken: async () => 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', verifyProfile: () => modelId, renderTools,
  awaitDeliveredToken, launch: (env, args) => { environment = env; command = args; return child; } });
  try {
    // #8223 cause 55: Kiro Crew starts only after the gateway's first token push (or the bound), so
    // its early probes of the ADP tools shim do not quarantine `adp-tools` at every boot.
    expect(awaitDeliveredToken).toHaveBeenCalledTimes(1);
    expect(reported[0]).toBe('Crew host model: model token delivered after 7 ms');
    expect(renderTools.mock.invocationCallOrder[0]).toBeLessThan(awaitDeliveredToken.mock.invocationCallOrder[0]);
    // #8380: the ADP tools shim is registered for this boot's adapter and run before Crew starts.
    expect(renderTools).toHaveBeenCalledWith('/mnt/crew', {
      command: '/opt/adp/crew/current/venv/bin/python3', args: ['/opt/adp/crew/current/host/adp/adp-mcp.py'],
      env: { ADP_CREW_TOOLS_URL: supervisor.adapter.baseUrl, ADP_CREW_TOOLS_TOKEN: supervisor.adapter.secret, ADP_CREW_RUN_ID: runId },
    });
    expect(environment.ANTHROPIC_BASE_URL).toBe(supervisor.adapter.baseUrl);
    expect(environment.ANTHROPIC_API_KEY).toBe(supervisor.adapter.secret);
    expect(environment.ANTHROPIC_MODEL).toBe(modelId);
    // The bundle's Node must lead PATH: the Claude agent adapter is a `#!/usr/bin/env node` script (#8223 cause 31).
    expect(environment.PATH?.startsWith('/opt/adp/crew/current/host:')).toBe(true);
    expect(command).toEqual(['gateway', '--no-open', '--no-tunnel', '--no-crons', '--port', '5476']);
    // The Claude backend probe runs under the Crew environment, is reported line by line, and a
    // failing component never stops Kiro Crew from starting (the ACP attempt is the authority).
    expect(probeBackend).toHaveBeenCalledTimes(1);
    expect(reported.slice(1)).toEqual(['probe saw /opt/adp/crew/current/clients/node_modules/.bin/claude',
      'Crew host model: claude-agent-acp --version failed (ENOENT)']);
    expect(environment.AWS_ACCESS_KEY_ID).toBeUndefined();
    const invoke = () => fetch(`${supervisor.adapter.baseUrl}/v1/messages`, { method: 'POST',
      headers: { 'content-type': 'application/json', 'x-api-key': supervisor.adapter.secret },
      body: JSON.stringify({ model: modelId, max_tokens: 20, messages: [{ role: 'user', content: 'hello' }] }) });
    expect((await invoke()).status).toBe(200);
    expect(send).toHaveBeenCalledTimes(4);
    active = false;
    expect((await invoke()).status).toBe(503);
    expect(send).toHaveBeenCalledTimes(4);
  } finally { await supervisor.close(); }
  expect(child.kill).toHaveBeenCalledWith('SIGTERM');
});

it('refuses an unverified profile or a switched model instead of invoking a fallback backend', () => {
  const home = mkdtempSync(join(tmpdir(), 'crew-model-home-'));
  const agents = join(home, '.kiro', 'agents');
  const configFile = join(home, 'config.json');
  const agentFile = join(agents, 'kirocrew.json');
  try {
    mkdirSync(agents, { recursive: true });
    writeFileSync(configFile, JSON.stringify({ agent: { acp_backend: 'claude', member_acp_backend: 'claude', model: modelId },
      memory: { embed_model_path: '/opt/adp/crew/current/models/qwen3-embedding-0.6b-q8_0.gguf' } }));
    writeFileSync(agentFile, JSON.stringify({ name: 'kirocrew', model: modelId }));
    expect(verifyCrewHostModelProfile(home, modelId)).toBe(modelId);
    expect(() => verifyCrewHostModelProfile(home, 'another-model')).toThrow();
    writeFileSync(agentFile, JSON.stringify({ name: 'kirocrew', model: 'another-model' }));
    expect(() => verifyCrewHostModelProfile(home, modelId)).toThrow();
    rmSync(agentFile);
    symlinkSync(configFile, agentFile);
    expect(() => verifyCrewHostModelProfile(home, modelId)).toThrow();
    rmSync(agentFile);
    const external = mkdtempSync(join(tmpdir(), 'crew-other-agent-'));
    try {
      rmSync(agents, { recursive: true });
      symlinkSync(external, agents);
      writeFileSync(join(external, 'kirocrew.json'), JSON.stringify({ name: 'kirocrew', model: modelId }));
      expect(() => verifyCrewHostModelProfile(home, modelId)).toThrow('Untrusted');
    } finally { rmSync(external, { recursive: true, force: true }); }
  } finally { rmSync(home, { recursive: true, force: true }); }
});

test('host model reads only the current private token and rejects expired or foreign runs', () => {
  const directory = mkdtempSync(join(tmpdir(), 'crew-token-'));
  const tokenFile = join(directory, 'token.json');
  try {
    const payload = { run_id: runId, lease_generation: 2,
      token: 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', expires_at: 1_800_000_060 };
    writeFileSync(tokenFile, JSON.stringify(payload), { mode: 0o600 });
    const read = (id = runId, generation = 2, now = 1_800_000_000) =>
      currentCrewModelToken(id, generation, tokenFile, now, process.getuid!());
    expect(read()).toBe(payload.token);
    expect(() => read('00000000-0000-4000-8000-000000000000')).toThrow();
    expect(() => read(runId, 3)).toThrow();
    expect(() => read(runId, 2, payload.expires_at)).toThrow();
    chmodSync(tokenFile, 0o644);
    expect(read).toThrow('Untrusted');
    rmSync(tokenFile);
    symlinkSync(join(directory, 'elsewhere'), tokenFile);
    expect(read).toThrow();
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('a start-up refusal is named on stderr and a stale authority receipt is the named reason after a slow resume', async () => {
  // dev 2026-10-20: adp-crew.service restarted in a loop with an empty journal. The authority
  // receipt published at enrolment carried the run lease; readiness retries outlived it, so the
  // service refused "stale" at start — silently, because the entry point swallowed the error.
  const { describeHostModelFailure } = await import('./crew-host-model-entrypoint');
  const { currentCrewHostAuthority } = await import('./crew-host-trusted');
  const directory = mkdtempSync(join(tmpdir(), 'crew-authority-'));
  try {
    chmodSync(directory, 0o700);
    const uid = process.getuid!();
    const authority = { run_id: runId, tenant_id: 'tenant', user_id: 'owner', box_id: 'box', instance_ref: 'i-0123456789abcdef0',
      private_ip: '10.2.3.4', profile_revision: 'profile-r1', restore_manifest_version: 0, lease_generation: 2,
      lease_expires_at: 1_800_000_300, gateway_fingerprint: 'a'.repeat(64),
      verification_keys: { k1: '-----BEGIN PUBLIC KEY-----\nMCowBQYDK2VwAyEA3Og+curactMTP/SVmWcAy6XPt8qtlK7mxwzzmT0MCRs=\n-----END PUBLIC KEY-----\n' } };
    const { verification_keys: _keys, gateway_fingerprint: _fp, ...ready } = authority;
    const files = { authority: join(directory, 'crew-host.json'), ready: join(directory, 'crew-ready'), profile: join(directory, 'profile.json') };
    writeFileSync(files.authority, JSON.stringify(authority), { mode: 0o640 });
    writeFileSync(files.ready, JSON.stringify(ready), { mode: 0o640 });
    writeFileSync(files.profile, JSON.stringify({ revision: 'profile-r1' }), { mode: 0o644 });
    const read = (now: number) => currentCrewHostAuthority(files.authority, files.ready, files.profile, now, uid);
    expect(read(1_800_000_000).runId).toBe(runId);
    let refused: unknown;
    try { read(1_800_000_300); } catch (error) { refused = error; }
    expect(describeHostModelFailure(refused)).toBe('Crew host model refused: Error: Crew host authority is stale or unverified');
    // The service entry point reports whatever stopped the start-up, never an empty line.
    await expect(startCrewHostModel({ config: () => { throw new Error('Crew host model configuration is stale'); } }))
      .rejects.toThrow('Crew host model configuration is stale');
    expect(describeHostModelFailure(new Error('x\ny'))).toBe('Crew host model refused: Error: x y');
    expect(describeHostModelFailure('not an error')).toBe('Crew host model refused: Error');
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('the Claude backend probe names each component, bounds its output and never leaks the adapter secret', async () => {
  const environment: NodeJS.ProcessEnv = {
    CLAUDE_CODE_EXECUTABLE: '/opt/adp/crew/current/clients/node_modules/.bin/claude',
    CLAUDE_AGENT_ACP_BIN: '/opt/adp/crew/current/clients/node_modules/.bin/claude-agent-acp',
    ANTHROPIC_API_KEY: 'a'.repeat(64), HOME: '/mnt/crew',
  };
  const calls: Array<[string, string[]]> = [];
  const runner = async (file: string, args: string[], env: NodeJS.ProcessEnv) => {
    calls.push([file, args]);
    expect(env).toBe(environment);
    if (file.endsWith('/claude')) return `2.1.296 (Claude Code)\nsecond line ${'x'.repeat(300)}`;
    throw Object.assign(new Error(`spawn ${file} ENOENT  with   spaces`), { code: 'ENOENT' });
  };
  const lines = await probeClaudeBackend(environment, runner);
  expect(calls).toEqual([[environment.CLAUDE_CODE_EXECUTABLE, ['--version']], [environment.CLAUDE_AGENT_ACP_BIN, ['--version']]]);
  expect(lines[0]).toBe('Crew host model: claude --version -> 2.1.296 (Claude Code)');
  expect(lines[1]).toMatch(/^Crew host model: claude-agent-acp --version failed \(spawn .*ENOENT with spaces\)$/);
  expect(lines.join('\n')).not.toContain('a'.repeat(64));
  expect(await probeClaudeBackend({}, runner)).toEqual([
    'Crew host model: claude not configured', 'Crew host model: claude-agent-acp not configured']);
});


test('the token expiry reader shares the token reader\'s trust checks and returns expires_at (#8223 Dev Box tool latency)', () => {
  const directory = mkdtempSync(join(tmpdir(), 'crew-token-expiry-'));
  chmodSync(directory, 0o700);
  const tokenFile = join(directory, 'token.json');
  const id = '11111111-2222-4333-8444-555555555555';
  writeFileSync(tokenFile, JSON.stringify({ run_id: id, lease_generation: 3, token: 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', expires_at: 1_800_000_060 }), { mode: 0o600 });
  try {
    expect(currentCrewModelTokenExpiry(id, 3, tokenFile, 1_800_000_000, process.getuid!())).toBe(1_800_000_060);
    expect(() => currentCrewModelTokenExpiry(id, 3, tokenFile, 1_800_000_060, process.getuid!())).toThrow('expired or replaced');
    expect(() => currentCrewModelTokenExpiry(id, 4, tokenFile, 1_800_000_000, process.getuid!())).toThrow('expired or replaced');
  } finally { rmSync(directory, { recursive: true, force: true }); }
});

test('the delivered-token wait polls until the expiry is readable and gives up at the bound (#8223 cause 55)', async () => {
  const sleeps: number[] = [];
  const sleep = async (ms: number) => { sleeps.push(ms); };
  let attempts = 0;
  const lateReader = async () => { attempts += 1; if (attempts < 3) throw new Error('ENOENT'); return 1_800_000_000; };
  expect(typeof await waitForDeliveredToken(lateReader, 60_000, 500, sleep)).toBe('number');
  expect(sleeps).toEqual([500, 500]);
  // A reader that throws synchronously (the file read inside the call) is tolerated the same way.
  const syncThrower = (() => { throw new Error('ENOENT'); }) as unknown as () => Promise<number>;
  expect(await waitForDeliveredToken(syncThrower, 0, 500, sleep)).toBeUndefined();
  expect(DELIVERED_TOKEN_WAIT_MS).toBe(60_000);
});
