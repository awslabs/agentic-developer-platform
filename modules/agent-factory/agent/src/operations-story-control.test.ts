jest.mock('@anthropic-ai/claude-agent-sdk', () => ({
  query: jest.fn(), createSdkMcpServer: jest.fn(({ tools }) => ({ tools })),
  tool: jest.fn((name) => ({ name })),
}));
jest.mock('./model-policy-runtime', () => ({
  prepareModelQuery: async (params: unknown) => params,
  ModelPolicyRefused: class extends Error {},
}));

import { query } from '@anthropic-ai/claude-agent-sdk';
import { createHash, generateKeyPairSync, KeyObject, randomUUID, sign } from 'node:crypto';
import { mkdtempSync, readFileSync, rmSync } from 'node:fs';
import * as http from 'node:http';
import { AddressInfo } from 'node:net';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { main } from './operations-story-entry';
import { ENVELOPE_HEADER } from './control-listener';
import { ENVELOPE_AUDIENCE, ENVELOPE_ISSUER, ENVELOPE_VERSION } from './control-envelope';
import * as revalidation from './control-revalidation';

const TOKEN = 'operations-control-test-token';

function deferred<T = void>() {
  let resolve!: (value: T) => void;
  const promise = new Promise<T>(done => { resolve = done; });
  return { promise, resolve };
}

async function fixture() {
  const server = http.createServer();
  await new Promise<void>(resolve => server.listen(0, '127.0.0.1', resolve));
  const port = (server.address() as AddressInfo).port;
  await new Promise<void>(resolve => server.close(() => resolve()));
  const directory = mkdtempSync(join(tmpdir(), 'operations-controls-'));
  const keys = generateKeyPairSync('ed25519');
  const previousEnv = process.env;
  process.env = {
    ...previousEnv,
    ADP_ENGINE_OPERATIONS_STORY: 'true', AGENT_TYPE: 'operations', ISSUE_NUMBER: '12',
    ADP_RULES_DIR: join(__dirname, '..', '..', 'rules'),
    ADP_OPERATIONS_STORY_CONTEXT: JSON.stringify({ title: 'Verify the release', workflows: ['deploy.yml'] }),
    ADP_OPERATIONS_REPORT_FILE: join(directory, 'report.json'), WORK_DIR: directory,
    FEATURE_AGENT_CONTROL_ENABLED: 'true', ADP_CONTROL_BIND_ADDRESS: '127.0.0.1',
    ADP_CONTROL_PORT: String(port), ADP_CONTROL_TOKEN: TOKEN, ADP_CONTROL_GENERATION: '1',
    ADP_CONTROL_RUN_ID: 'operations-fixture',
    ADP_CONTROL_TOKEN_EXPIRES_AT: new Date(Date.now() + 60_000).toISOString(),
    ADP_POD_DEADLINE_AT: new Date(Date.now() + 60_000).toISOString(),
    ADP_CONTROL_ENVELOPE_KEYS: JSON.stringify({ fixture: keys.publicKey.export({ type: 'spki', format: 'pem' }) }),
  };
  return {
    port, keys, directory,
    restore: () => { process.env = previousEnv; rmSync(directory, { recursive: true, force: true }); },
  };
}

function request(port: number, path: string, body?: string, envelope?: string, token = TOKEN) {
  return new Promise<{ status: number; body: any }>((resolve, reject) => {
    const req = http.request({ host: '127.0.0.1', port, path, method: body ? 'POST' : 'GET', headers: {
      Authorization: `Bearer ${token}`, 'content-type': 'application/json',
      'x-adp-control-generation': '1', ...(envelope ? { [ENVELOPE_HEADER]: envelope } : {}),
    } }, res => {
      let data = '';
      res.on('data', chunk => { data += chunk; });
      res.on('end', () => resolve({ status: res.statusCode!, body: JSON.parse(data) }));
    });
    req.on('error', reject);
    req.end(body);
  });
}

function signedEnvelope(body: string, action: string, commandId: string, privateKey: KeyObject) {
  const now = Date.now();
  const payload = Buffer.from(JSON.stringify({
    v: ENVELOPE_VERSION, iss: ENVELOPE_ISSUER, aud: ENVELOPE_AUDIENCE, alg: 'ed25519', kid: 'fixture',
    tenant_id: 'fixture', principal: 'operator', authority_kind: 'human_session', target_run_id: 'operations-fixture',
    target_generation: 1, action, command_id: commandId, body_digest: createHash('sha256').update(body).digest('hex'),
    iat: new Date(now).toISOString().replace(/\.\d{3}Z$/, 'Z'),
    nbf: new Date(now).toISOString().replace(/\.\d{3}Z$/, 'Z'),
    exp: new Date(now + 30_000).toISOString().replace(/\.\d{3}Z$/, 'Z'),
  }));
  const signature = sign(null, Buffer.concat([Buffer.from(`${ENVELOPE_VERSION}.`), payload]), privateKey);
  return `${ENVELOPE_VERSION}.${payload.toString('base64url')}.${signature.toString('base64url')}`;
}

afterEach(() => { (query as jest.Mock).mockReset(); jest.restoreAllMocks(); });

