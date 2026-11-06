import { beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('@/services/api', () => ({
  apiClient: { get: vi.fn(), request: vi.fn() },
}));

import { apiClient } from '@/services/api';
import { getSmartEndpoint, requestToggle } from '@/services/smartEndpoint';

beforeEach(() => vi.clearAllMocks());

describe('Smart Endpoint service', () => {
  it('gets the current state from the admin API', async () => {
    const state = { desired: 'disabled', observed: 'disabled', active_operation_id: null, events: [] };
    vi.mocked(apiClient.get).mockResolvedValue(state);

    await expect(getSmartEndpoint()).resolves.toEqual(state);
    expect(apiClient.get).toHaveBeenCalledWith('/admin/smart-endpoint');
  });

  it('posts enable and disable operations with a new idempotency key for each request', async () => {
    vi.mocked(apiClient.request).mockResolvedValue({ id: 'operation-1' });

    await requestToggle('enable');
    await requestToggle('disable');

    expect(apiClient.request).toHaveBeenCalledTimes(2);
    const calls = vi.mocked(apiClient.request).mock.calls;
    expect(calls[0][0]).toBe('/admin/smart-endpoint/operations');
    expect(calls[0][1]).toMatchObject({ method: 'POST', body: { action: 'enable' } });
    expect(calls[1][1]).toMatchObject({ method: 'POST', body: { action: 'disable' } });
    const firstKey = calls[0][1]?.headers?.['Idempotency-Key'];
    const secondKey = calls[1][1]?.headers?.['Idempotency-Key'];
    expect(firstKey).toMatch(/^[\da-f]{8}-[\da-f]{4}-4[\da-f]{3}-[89ab][\da-f]{3}-[\da-f]{12}$/i);
    expect(secondKey).not.toBe(firstKey);
  });
});
