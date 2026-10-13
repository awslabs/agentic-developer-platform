import { mkdtempSync, mkdirSync, readFileSync, rmSync, symlinkSync, writeFileSync, readlinkSync } from 'node:fs';
import { createHash } from 'node:crypto';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { ChildProcess } from 'node:child_process';
import { CREW_MODEL_SHA256, consolidateKiroCrew, renderCrewConfig, startKiroCrew } from './crew-kirocrew';

let root: string;
let home: string;
let model: string;
let modelSha256: string;
let defaults: string;
const adapter = { baseUrl: 'http://127.0.0.1:4555', secret: 'a'.repeat(64) };
beforeEach(() => {
  root = mkdtempSync(join(tmpdir(), 'adp-crew-'));
  home = join(root, 'workspace');
  model = join(root, 'model.gguf');
  const fixture = Buffer.alloc(1_000_000, 0x51);
  modelSha256 = createHash('sha256').update(fixture).digest('hex');
  writeFileSync(model, fixture);
  defaults = join(root, 'default-agent.json');
  writeFileSync(defaults, JSON.stringify({ name: 'kirocrew', model: 'auto', tools: ['fs_read', '@kirocrew-core'], allowedTools: [] }));
});
afterEach(() => rmSync(root, { recursive: true, force: true }));

function nativeProfile(_env: NodeJS.ProcessEnv, key: string): Promise<string> {
  return Promise.resolve(({ 'agent.acp_backend': 'claude', 'agent.member_acp_backend': 'claude',
    'memory.embed_model_path': model } as Record<string, string>)[key] ?? '');
}

function childProcess() {
  const kill = jest.fn(() => true);
  return { exitCode: null, signalCode: null, kill, on: jest.fn() } as unknown as ChildProcess;
}

test('native stop consolidation processes ten pending messages through the admitted adapter', async () => {
  const messages = Array.from({ length: 10 }, (_, index) => `pending-${index}`);
  const runner = jest.fn(async (_executable: string, _args: string[], _options: object) => {
    messages.splice(0);
    return { stdout: '', stderr: '' };
  });
  await consolidateKiroCrew(home, 'approved-model', adapter, runner as unknown as Parameters<typeof consolidateKiroCrew>[3]);
  expect(messages).toHaveLength(0);
  expect(runner).toHaveBeenCalledWith('/opt/kirocrew/venv/bin/kirocrew', ['consolidate', '--all'],
    expect.objectContaining({ cwd: home, timeout: 90_000,
      env: expect.objectContaining({ HOME: home, KIROCREW_HOME: home, ANTHROPIC_BASE_URL: adapter.baseUrl,
        ANTHROPIC_API_KEY: adapter.secret, ANTHROPIC_MODEL: 'approved-model' }) }));
  await expect(consolidateKiroCrew(home, 'approved-model', adapter, (async () => {
    throw new Error('private message must not be logged');
  }) as never)).rejects.toThrow('Kiro Crew consolidation failed');
});

test('renders a native Claude ACP profile in the retained home and preserves unrelated settings', async () => {
  mkdirSync(home);
  writeFileSync(join(home, 'config.json'), JSON.stringify({ tunnel: { enabled: false }, agent: { streaming: false } }));
  await renderCrewConfig(home, 'approved-model', model, modelSha256, defaults);
  const config = JSON.parse(readFileSync(join(home, 'config.json'), 'utf8'));
  expect(config.tunnel).toEqual({ enabled: false });
  expect(config.agent).toEqual({ streaming: false, acp_backend: 'claude', member_acp_backend: 'claude',
    model: 'approved-model', sandbox: 'auto', sandbox_allow_unsandboxed_exec: true, default_agent: 'kirocrew', session_control: true });
  expect(config.memory).toEqual({ embed_model_path: model, embedding_dim: 1024 });
  expect(config.dashboard.url).toBe('http://127.0.0.1:5476');
  expect(JSON.parse(readFileSync(join(home, '.kiro/agents/kirocrew.json'), 'utf8'))).toEqual({
    name: 'kirocrew', tools: ['fs_read', '@kirocrew-core'], allowedTools: [], model: 'approved-model',
  });
});

test('healthy response only admits a rendered Claude backend', async () => {
  const child = childProcess();
  const launch = jest.fn((_env: NodeJS.ProcessEnv) => child);
  const request = jest.fn(async () => new Response(JSON.stringify({ ok: true, app: 'kirocrew' })));
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256, adapter, defaultAgent: defaults, checkProfile: nativeProfile, launch, request })).resolves.toBe(child);
  expect(launch.mock.calls).toHaveLength(1);
  expect(launch.mock.calls[0][0]).toMatchObject({ HOME: home, KIROCREW_HOME: home,
    ANTHROPIC_BASE_URL: adapter.baseUrl, ANTHROPIC_API_KEY: adapter.secret, ANTHROPIC_MODEL: 'approved-model' });
  expect(launch.mock.calls[0][0].AWS_ACCESS_KEY_ID).toBeUndefined();
  expect(request.mock.calls).toHaveLength(1);
  expect(child.kill).not.toHaveBeenCalled();
});

