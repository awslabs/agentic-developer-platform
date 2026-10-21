import { ChatDataClient, ChatDataError } from './gateway/chat-data-client';
import { startCrewModelAdapter } from './crew-model-adapter';
import { HOST_MODEL_REQUEST_LIMITS } from './gateway/chat-model-contract';
import { connect } from 'node:net';

const model = 'gateway-selected-model';
const request = {
  model, max_tokens: 512, stream: true, system: [{ type: 'text', text: 'Assist the user' }],
  messages: [{ role: 'user', content: [{ type: 'text', text: 'create a file' }] }],
  tools: [{ name: 'Write', description: 'Write a file', input_schema: { type: 'object', properties: {} } }],
};

describe('loopback Messages adapter', () => {
  const invokeModel = jest.fn();
  let adapter: Awaited<ReturnType<typeof startCrewModelAdapter>>;
  beforeEach(async () => {
    invokeModel.mockReset().mockResolvedValue({ modelId: model, stopReason: 'tool_use',
      content: [{ type: 'text', text: 'I will write it.' },
        { type: 'tool_use', id: 'tool_1', name: 'Write', input: { file_path: '/tmp/workspace/a.txt', content: 'hello' } }],
      usage: { input_tokens: 12, output_tokens: 9 } });
    adapter = await startCrewModelAdapter({ invokeModel } as unknown as ChatDataClient, model);
  });
  afterEach(async () => adapter.close());

  async function post(body: unknown, secret = adapter.secret) {
    return fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': secret,
    }, body: JSON.stringify(body) });
  }

  it('streams SDK text and tool blocks from a gateway receipt in order', async () => {
    const response = await post(request);
    expect(response.status).toBe(200);
    const frames = (await response.text()).trim().split('\n\n').map(frame => JSON.parse(frame.split('\ndata: ')[1]));
    expect(frames.map(frame => frame.type)).toEqual([
      'message_start', 'content_block_start', 'content_block_delta', 'content_block_stop',
      'content_block_start', 'content_block_delta', 'content_block_stop', 'message_delta', 'message_stop',
    ]);
    expect(frames[5].delta).toEqual({ type: 'input_json_delta', partial_json: JSON.stringify({
      file_path: '/tmp/workspace/a.txt', content: 'hello',
    }) });
    expect(invokeModel).toHaveBeenCalledWith(expect.stringMatching(/^sdk_[a-f0-9]+$/), {
      max_tokens: 512, system: 'Assist the user', messages: request.messages, tools: request.tools,
    }, undefined, true);
  });

  it('rejects unauthorized, wrong-model, oversized, and unsupported requests before invocation', async () => {
    expect((await post(request, 'wrong')).status).toBe(401);
    expect((await post({ ...request, model: 'other' })).status).toBe(400);
    expect((await post({ ...request, metadata: { operator_id: 'forged' } })).status).toBe(400);
    expect((await post({ ...request, messages: [{ role: 'user', content: 'x'.repeat(70_000) }] })).status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it('accepts structured-output output_config and unknown top-level keys without forwarding them (#8223 cause 42)', async () => {
    // Observed from Claude Code 2.1.296 helper requests: anthropic-beta structured-outputs-2025-12-15 with
    // output_config.format next to effort; the strict schema answered 400 output_config:unrecognized_keys.
    const response = await post({ ...request, stream: false, thinking: { type: 'disabled' },
      output_config: { effort: 'high', format: { type: 'json_schema', schema: {} } },
      some_future_key: { nested: true }, another_flag: 1 });
    expect(response.status).toBe(200);
    expect(invokeModel).toHaveBeenCalledTimes(1);
    expect(invokeModel.mock.calls[0][1]).toEqual({
      max_tokens: 512, system: 'Assist the user', messages: request.messages, tools: request.tools,
    });
  });

  it('serves three concurrent connections instead of resetting the third (#8223 cause 41)', async () => {
    // One slow /v1/messages in flight, one idle keep-alive socket, and a GET /tools from the MCP shim.
    let release!: () => void;
    invokeModel.mockImplementationOnce(() => new Promise(resolve => { release = () => resolve({ modelId: model,
      stopReason: 'end_turn', content: [{ type: 'text', text: 'late' }], usage: { input_tokens: 1, output_tokens: 1 } }); }));
    const requestTools = jest.fn().mockResolvedValue({ status: 200, body: { tools: [{ name: 'websearch___search' }] } });
    const client = { invokeModel, requestTools } as unknown as ChatDataClient;
    const busy = await startCrewModelAdapter(client, model);
    const { port } = new URL(busy.baseUrl);
    const idle = connect({ host: '127.0.0.1', port: Number(port) });
    try {
      await new Promise<void>((resolve, reject) => { idle.once('connect', resolve); idle.once('error', reject); });
      const slow = fetch(`${busy.baseUrl}/v1/messages`, { method: 'POST', headers: {
        'content-type': 'application/json', 'x-api-key': busy.secret }, body: JSON.stringify({ ...request, stream: false }) });
      await new Promise(resolve => setTimeout(resolve, 50));
      const tools = await fetch(`${busy.baseUrl}/tools`, { headers: { 'x-api-key': busy.secret } });
      expect(tools.status).toBe(200);
      expect(await tools.json()).toEqual({ tools: [{ name: 'websearch___search' }] });
      expect(requestTools).toHaveBeenCalledWith('GET', '/tools', undefined);
      release();
      expect((await slow).status).toBe(200);
    } finally {
      idle.destroy();
      await busy.close();
    }
  });

  it('returns a non-streaming response with confirmed usage', async () => {
    const response = await post({ ...request, stream: false });
    expect(await response.json()).toMatchObject({ model, stop_reason: 'tool_use',
      usage: { input_tokens: 12, output_tokens: 9 } });
  });

  it('retains gateway rejection without suggesting a direct model retry', async () => {
    invokeModel.mockRejectedValueOnce(new ChatDataError('denied'));
    const response = await post(request);
    expect(response.status).toBe(403);
    expect(adapter.gatewayError).toMatchObject({ code: 'denied' });
  });

  it('normalizes validated cache hints on user, assistant, tool-use, tool-result, and tool-definition blocks', async () => {
    const cache = { cache_control: { type: 'ephemeral', ttl: '1h' } };
    const messages = [
      { role: 'user', content: [{ type: 'text', text: 'Create a file' }] },
      { role: 'assistant', content: [{ type: 'text', text: 'Writing it' },
        { type: 'tool_use', id: 'tool_1', name: 'Write', input: { content: 'hello', cache_control: 'tool input, not a hint' } }] },
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: 'Wrote file' }] },
    ];
    const response = await post({ ...request, stream: false,
      messages: messages.map(message => ({ ...message, content: message.content.map(block => ({ ...block, ...cache })) })),
      tools: request.tools.map(tool => ({ ...tool, ...cache })), thinking: { type: 'disabled' },
    });
    expect(response.status).toBe(200);
    expect(invokeModel.mock.calls[0][1]).toEqual({
      messages, tools: request.tools, max_tokens: 512, system: 'Assist the user',
    });
  });

  it.each([
    { type: 'persistent' }, { type: 'ephemeral', ttl: 'forever' }, { type: 'ephemeral', identity: 'forged' },
  ])('rejects unsupported cache hints before gateway invocation: %j', async cache => {
    const response = await post({ ...request, messages: [{ role: 'user',
      content: [{ type: 'text', text: 'Hello', cache_control: cache }] }] });
    expect(response.status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it.each([{ type: 'adaptive' }, { type: 'adaptive', display: 'updates' }, { type: 'enabled', budget_tokens: 4096 }])(
    'accepts thinking settings and never forwards them (#8223 cause 44): %j', async thinking => {
      // The gateway does not execute extended thinking, but Claude Code 2.1.296 asks for adaptive
      // thinking on every turn; refusing it meant no Dev Box turn could ever start. The setting is
      // dropped and the turn runs without thinking blocks.
      expect((await post({ ...request, thinking })).status).toBe(200);
      expect(invokeModel).toHaveBeenCalledTimes(1);
      expect(invokeModel.mock.calls[0][1]).not.toHaveProperty('thinking');
    },
  );

  it.each([
    { role: 'user', content: [{ type: 'text', text: 'x'.repeat(32_001), cache_control: { type: 'ephemeral' } }] },
    { role: 'user', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {}, cache_control: { type: 'ephemeral' } }] },
    { role: 'user', content: [{ type: 'text', text: 'Hello', identity: 'forged', cache_control: { type: 'ephemeral' } }] },
  ])('keeps gateway content limits and roles strict after cache normalization %#', async message => {
    expect((await post({ ...request, messages: [message] })).status).toBe(400);
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it('normalizes SDK reminders and tool results without forwarding client identity or raising gateway limits', async () => {
    const response = await post({ ...request, stream: false, max_tokens: 32_000,
      system: [{ type: 'text', text: 'Assist the user', cache_control: { type: 'ephemeral' } }],
      messages: [request.messages[0], { role: 'system', content: [{ type: 'text', text: 'Tool reminder',
        cache_control: { type: 'ephemeral' } }] },
      { role: 'assistant', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {} }] },
      { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: [{ type: 'text', text: 'Wrote file' }] }] }],
      metadata: { user_id: 'untrusted-sdk-user' }, thinking: { type: 'disabled' },
      context_management: { edits: [{ type: 'clear_thinking_20251015', keep: 'all' }] },
      output_config: { effort: 'high' },
    });
    expect(response.status).toBe(200);
    expect(invokeModel).toHaveBeenCalledWith(expect.any(String), expect.objectContaining({
      max_tokens: 10_000, system: 'Assist the user\nTool reminder',
      messages: [request.messages[0],
        { role: 'assistant', content: [{ type: 'tool_use', id: 'tool_1', name: 'Write', input: {} }] },
        { role: 'user', content: [{ type: 'tool_result', tool_use_id: 'tool_1', content: 'Wrote file' }] }],
    }), undefined, true);
    expect(JSON.stringify(invokeModel.mock.calls[0][1])).not.toContain('untrusted-sdk-user');
  });
});

