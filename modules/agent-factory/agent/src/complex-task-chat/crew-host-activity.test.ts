import { startCrewModelAdapter } from './crew-model-adapter';
import { crewHostModelClient } from './crew-host-model-client';
import { reportCrewHostActivity } from './crew-host-model-route';

const runId = '11111111-2222-4333-8444-555555555555';
function fixture() {
  const send = jest.fn<ReturnType<typeof fetch>, Parameters<typeof fetch>>(async () => new Response(null, { status: 204 }));
  return { gatewayUrl: 'https://exampleapi.execute-api.us-east-1.amazonaws.com/dev', region: 'us-east-1',
    modelId: 'example.model', runId, currentRun: () => runId,
    credentials: async () => ({ accessKeyId: 'TEST', secretAccessKey: 'synthetic-secret', sessionToken: 'synthetic-session' }),
    modelToken: async () => 'payload.signature', send };
}

test('work outside model calls uses current instance, run and model-token proof', async () => {
  const route = fixture();
  await reportCrewHostActivity(route, true);
  expect(route.send).toHaveBeenCalledTimes(2);
  expect(route.send.mock.calls[0][1]?.body).toBe('{}');
  const [url, request] = route.send.mock.calls[1];
  expect(url).toBe(route.gatewayUrl + '/agent/crew/model-token/refresh');
  expect(request?.body).toBe(JSON.stringify({ busy: true, consolidation_complete: false }));
  expect(request?.redirect).toBe('error');
  const headers = request?.headers as Record<string, string>;
  expect(headers['x-agent-runid']).toBe(runId);
  expect(headers['x-adp-crew-model-token']).toBe('payload.signature');
  expect(headers.authorization).toContain('x-agent-runid');
  expect(headers.authorization).toContain('x-adp-crew-model-token');
});

test('replaced run or invalid delivered token never sends activity', async () => {
  const route = fixture();
  await expect(reportCrewHostActivity({ ...route, currentRun: () => 'replaced' }, true)).rejects.toThrow();
  expect(route.send).not.toHaveBeenCalled();
  await expect(reportCrewHostActivity({ ...route, modelToken: async () => 'invalid' }, true)).rejects.toThrow();
  expect(route.send.mock.calls.map(call => call[1]?.body)).toEqual(['{}']);
});

test('gateway refusal is preserved without trying a different identity or grant', async () => {
  const route = fixture();
  route.send.mockResolvedValue(new Response(null, { status: 403 }));
  await expect(reportCrewHostActivity(route, true)).rejects.toMatchObject({ status: 403 });
  expect(route.send).toHaveBeenCalledTimes(1);
});

test('loopback activity requires its secret, bounded body and active host scope', async () => {
  const route = fixture();
  const adapter = await startCrewModelAdapter(crewHostModelClient(route), route.modelId);
  const request = (body: unknown, key = adapter.secret) => fetch(adapter.baseUrl + '/activity', {
    method: 'POST', headers: { 'x-api-key': key, 'content-type': 'application/json' }, body: JSON.stringify(body),
  });
  try {
    expect((await request({ busy: true }, 'wrong')).status).toBe(401);
    expect((await request({ busy: true, run_id: 'foreign' })).status).toBe(400);
    expect(route.send).not.toHaveBeenCalled();
    expect((await request({ busy: true })).status).toBe(204);
    expect((await request({ busy: false })).status).toBe(204);
    expect(route.send.mock.calls.filter(call => call[1]?.body !== '{}').map(call => call[1]?.body)).toEqual([
      JSON.stringify({ busy: true, consolidation_complete: false }), JSON.stringify({ busy: false, consolidation_complete: false }),
    ]);
    route.send.mockClear();
    expect((await fetch(adapter.baseUrl + '/api/hello', { method: 'HEAD', headers: { 'x-api-key': adapter.secret } })).status).toBe(204);
    expect(route.send).not.toHaveBeenCalled();
    adapter.suspend();
    expect((await request({ busy: true })).status).toBe(409);
    expect(route.send).not.toHaveBeenCalled();
  } finally { await adapter.close(); }
});
