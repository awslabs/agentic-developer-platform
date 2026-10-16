import { startCrewModelAdapter } from './crew-model-adapter';
import { crewHostModelClient } from './crew-host-model-client';

const runId = '11111111-2222-3333-4444-555555555555';
const modelId = 'us.anthropic.example-v1:0';
const credentials = async () => ({ accessKeyId: 'TESTACCESSKEY', secretAccessKey: 'synthetic-key', sessionToken: 'synthetic-session' });
const gatewayUrl = 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev';
const modelToken = async () => 'eyJ0ZXN0IjoidG9rZW4ifQ.signature';

it('relays a local Crew Messages request through the signed host model route', async () => {
  const send = jest.fn(async (url: string | URL | Request, init?: RequestInit) => {
    if (String(url).endsWith('/model-token/refresh')) return new Response(null, { status: 204 });
    expect(JSON.parse(String(init?.body))).toMatchObject({ anthropic_version: 'bedrock-2023-05-31',
      messages: [{ role: 'user', content: 'hello' }], max_tokens: 20 });
    expect(init?.headers).toMatchObject({ 'x-agent-runid': runId });
    return new Response(JSON.stringify({ content: [{ type: 'text', text: 'world' }], stop_reason: 'end_turn',
      usage: { input_tokens: 4, output_tokens: 1 } }), { status: 200 });
  });
  const adapter = await startCrewModelAdapter(crewHostModelClient({ gatewayUrl, region: 'us-east-1', modelId,
    runId, credentials, modelToken, currentRun: () => runId, send }), modelId);
  try {
    const response = await fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': adapter.secret },
    body: JSON.stringify({ model: modelId, messages: [{ role: 'user', content: 'hello' }], max_tokens: 20 }) });
    expect(response.status).toBe(200);
    expect(await response.json()).toMatchObject({ model: modelId, content: [{ type: 'text', text: 'world' }],
      usage: { input_tokens: 4, output_tokens: 1 } });
    expect(send).toHaveBeenCalledTimes(4);
  } finally { await adapter.close(); }
});

it('denies stale authority and produces no gateway call', async () => {
  const send = jest.fn(async () => new Response('{}'));
  const adapter = await startCrewModelAdapter(crewHostModelClient({ gatewayUrl, region: 'us-east-1', modelId,
    runId, credentials, modelToken, currentRun: () => 'retired', send }), modelId);
  try {
    const response = await fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': adapter.secret },
    body: JSON.stringify({ model: modelId, messages: [{ role: 'user', content: 'hello' }], max_tokens: 20 }) });
    expect(response.status).toBe(403);
    expect(send).not.toHaveBeenCalled();
  } finally { await adapter.close(); }
});

it('serves a buffered SDK stream but never invokes the forbidden gateway streaming route', async () => {
  const send = jest.fn(async (url: string | URL | Request) => String(url).endsWith('/model-token/refresh')
    ? new Response(null, { status: 204 }) : new Response(JSON.stringify({ content: [{ type: 'text', text: 'hello' }],
    stop_reason: 'end_turn', usage: { input_tokens: 4, output_tokens: 1 } })));
  const adapter = await startCrewModelAdapter(crewHostModelClient({ gatewayUrl, region: 'us-east-1', modelId,
    runId, credentials, modelToken, currentRun: () => runId, send }), modelId);
  try {
    const response = await fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': adapter.secret },
    body: JSON.stringify({ model: modelId, stream: true, messages: [{ role: 'user', content: 'hello' }], max_tokens: 20 }) });
    expect(response.status).toBe(200);
    const events = await response.text();
    expect(events).toContain('event: message_start');
    expect(events).toContain('event: message_stop');
    expect(events).toContain('hello');
    expect(send.mock.calls[2][0]).toBe(`${gatewayUrl}/agent/model/us.anthropic.example-v1%3A0/invoke`);
    expect(send).toHaveBeenCalledTimes(4);
  } finally { await adapter.close(); }
});

it('returns a refusal without a fallback or second invocation after gateway denial', async () => {
  const send = jest.fn(async () => new Response(null, { status: 403 }));
  const adapter = await startCrewModelAdapter(crewHostModelClient({ gatewayUrl, region: 'us-east-1', modelId,
    runId, credentials, modelToken, currentRun: () => runId, send }), modelId);
  try {
    const response = await fetch(`${adapter.baseUrl}/v1/messages`, { method: 'POST', headers: {
      'content-type': 'application/json', 'x-api-key': adapter.secret },
    body: JSON.stringify({ model: modelId, messages: [{ role: 'user', content: 'hello' }], max_tokens: 20 }) });
    expect(response.status).toBe(403);
    expect(await response.text()).not.toContain('hello');
    expect(send).toHaveBeenCalledTimes(1);
  } finally { await adapter.close(); }
});