describe('Crew run binding through the local Messages proxy', () => {
  const runBindingId = '00000000-0000-4000-8000-000000000001';

  test.each([runBindingId, undefined])('only forwards a gateway model call with an admitted run binding: %s', async boundRun => {
    const { createHash } = await import('node:crypto');
    const { canonicalJson } = await import('../invocability-probe/canonical-json');
    const seen: { path: string; runId?: string }[] = [];
    const realFetch = globalThis.fetch;
    jest.spyOn(globalThis, 'fetch').mockImplementation(async (input, options) => {
      const url = String(input);
      if (url.startsWith('http://127.0.0.1:')) return realFetch(input, options);
      const path = new URL(url).pathname;
      const header = (options?.headers as Record<string, string>)?.['x-agent-runid'];
      seen.push({ path, ...(header ? { runId: header } : {}) });
      const json = (value: unknown) => new Response(JSON.stringify(value), {
        headers: { 'content-type': 'application/json' },
      });
      if (path === '/v1/chat/data/bootstrap') return json({ capability: 'synthetic.capability',
        run_id: 'run-a', session_id: 'session-a', lease_generation: 1, attempt: 1,
        expires_at: Math.floor(Date.now() / 1000) + 120, session_mode: 'persistent' });
      if (path !== '/v1/chat/model/invoke' || header !== runBindingId) {
        return new Response(JSON.stringify({ error: 'missing admitted run binding' }), { status: 403,
          headers: { 'content-type': 'application/json' } });
      }
      const body = JSON.parse(options!.body as string);
      expect(JSON.stringify(body.request)).not.toContain('forged-operator');
      return json({ run_id: body.run_id, session_id: body.session_id,
        operation_id: body.operation_id, lease_generation: 1,
        request_digest: createHash('sha256').update(canonicalJson(body.request)).digest('hex'),
        model_id: model, status: 'confirmed', handoff: 'confirmed', reservation_status: 'settled',
        automatic_replay_permitted: false, content: [{ type: 'text', text: 'KIROCREW-ADP-OK' }],
        stop_reason: 'end_turn', usage: { input_tokens: 5, output_tokens: 3, estimated_usd: '0.001' } });
    });
    const client = new ChatDataClient({ baseUrl: 'https://gateway.example.test',
      workloadToken: async () => 'sandbox.workload.token', ...(boundRun ? { crewRunId: boundRun } : {}) });
    let adapter: Awaited<ReturnType<typeof startCrewModelAdapter>> | undefined;
    try {
      await client.sessionScope();
      adapter = await startCrewModelAdapter(client.withSignal(new AbortController().signal), model);
      const response = await realFetch(adapter.baseUrl + '/v1/messages', { method: 'POST', headers: {
        'content-type': 'application/json', 'x-api-key': adapter.secret,
      }, body: JSON.stringify({ model, max_tokens: 16, metadata: { user_id: 'forged-operator' },
        messages: [{ role: 'user', content: 'Reply with exactly: KIROCREW-ADP-OK' }] }) });
      if (boundRun) {
        expect(response.status).toBe(200);
        expect(((await response.json()) as { content: unknown }).content).toEqual([{ type: 'text', text: 'KIROCREW-ADP-OK' }]);
        expect(seen).toEqual([{ path: '/v1/chat/data/bootstrap' },
          { path: '/v1/chat/model/invoke', runId: runBindingId }]);
      } else {
        expect(response.status).toBe(403);
        expect(seen).toEqual([{ path: '/v1/chat/data/bootstrap' }]);
      }
    } finally {
      await adapter?.close();
      jest.restoreAllMocks();
    }
  });
});