test('a healthy HTTP response with another ACP backend still fails startup', async () => {
  const child = childProcess();
  const request = jest.fn(async () => {
    const path = join(home, 'config.json');
    const config = JSON.parse(readFileSync(path, 'utf8'));
    config.agent.acp_backend = 'kiro-cli';
    writeFileSync(path, JSON.stringify(config));
    return new Response(JSON.stringify({ ok: true, app: 'kirocrew' }));
  });
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256, adapter, defaultAgent: defaults, checkProfile: nativeProfile, launch: () => child, request }))
    .rejects.toThrow('Claude ACP backend unavailable');
  expect(child.kill).toHaveBeenCalledWith('SIGTERM');
});

test('a symlinked agent directory cannot escape the retained home', async () => {
  mkdirSync(join(home, '.kiro'), { recursive: true });
  symlinkSync(root, join(home, '.kiro', 'agents'));
  await expect(renderCrewConfig(home, 'approved-model', model, modelSha256, defaults)).rejects.toThrow('inside the retained home');
});

test('readiness times out in 30 seconds, stopping the gateway', async () => {
  const child = childProcess();
  let elapsed = 0;
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256, adapter, defaultAgent: defaults, checkProfile: nativeProfile, launch: () => child,
    request: async () => new Response(JSON.stringify({ ok: false })), now: () => elapsed,
    pause: async ms => { elapsed += ms; } })).rejects.toThrow('timed out after 30 seconds');
  expect(child.kill).toHaveBeenCalledWith('SIGTERM');
});

test('a missing or non-loopback model adapter fails before Crew starts', async () => {
  const launch = jest.fn();
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256,
    defaultAgent: defaults, checkProfile: nativeProfile, launch })).rejects.toThrow('Scoped Crew model adapter unavailable');
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256,
    defaultAgent: defaults, checkProfile: nativeProfile, launch,
    adapter: { ...adapter, baseUrl: 'https://provider.example.test' } })).rejects.toThrow('Scoped Crew model adapter unavailable');
  expect(launch).not.toHaveBeenCalled();
});

test('a native profile that resolves to kiro-cli fails before gateway launch', async () => {
  const launch = jest.fn();
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256, adapter,
    defaultAgent: defaults, launch, checkProfile: async (env, key) => key === 'agent.acp_backend'
      ? 'kiro-cli' : nativeProfile(env, key) })).rejects.toThrow('native profile incompatible: agent.acp_backend');
  expect(launch).not.toHaveBeenCalled();
});

test('a corrupt baked embedding model is rejected before launch, with no download request', async () => {
  const launch = jest.fn();
  const request = jest.fn();
  writeFileSync(model, Buffer.alloc(1_000_000, 0x52));
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256, adapter, defaultAgent: defaults, checkProfile: nativeProfile, launch, request }))
    .rejects.toThrow('checksum mismatch');
  expect(launch).not.toHaveBeenCalled();
  expect(request).not.toHaveBeenCalled();
});

test('the image pins the stable unmodified wheel, native defaults and locked ACP clients', () => {
  const dockerfile = readFileSync(join(__dirname, '..', '..', 'Dockerfile.sandbox'), 'utf8');
  const clients = JSON.parse(readFileSync(join(__dirname, '..', '..', 'kirocrew-clients', 'package-lock.json'), 'utf8'));
  expect(dockerfile).toContain('0a11b9ba3cb1d47508865bd116c4631d7899a39c770d590a53f358a871fc0ee8');
  expect(dockerfile).toContain('https://download.crew.kiro.dev/cli/stable/0.8.0/kirocrew-0.8.0-py3-none-any.whl');
  expect(dockerfile).toContain('python:3.12-slim-trixie');
  expect(dockerfile).toContain('defaults.json');
  expect(dockerfile).toContain('COPY --from=wheel /opt/kirocrew/default-agent.json /opt/kirocrew/default-agent.json');
  for (const [name, version] of [['@agentclientprotocol/claude-agent-acp', '0.89.1'],
    ['@anthropic-ai/claude-code', '2.1.296']]) {
    expect(clients.packages['node_modules/' + name].version).toBe(version);
    expect(clients.packages['node_modules/' + name].integrity).toMatch(/^sha512-/);
  }
});

