import { CrewHostModelRouteError, TOOLS_REQUEST_MAX_BYTES, invokeCrewHostModel, invokeCrewHostTools } from './crew-host-model-route';

const runId = '11111111-2222-3333-4444-555555555555';
const gatewayUrl = 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev';
const body = { anthropic_version: 'bedrock-2023-05-31', max_tokens: 10, messages: [{ role: 'user', content: 'hello' }] };
const credentials = async () => ({ accessKeyId: 'TESTACCESSKEY', secretAccessKey: 'synthetic-key', sessionToken: 'synthetic-session' });

describe('signed Crew host model forwarding', () => {
  const send = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>();
  beforeEach(() => send.mockReset().mockImplementation(async url => String(url).includes('/model-token/refresh')
    ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ content: [] }), { status: 200 })));

  const options = (currentRun: () => string = () => runId) => ({
    gatewayUrl, region: 'us-east-1', modelId: 'us.anthropic.example-v1:0', runId, currentRun, credentials, modelToken: async () => 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', send,
  });

  it('signs the approved nonstreaming model path and current run with instance credentials', async () => {
    expect(await invokeCrewHostModel(options(), body)).toEqual({ content: [] });
    expect(send).toHaveBeenCalledTimes(4);
    expect(send.mock.calls[0][0]).toBe(`${gatewayUrl}/agent/crew/model-token/refresh`);
    expect((send.mock.calls[0][1]?.headers as Record<string, string>).authorization).toContain('Credential=TESTACCESSKEY/');
    const started = send.mock.calls[1][1];
    expect(started?.body).toBe(JSON.stringify({ busy: true, consolidation_complete: false }));
    expect((started?.headers as Record<string, string>)['x-adp-crew-model-token']).toBe('eyJ0ZXN0IjoidG9rZW4ifQ.signature');
    expect(send.mock.calls[3][1]?.body).toBe(JSON.stringify({ busy: false, consolidation_complete: false }));
    const [url, init] = send.mock.calls[2];
    expect(url).toBe(`${gatewayUrl}/agent/model/us.anthropic.example-v1%3A0/invoke`);
    expect(init?.body).toBe(JSON.stringify(body));
    const headers = init?.headers as Record<string, string>;
    expect(headers['x-agent-runid']).toBe(runId);
    expect(headers['x-adp-crew-model-token']).toBe('eyJ0ZXN0IjoidG9rZW4ifQ.signature');
    expect(headers.authorization).toContain('Credential=TESTACCESSKEY/');
    expect(headers.authorization).toContain('x-agent-runid');
    expect(headers['x-amz-security-token']).toBe('synthetic-session');
  });

  it('renews a token-backed busy heartbeat during a long model call', async () => {
    jest.useFakeTimers();
    try {
      let finish!: (value: Response) => void;
      send.mockImplementation(async url => String(url).includes('/model-token/refresh')
        ? new Response(null, { status: 204 }) : new Promise<Response>(resolve => { finish = resolve; }));
      const ongoing = invokeCrewHostModel(options(), body);
      await jest.advanceTimersByTimeAsync(0);
      expect(send).toHaveBeenCalledTimes(3);
      await jest.advanceTimersByTimeAsync(30_000);
      expect(send).toHaveBeenCalledTimes(5);
      expect(send.mock.calls[4][1]?.body).toBe(JSON.stringify({ busy: true, consolidation_complete: false }));
      finish(new Response(JSON.stringify({ content: [] }), { status: 200 }));
      expect(await ongoing).toEqual({ content: [] });
      expect(send.mock.calls[5][1]?.body).toBe(JSON.stringify({ busy: false, consolidation_complete: false }));
    } finally { jest.useRealTimers(); }
  });

  it('aborts the model call when a renewal is refused without reporting idle', async () => {
    jest.useFakeTimers();
    try {
      send.mockImplementation(async (url, init) => {
        if (String(url).includes('/model-token/refresh')) return new Response(null, {
          status: init?.body === JSON.stringify({ busy: true, consolidation_complete: false }) && send.mock.calls.length > 3 ? 403 : 204,
        });
        return new Promise<Response>((_resolve, reject) => {
          init?.signal?.addEventListener('abort', () => reject(new Error('model call aborted')));
        });
      });
      const ongoing = invokeCrewHostModel(options(), body);
      const refusal = expect(ongoing).rejects.toThrow('refused (403)');
      await jest.advanceTimersByTimeAsync(0);
      expect(send).toHaveBeenCalledTimes(3);
      await jest.advanceTimersByTimeAsync(30_000);
      await refusal;
      expect(send).toHaveBeenCalledTimes(5);
      await jest.advanceTimersByTimeAsync(30_000);
      expect(send).toHaveBeenCalledTimes(5);
    } finally { jest.useRealTimers(); }
  });

  it.each([
    ['foreign endpoint', { gatewayUrl: 'https://elsewhere.example/dev' }],
    ['path injection', { modelId: '../other' }],
    ['missing stage', { gatewayUrl: 'https://exampleapi.execute-api.us-east-1.amazonaws.com/' }],
    ['wrong region', { region: 'us-west-2' }],
  ])('rejects %s before transport', async (_name, change) => {
    await expect(invokeCrewHostModel({ ...options(), ...change }, body)).rejects.toThrow('unavailable');
    expect(send).not.toHaveBeenCalled();
  });

  it('refuses revoked run and missing temporary credentials before transport', async () => {
    await expect(invokeCrewHostModel(options(() => 'revoked'), body)).rejects.toThrow('unavailable');
    await expect(invokeCrewHostModel({ ...options(), credentials: async () => ({ accessKeyId: 'id', secretAccessKey: 'key' }) }, body))
      .rejects.toThrow('unavailable');
    expect(send).not.toHaveBeenCalled();
  });

  it('does not retry a denied call or return a result after the local receipt changes', async () => {
    send.mockResolvedValueOnce(new Response(null, { status: 403 }));
    await expect(invokeCrewHostModel(options(), body)).rejects.toThrow('refused (403)');
    expect(send).toHaveBeenCalledTimes(1);
    let current = runId;
    send.mockReset().mockImplementation(async () => {
      current = 'revoked';
      return new Response(null, { status: 204 });
    });
    await expect(invokeCrewHostModel(options(() => current), body)).rejects.toThrow('fenced');
    expect(send).toHaveBeenCalledTimes(1);
  });
});