it('delivers signed steering through the actual operations entry point and closes its listener', async () => {
  const test = await fixture();
  const ready = deferred();
  const received = deferred<unknown>();
  const finish = deferred();
  const close = jest.fn();
  const authority = jest.spyOn(revalidation, 'revalidateQueuedCommand').mockResolvedValue({ allowed: true });
  (query as jest.Mock).mockImplementation(({ prompt }) => {
    async function* messages() {
      if (typeof prompt === 'string') {
        // The broken entry point takes this path: the SDK runs, but its
        // registered control port is unreachable.
        ready.resolve();
        await finish.promise;
        yield { type: 'result', subtype: 'success', result: 'No steering channel.' };
        return;
      }
      const input = prompt[Symbol.asyncIterator]();
      expect(JSON.stringify((await input.next()).value)).toContain('Assigned story: Verify the release');
      yield { type: 'assistant', message: { content: [] } };
      const next = Promise.race([input.next(), finish.promise.then(() => ({ done: true, value: undefined }))]);
      ready.resolve();
      received.resolve((await next).value);
      await finish.promise;
      yield { type: 'result', subtype: 'success', result: 'Received diagnostic context; verification remains pending.' };
    }
    return Object.assign(messages(), { close });
  });
  const running = main();
  try {
    await Promise.race([ready.promise, running.then(() => { throw new Error('Query ended before accepting input'); })]);
    expect((await request(test.port, '/agent/state', undefined, undefined, 'wrong')).status).toBe(401);
    expect((await request(test.port, '/agent/state')).body.capabilities.steer).toBe(true);
    const options = (query as jest.Mock).mock.calls[0][0].options;
    expect(options.tools).toEqual([]);
    expect(options.allowedTools.every((name: string) => name.startsWith('mcp__pipeline-actions__'))).toBe(true);
    expect(options.hooks.PreToolUse).toBeDefined();
    const commandId = randomUUID();
    const body = JSON.stringify({ command_id: commandId, instruction: 'Use the retained failure evidence.' });
    expect((await request(test.port, '/agent/steer', body)).status).not.toBe(202);
    const envelope = signedEnvelope(body, 'steer', commandId, test.keys.privateKey);
    expect((await request(test.port, '/agent/steer', body, envelope)).status).toBe(202);
    expect(JSON.stringify(await received.promise)).toContain('Use the retained failure evidence.');
    expect(authority).toHaveBeenCalled();
    finish.resolve();
    await running;
    expect(query).toHaveBeenCalledTimes(1);
    expect(close).toHaveBeenCalled();
    expect(JSON.parse(readFileSync(join(test.directory, 'report.json'), 'utf8')).report).toContain('Received diagnostic context');
    await expect(request(test.port, '/agent/state')).rejects.toThrow();
  } finally {
    finish.resolve();
    await running.catch(() => {});
    test.restore();
  }
}, 15000);

it('closes a failed controlled query without starting an extra attempt', async () => {
  const test = await fixture();
  (query as jest.Mock).mockImplementation(() => Object.assign((async function* () {
    yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Reading deployment evidence.' }] } };
    throw new Error('HTTP 503');
  })(), { close: jest.fn() }));
  try {
    await expect(main()).rejects.toThrow('Operations story did not complete');
    expect(query).toHaveBeenCalledTimes(1);
    expect(JSON.parse(readFileSync(join(test.directory, 'report.json'), 'utf8')).report).toContain('Reading deployment evidence.');
    await expect(request(test.port, '/agent/state')).rejects.toThrow();
  } finally { test.restore(); }
});

it('records a signed abort as cancellation and never starts another SDK attempt', async () => {
  const test = await fixture();
  const ready = deferred();
  const finish = deferred();
  jest.spyOn(revalidation, 'revalidateQueuedCommand').mockResolvedValue({ allowed: true });
  (query as jest.Mock).mockImplementation(({ prompt }) => Object.assign((async function* () {
    await prompt[Symbol.asyncIterator]().next();
    yield { type: 'assistant', message: { content: [{ type: 'text', text: 'Waiting for deployment.' }] } };
    ready.resolve();
    await finish.promise;
  })(), { close: () => finish.resolve(), interrupt: async () => finish.resolve() }));
  const running = main();
  const outcome = running.then(() => null, error => error);
  try {
    await Promise.race([ready.promise, running.then(() => { throw new Error('Query ended before abort'); })]);
    const commandId = randomUUID();
    const body = JSON.stringify({ command_id: commandId, reason: 'Stop the fixture.' });
    const envelope = signedEnvelope(body, 'abort', commandId, test.keys.privateKey);
    expect([200, 202]).toContain((await request(test.port, '/agent/abort', body, envelope)).status);
    expect(await outcome).toBeInstanceOf(Error);
    expect(query).toHaveBeenCalledTimes(1);
    const { report } = JSON.parse(readFileSync(join(test.directory, 'report.json'), 'utf8'));
    expect(report).toContain('error_cancelled');
    expect(report).toContain('control_cancelled');
    await expect(request(test.port, '/agent/state')).rejects.toThrow();
  } finally {
    finish.resolve();
    await outcome;
    test.restore();
  }
}, 10000);