describe('Dev Box host envelope (#8223 cause 36)', () => {
  // Claude Code's first request (system prompt + tool schemas) is well over 64 KiB and a session runs to
  // hundreds of messages; the chat sandbox's envelope refused it with "Messages request exceeds 65536 bytes".
  const invokeModel = jest.fn();
  let adapter: Awaited<ReturnType<typeof startCrewModelAdapter>>;
  beforeEach(async () => {
    invokeModel.mockReset().mockResolvedValue({ modelId: model, stopReason: 'end_turn',
      content: [{ type: 'text', text: 'done' }], usage: { input_tokens: 1, output_tokens: 1 } });
    adapter = await startCrewModelAdapter({ invokeModel } as unknown as ChatDataClient, model, undefined, true,
      HOST_MODEL_REQUEST_LIMITS);
  });
  afterEach(async () => adapter.close());

  async function post(body: unknown) {
    return fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': adapter.secret,
    }, body: JSON.stringify(body) });
  }

  it('accepts a 1 MiB request with a long conversation and clamps max_tokens to the host ceiling', async () => {
    const messages = Array.from({ length: 400 }, (_, i) => i % 2 === 0
      ? { role: 'user', content: `turn ${i} ` + 'x'.repeat(5_000) }
      : { role: 'assistant', content: [{ type: 'text', text: `reply ${i}` }] });
    const payload = { ...request, stream: false, max_tokens: 64_000, system: 's'.repeat(100_000), messages };
    expect(Buffer.byteLength(JSON.stringify(payload))).toBeGreaterThan(1_048_576);
    const response = await post(payload);
    expect(response.status).toBe(200);
    expect(invokeModel).toHaveBeenCalledTimes(1);
    expect(invokeModel.mock.calls[0][1]).toMatchObject({ max_tokens: HOST_MODEL_REQUEST_LIMITS.maxTokens });
    expect(invokeModel.mock.calls[0][1].messages).toHaveLength(400);
  });

  it('accepts the request shape Claude Code 2.1.296 sends on a Dev Box turn (#8223 cause 44)', async () => {
    // Captured on dev 2026-10-21: adaptive thinking with a display hint, context management, a JSON
    // user_id in metadata, cached system blocks, and more tool definitions than the 128 the host
    // envelope first allowed (built-ins plus every MCP tool the host exposes). The adapter drops the
    // thinking and output configuration and forwards the rest.
    const tools = Array.from({ length: 300 }, (_, i) => ({
      name: `mcp__adp-tools__server___tool_${i}`, description: `tool ${i}`,
      input_schema: { type: 'object', properties: { a: { type: 'string' } }, required: ['a'], additionalProperties: false },
    }));
    const response = await post({
      ...request, max_tokens: 64_000,
      metadata: { user_id: JSON.stringify({ device_id: 'd'.repeat(64), account_uuid: '', session_id: 'session' }) },
      thinking: { type: 'adaptive', display: 'updates' },
      context_management: { edits: [{ type: 'clear_thinking_20251015', keep: 'all' }] },
      output_config: { effort: 'high' },
      system: [{ type: 'text', text: 's1' }, { type: 'text', text: 's2', cache_control: { type: 'ephemeral', ttl: '1h' } }],
      messages: [{ role: 'user', content: [{ type: 'text', text: 'Reply with the single word pong.', cache_control: { type: 'ephemeral' } }] }],
      tools,
    });
    expect(response.status).toBe(200);
    expect(invokeModel).toHaveBeenCalledTimes(1);
    const forwarded = invokeModel.mock.calls[0][1];
    expect(forwarded.tools).toHaveLength(300);
    expect(forwarded).not.toHaveProperty('thinking');
    expect(forwarded).not.toHaveProperty('output_config');
    expect(forwarded).not.toHaveProperty('context_management');
    expect(forwarded.system).toBe('s1\ns2');
  });

  it('still refuses a request above the 8 MiB host cap with the SDK error shape, before invocation', async () => {
    const response = await post({ ...request, messages: [{ role: 'user', content: 'x'.repeat(HOST_MODEL_REQUEST_LIMITS.bodyBytes) }] });
    expect(response.status).toBe(400);
    expect(await response.json()).toEqual({ type: 'error', error: { type: 'invalid_request_error',
      message: `Messages request exceeds ${HOST_MODEL_REQUEST_LIMITS.bodyBytes} bytes` } });
    expect(invokeModel).not.toHaveBeenCalled();
  });

  it('keeps the chat sandbox on its 64 KiB envelope', async () => {
    const sandbox = await startCrewModelAdapter({ invokeModel } as unknown as ChatDataClient, model);
    try {
      const response = await fetch(`${sandbox.baseUrl}/v1/messages`, { method: 'POST', headers: {
        'content-type': 'application/json', 'x-api-key': sandbox.secret,
      }, body: JSON.stringify({ ...request, messages: [{ role: 'user', content: 'x'.repeat(70_000) }] }) });
      expect(response.status).toBe(400);
      expect(await response.json()).toMatchObject({ error: { message: 'Messages request exceeds 65536 bytes' } });
    } finally { await sandbox.close(); }
    expect(invokeModel).not.toHaveBeenCalled();
  });
});