test('the image bake pins the upstream model hash and never references a runtime download', () => {
  const dockerfile = readFileSync(join(__dirname, '..', '..', 'Dockerfile.sandbox'), 'utf8');
  expect(dockerfile).toContain(CREW_MODEL_SHA256);
  expect(dockerfile).toContain('sha256sum -c -');
  expect(dockerfile).toContain('COPY --from=embedding /opt/kirocrew/models/ /opt/kirocrew/models/');
  expect(dockerfile).toContain('https://d3j0sthz5doyui.cloudfront.net/models/qwen3-embedding-0.6b.gguf');
});

test('a missing embedding model cannot start the gateway or download one', async () => {
  const launch = jest.fn();
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: join(root, 'missing.gguf'), adapter, launch }))
    .rejects.toThrow();
  expect(launch).not.toHaveBeenCalled();
});

test.each(['10.3.4.5', '172.16.1.2', '172.31.1.2', '192.168.1.2'])(
  'exposes Kiro Crew for private pod IP %s and renders the externally routed origin', async podIP => {
  const child = childProcess();
  const launch = jest.fn((_env: NodeJS.ProcessEnv) => child);
  const request = jest.fn(async (_input: string | URL | Request) => new Response(JSON.stringify({ ok: true, app: 'kirocrew' })));
  await startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256,
    defaultAgent: defaults, adapter, checkProfile: nativeProfile, launch, request,
    podIP, dashboardOrigin: 'https://crew.example.test', authScratch: root });
  expect(JSON.parse(readFileSync(join(home, 'config.json'), 'utf8')).dashboard.url).toBe('https://crew.example.test');
  expect(readlinkSync(join(home, 'token_signing.key'))).toMatch(/^\/.*crew-auth-.*\/token_signing\.key$/);
  expect(launch.mock.calls[0][0]).toMatchObject({ KIROCREW_BIND: '0.0.0.0',
    KIROCREW_CORS_ORIGINS: 'https://crew.example.test' });
  expect(request.mock.calls[0][0]).toBe('http://127.0.0.1:5476/api/health');
});

test.each(['10.256.1.2', '192.168.1.2.3', '172.16.1.2.3', '172.15.1.2', '172.32.1.2',
  '192.169.1.2', '127.0.0.1', '8.8.8.8'])(
  'rejects invalid or non-private pod IP %s before launching Kiro Crew', async podIP => {
  const launch = jest.fn(() => childProcess());
  const request = jest.fn(async () => new Response(JSON.stringify({ ok: true, app: 'kirocrew' })));
  await expect(startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256,
    defaultAgent: defaults, adapter, checkProfile: nativeProfile, launch, request,
    podIP, dashboardOrigin: 'https://crew.example.test', authScratch: root }))
    .rejects.toThrow('Crew dashboard requires a private pod IP');
  expect(launch).not.toHaveBeenCalled();
  expect(request).not.toHaveBeenCalled();
});

test('rejects an insecure dashboard origin before launching', async () => {
  await expect(renderCrewConfig(home, 'approved-model', model, modelSha256, defaults,
    'http://crew.example.test')).rejects.toThrow('HTTPS origin');
});

test('a replacement pod rotates its signing key without losing its retained profile', async () => {
  const options = { modelPath: model, modelSha256, defaultAgent: defaults, adapter,
    podIP: '10.3.4.5', dashboardOrigin: 'https://crew.example.test', authScratch: root,
    checkProfile: nativeProfile, launch: () => childProcess(),
    request: async () => new Response(JSON.stringify({ ok: true, app: 'kirocrew' })) };
  await startKiroCrew(home, 'approved-model', undefined, options);
  const firstKey = readFileSync(join(home, 'token_signing.key'));
  const firstPath = readlinkSync(join(home, 'token_signing.key'));
  await startKiroCrew(home, 'approved-model', undefined, options);
  expect(readlinkSync(join(home, 'token_signing.key'))).not.toBe(firstPath);
  expect(readFileSync(join(home, 'token_signing.key'))).not.toEqual(firstKey);
  expect(JSON.parse(readFileSync(join(home, 'config.json'), 'utf8')).agent.model).toBe('approved-model');
});

test('headless private Crew binds to its pod IP without enabling browser origin', async () => {
  const launch = jest.fn((_env: NodeJS.ProcessEnv) => childProcess());
  const request = jest.fn(async () => new Response(JSON.stringify({ ok: true, app: 'kirocrew' })));
  await startKiroCrew(home, 'approved-model', undefined, { modelPath: model, modelSha256,
    defaultAgent: defaults, adapter, checkProfile: nativeProfile, launch, request, podIP: '10.3.4.5' });
  expect(launch.mock.calls[0][0]).toMatchObject({ KIROCREW_BIND: '0.0.0.0' });
  expect(launch.mock.calls[0][0].KIROCREW_CORS_ORIGINS).toBeUndefined();
});
