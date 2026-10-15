import { invokeCrewHostModel } from './crew-host-model-route';

const runId = '11111111-2222-3333-4444-555555555555';
const gatewayUrl = 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev';
const body = { anthropic_version: 'bedrock-2023-05-31', max_tokens: 10, messages: [{ role: 'user', content: 'hello' }] };
const credentials = async () => ({ accessKeyId: 'TESTACCESSKEY', secretAccessKey: 'synthetic-key', sessionToken: 'synthetic-session' });

describe('signed Crew host model forwarding', () => {
  const send = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>();
  beforeEach(() => send.mockReset().mockResolvedValue(new Response(JSON.stringify({ content: [] }), { status: 200 })));

  const options = (currentRun: () => string = () => runId) => ({
    gatewayUrl, region: 'us-east-1', modelId: 'us.anthropic.example-v1:0', runId, currentRun, credentials, send,
  });

  it('signs the approved nonstreaming model path and current run with instance credentials', async () => {
    expect(await invokeCrewHostModel(options(), body)).toEqual({ content: [] });
    expect(send).toHaveBeenCalledTimes(1);
    const [url, init] = send.mock.calls[0];
    expect(url).toBe(`${gatewayUrl}/agent/model/us.anthropic.example-v1%3A0/invoke`);
    expect(init?.body).toBe(JSON.stringify(body));
    const headers = init?.headers as Record<string, string>;
    expect(headers['x-agent-runid']).toBe(runId);
    expect(headers.authorization).toContain('Credential=TESTACCESSKEY/');
    expect(headers.authorization).toContain('x-agent-runid');
    expect(headers['x-amz-security-token']).toBe('synthetic-session');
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
      return new Response(JSON.stringify({ content: [] }), { status: 200 });
    });
    await expect(invokeCrewHostModel(options(() => current), body)).rejects.toThrow('fenced');
    expect(send).toHaveBeenCalledTimes(1);
  });
});
