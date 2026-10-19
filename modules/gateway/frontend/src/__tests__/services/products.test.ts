import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { createProduct, getProduct, listProducts, updateProduct } from '@/services/products';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));

describe('Product API client', () => {
  beforeEach(() => vi.resetAllMocks());

  it('creates a default first scope with a unique idempotency receipt and no unrelated fields', async () => {
    await createProduct('Planner', 'Coordinate releases', ['Maintainers']);
    expect(apiClient.request).toHaveBeenCalledWith('/v1/products', {
      method: 'POST',
      headers: { 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{32}$/) },
      body: { name: 'Planner', purpose: 'Coordinate releases', intended_users: ['Maintainers'], starting_point: 'idea', project: { mode: 'create' } },
    });
  });

  it('sends a revision precondition with each edit', async () => {
    await updateProduct('one', 'two', 7, { name: 'Planner', purpose: 'Updated', intended_users: ['Maintainers'] });
    expect(apiClient.request).toHaveBeenCalledWith('/v1/products/one/projects/two', {
      method: 'PATCH',
      headers: { 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{32}$/), 'If-Profile-Revision': '7' },
      body: { name: 'Planner', purpose: 'Updated', intended_users: ['Maintainers'] },
    });
  });

  it('reads a product independently and paginates only authorized results', async () => {
    await getProduct('product-1', 'project-1');
    await listProducts('cursor+=');
    expect(apiClient.get).toHaveBeenNthCalledWith(1, '/v1/products/product-1/projects/project-1');
    expect(apiClient.get).toHaveBeenNthCalledWith(2, '/v1/products?cursor=cursor%2B%3D');
  });
});
