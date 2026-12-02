import { describe, expect, it, vi } from 'vitest';
import { getProductContextConfiguration, setProductContextConfiguration, type ProductContextConfiguration } from '@/services/knowledge';
import { apiClient } from '@/services/api';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), put: vi.fn() } }));

const product = 'bbbbbbbb-bbbb-bbbb-bbbb-bbbbbbbbbbbb';
const requested: ProductContextConfiguration = {
  schema_version: 1,
  sources: [{ kind: 'asset', id: '22222222-2222-2222-2222-222222222222' }],
  capabilities: { search: true, structure: false, documentation: true, impact: true },
  engines: { search: 'search-v1', structure: 'scip-v1', documentation: 'markdown-v1' },
  refresh: { enabled: false, interval_minutes: 1440 },
  limits: { compute_seconds: 300, model_tokens: 8192, concurrency: 1 },
};

describe('Product Context configuration service', () => {
  it('uses the shared route, expected revision and abort signal', async () => {
    const view = { product_id: product, revision: 1, requested, effective: requested, availability: {}, reasons: {},
      source_availability: [{ kind: 'asset', id: requested.sources[0].id, state: 'available' }], coverage: 'complete', can_configure: true };
    vi.mocked(apiClient.get).mockResolvedValue(view);
    vi.mocked(apiClient.put).mockResolvedValue(view);
    const signal = new AbortController().signal;
    expect(await getProductContextConfiguration(product, signal)).toEqual(view);
    expect(apiClient.get).toHaveBeenCalledWith(`/agent-context/products/${product}/configuration`, signal);
    expect(await setProductContextConfiguration(product, 0, requested, signal)).toEqual(view);
    expect(apiClient.put).toHaveBeenCalledWith(`/agent-context/products/${product}/configuration`,
      { ...requested, expected_revision: 0 }, signal);
  });

  it('rejects a response for another Product without adopting its configuration', async () => {
    vi.mocked(apiClient.get).mockResolvedValue({ product_id: 'foreign', revision: 1, requested, effective: requested });
    await expect(getProductContextConfiguration(product)).rejects.toThrow('Could not confirm Product Context');
  });
});
