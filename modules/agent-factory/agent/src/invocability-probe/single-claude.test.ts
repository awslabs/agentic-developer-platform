jest.mock('../utils/resilientQuery', () => ({ resilientQuery: jest.fn() }));
jest.mock('../harnesses/claude-control', () => ({ CLAUDE_ADAPTER_ID: 'claude', CLAUDE_SDK_VERSION: '0.3.283' }));
jest.mock('./capture-proxy', () => ({ startCaptureProxy: jest.fn() }));

import { resilientQuery } from '../utils/resilientQuery';
import { startCaptureProxy } from './capture-proxy';
import { assertProbeSelection } from './index';
import { expectedRequestShape, runOneProbe } from './runner';

const model = 'global.anthropic.claude-sonnet-5';
const digest = expectedRequestShape(model);
const capture = { path: `/model/${model}/invoke-with-response-stream`, requestShapeSha256: digest,
  providerRequestId: 'provider-1', providerStatus: 200, providerErrorCode: null, forwarded: true };

function gateway() {
  return {
    claim: jest.fn().mockResolvedValue({ claimed: true, slot_id: 'slot-1', lease_token: 'x'.repeat(32), model_id: model,
      compatibility_class: 'claude-agent-sdk', harness_contract_revision: '0.3.283', expected_request_shape_sha256: digest,
      max_budget_usd: '0.30', timeout_seconds: 10, lease_expires_at: new Date(Date.now() + 60_000).toISOString() }),
    start: jest.fn().mockResolvedValue({ slot_id: 'slot-1', model_id: model, account_id: '111111111111', region: 'us-east-1',
      access_key_id: 'test', secret_access_key: 'test', session_token: 'test', credentials_expires_at: new Date(Date.now() + 60_000).toISOString() }),
    complete: jest.fn().mockResolvedValue({ slot_id: 'slot-1', status: 'completed', evidence_recorded: true }),
  };
}

beforeEach(() => {
  jest.resetAllMocks();
  (startCaptureProxy as jest.Mock).mockResolvedValue({ baseUrl: 'http://127.0.0.1:1234', captured: async () => capture,
    snapshot: () => capture, close: jest.fn().mockResolvedValue(undefined) });
  (resilientQuery as jest.Mock).mockImplementation(async function* () {
    yield { type: 'assistant', message: { content: [{ type: 'text', text: 'ADP_PROBE_OK' }] } };
    yield { type: 'result', subtype: 'success', num_turns: 1, total_cost_usd: 0.01 };
  });
});

it('claims one exact Claude slot and confirms the real completion without draining the cycle', async () => {
  const api = gateway();
  const result = await runOneProbe(api, model);
  expect(api.claim).toHaveBeenCalledTimes(1);
  expect(api.claim).toHaveBeenCalledWith('scheduled', undefined, undefined, undefined, undefined, model);
  expect(api.start).toHaveBeenCalledTimes(1);
  expect(resilientQuery).toHaveBeenCalledTimes(1);
  expect(resilientQuery).toHaveBeenCalledWith(expect.objectContaining({ maxRetries: 0,
    queryParams: expect.objectContaining({ options: expect.objectContaining({ model, maxTurns: 1, maxBudgetUsd: 0.30 }) }) }));
  expect(result).toEqual(expect.objectContaining({ model_id: model, status: 'completed', outcome: 'proven',
    evidence_recorded: true, request_shape_sha256: digest, provider_request_id: 'provider-1', reserved_budget_usd: '0.30' }));
});

it('refuses an unknown model before claiming and a changed model before starting', async () => {
  const api = gateway();
  await expect(runOneProbe(api, 'sonnet5')).rejects.toThrow('manifest has no entry');
  expect(api.claim).not.toHaveBeenCalled();
  const claim = await api.claim();
  api.claim.mockResolvedValue({ ...claim, model_id: 'global.anthropic.claude-opus-5' });
  await expect(runOneProbe(api, model)).rejects.toThrow('one-model scope');
  expect(api.start).not.toHaveBeenCalled();
  expect(resilientQuery).not.toHaveBeenCalled();
});

it('does not retry an uncertain start or unconfirmed completion', async () => {
  const api = gateway();
  api.start.mockRejectedValue(new Error('receipt lost'));
  await expect(runOneProbe(api, model)).rejects.toThrow('receipt lost');
  expect(api.start).toHaveBeenCalledTimes(1);
  expect(resilientQuery).not.toHaveBeenCalled();
  const other = gateway();
  other.complete.mockResolvedValue({ slot_id: 'slot-1', status: 'completed', evidence_recorded: false });
  await expect(runOneProbe(other, model)).rejects.toThrow('completion was not confirmed');
  expect(other.start).toHaveBeenCalledTimes(1);
  expect(other.complete).toHaveBeenCalledTimes(1);
});

it('keeps mutually exclusive local selectors', () => {
  expect(() => assertProbeSelection({ ADP_CLAUDE_PROBE_MODEL: model })).not.toThrow();
  for (const other of ['ADP_NATIVE_PROBE_PERSONA', 'ADP_TASK_PROBE_PERSONA', 'ADP_NATIVE_PROBE_MODEL']) {
    expect(() => assertProbeSelection({ ADP_CLAUDE_PROBE_MODEL: model, [other]: 'other' })).toThrow();
  }
});
