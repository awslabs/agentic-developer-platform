import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { getInsightEvents } from '@/services/insightsEvents';

vi.mock('@/services/api', async original => ({ ...await original<typeof import('@/services/api')>(), apiClient: { get: vi.fn() } }));
const observation = { id: 'status', status: 'succeeded', event_time: null, observed_at: '2026-11-23T12:00:00Z',
  received_at: '2026-11-24T12:00:00Z', record_id: 'record', record_revision: 'revision', receipt_id: 'receipt', stage: 'admitted' };
const row = { ...observation, tenant_id: 'tenant', product_id: 'p', project_id: 'j', source_connection_id: 'source',
  source_system: 'deployment', source_scope: '8', event_type: 'deployment_attempt', title: 'Deployment', dependencies: ['source'],
  history_count: 1, history: [observation] };
const response = { schema_version: 'insights-events/1.0', product_id: 'p', project_id: 'j', snapshot_id: 'snapshot', generated_at: 'now',
  window: { start: 'start', end: 'end' }, items: [row], sources: ['source'], event_types: ['deployment_attempt'], next_cursor: null };
beforeEach(() => vi.resetAllMocks());

describe('Deployment history transport', () => {
  it('accepts bounded history with evidence references', async () => {
    vi.mocked(apiClient.get).mockResolvedValue(response);
    expect((await getInsightEvents('p', 'j', 'start', 'end')).items[0].history?.[0].receipt_id).toBe('receipt');
  });
  it.each([
    { history_count: 2 }, { history: [null] }, { history: [{ ...observation, receipt_id: null }] },
    { history_count: 101, history: Array(101).fill(observation) }, { project_id: 'other' },
    { event_type: 'pipeline_run' },
  ])('rejects malformed, unbounded or mismatched history %j', async change => {
    vi.mocked(apiClient.get).mockResolvedValue({ ...response, items: [{ ...row, ...change }] });
    await expect(getInsightEvents('p', 'j', 'start', 'end')).rejects.toThrow('Events do not match');
  });
});
