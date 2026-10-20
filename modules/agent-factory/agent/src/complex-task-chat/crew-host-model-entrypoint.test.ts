import { EventEmitter } from 'node:events';
import { chmodSync, mkdirSync, mkdtempSync, rmSync, symlinkSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { ChildProcess } from 'node:child_process';
import { currentCrewHostModel, currentCrewModelToken, startCrewHostModel, verifyCrewHostModelProfile } from './crew-host-model-entrypoint';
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
  const child = Object.assign(new EventEmitter(), { kill: jest.fn(() => true) }) as unknown as ChildProcess;
  const supervisor = await startCrewHostModel({ config: () => {
    if (!active) throw new Error('rotated');
    return { runId, modelId, region: 'us-east-1', gatewayUrl };
  }, credentials: async () => ({ accessKeyId: 'TESTACCESSKEY', secretAccessKey: 'synthetic', sessionToken: 'temporary' }),
  send, modelToken: async () => 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', verifyProfile: () => modelId, renderTools,
  launch: (env, args) => { environment = env; command = args; return child; } });
  try {
    // #8380: the ADP tools shim is registered for this boot's adapter and run before Crew starts.
    expect(renderTools).toHaveBeenCalledWith('/mnt/crew', {
      command: '/opt/adp/crew/current/venv/bin/python3', args: ['/opt/adp/crew/current/host/adp/adp-mcp.py'],
      env: { ADP_CREW_TOOLS_URL: supervisor.adapter.baseUrl, ADP_CREW_TOOLS_TOKEN: supervisor.adapter.secret, ADP_CREW_RUN_ID: runId },
    });
    expect(environment.ANTHROPIC_BASE_URL).toBe(supervisor.adapter.baseUrl);
    expect(environment.ANTHROPIC_API_KEY).toBe(supervisor.adapter.secret);
    expect(environment.ANTHROPIC_MODEL).toBe(modelId);
    expect(command).toEqual(['gateway', '--no-open', '--no-tunnel', '--no-crons', '--port', '5476']);
    expect(environment.AWS_ACCESS_KEY_ID).toBeUndefined();
    const invoke = () => fetch(`${supervisor.adapter.baseUrl}/v1/messages`, { method: 'POST',
      headers: { 'content-type': 'application/json', 'x-api-key': supervisor.adapter.secret },
      body: JSON.stringify({ model: modelId, max_tokens: 20, messages: [{ role: 'user', content: 'hello' }] }) });
    expect((await invoke()).status).toBe(200);
    expect(send).toHaveBeenCalledTimes(4);
    active = false;
    expect((await invoke()).status).toBe(403);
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