describe('signed Crew host tools relay (#8380)', () => {
  const send = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>();
  const options = (currentRun: () => string = () => runId) => ({
    gatewayUrl, region: 'us-east-1', modelId: 'us.anthropic.example-v1:0', runId, currentRun, credentials,
    modelToken: async () => 'eyJ0ZXN0IjoidG9rZW4ifQ.signature', send,
  });
  beforeEach(() => send.mockReset().mockImplementation(async url => String(url).includes('/model-token/refresh')
    ? new Response(null, { status: 204 })
    : new Response(JSON.stringify({ status: 200, body: { tools: [{ name: 'websearch___search' }] } }), { status: 200 })));

  it('refreshes the token, then signs the relay with the run and token for the shim request', async () => {
    const reply = await invokeCrewHostTools(options(), 'POST', '/tools/call', { tool: 'websearch___search', arguments: { query: 'x' } });
    expect(reply).toEqual({ status: 200, body: { tools: [{ name: 'websearch___search' }] } });
    expect(send).toHaveBeenCalledTimes(2);
    expect(send.mock.calls[0][0]).toBe(`${gatewayUrl}/agent/crew/model-token/refresh`);
    const [url, init] = send.mock.calls[1];
    expect(url).toBe(`${gatewayUrl}/agent/crew/tools`);
    expect(JSON.parse(String(init?.body))).toEqual({ method: 'POST', path: '/tools/call', body: { tool: 'websearch___search', arguments: { query: 'x' } } });
    const headers = init?.headers as Record<string, string>;
    expect(headers['x-agent-runid']).toBe(runId);
    expect(headers['x-adp-crew-model-token']).toBe('eyJ0ZXN0IjoidG9rZW4ifQ.signature');
    expect(headers.authorization).toContain('Credential=TESTACCESSKEY/');
    expect(headers.authorization).toContain('x-adp-crew-model-token');
    expect(headers['x-amz-security-token']).toBe('synthetic-session');
  });

  it('relays a tool call close to 1 MiB and refuses one above it before signing (#8223 cause 36)', async () => {
    expect(TOOLS_REQUEST_MAX_BYTES).toBe(1_048_576);
    const large = { tool: 'code_interpreter___file', arguments: { content: 'x'.repeat(TOOLS_REQUEST_MAX_BYTES - 4_096) } };
    const reply = await invokeCrewHostTools(options(), 'POST', '/tools/call', large);
    expect(reply.status).toBe(200);
    expect(send.mock.calls[1][0]).toBe(`${gatewayUrl}/agent/crew/tools`);
    send.mockClear();
    const tooLarge = { tool: 'code_interpreter___file', arguments: { content: 'x'.repeat(TOOLS_REQUEST_MAX_BYTES) } };
    await expect(invokeCrewHostTools(options(), 'POST', '/tools/call', tooLarge)).rejects.toThrow('Crew tools request too large');
    expect(send.mock.calls.map(call => String(call[0]))).not.toContain(`${gatewayUrl}/agent/crew/tools`);
  });

  it('never signs a request outside the tools routes or for a fenced run', async () => {
    await expect(invokeCrewHostTools(options(), 'GET', '/internal/tools')).rejects.toThrow('Crew tools route unavailable');
    await expect(invokeCrewHostTools(options(), 'GET', '/tools', { unexpected: true })).rejects.toThrow('Crew tools route unavailable');
    await expect(invokeCrewHostTools(options(() => 'retired'), 'GET', '/tools')).rejects.toThrow('unavailable');
    expect(send).not.toHaveBeenCalled();
  });

  it('surfaces a gateway refusal of the host as a route error and an odd reply as invalid', async () => {
    send.mockImplementation(async url => String(url).includes('/model-token/refresh')
      ? new Response(null, { status: 204 }) : new Response('{"error":"crew_model_credential_denied"}', { status: 403 }));
    await expect(invokeCrewHostTools(options(), 'GET', '/tools')).rejects.toBeInstanceOf(CrewHostModelRouteError);
    send.mockImplementation(async () => new Response(null, { status: 409 }));
    await expect(invokeCrewHostTools(options(), 'GET', '/tools')).rejects.toMatchObject({ status: 409 });
    send.mockImplementation(async url => String(url).includes('/model-token/refresh')
      ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ tools: [] }), { status: 200 }));
    await expect(invokeCrewHostTools(options(), 'GET', '/tools')).rejects.toThrow();
  });
});
