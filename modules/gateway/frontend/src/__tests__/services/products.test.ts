import { beforeEach, describe, expect, it, vi } from 'vitest';
import { apiClient } from '@/services/api';
import { createProduct, createScope, getOnboarding, getProduct, linkScope, listProducts, listProductScopes, listProjectBindings, listProjects, startOnboarding, unlinkScope, updateProduct, updateProject } from '@/services/products';

vi.mock('@/services/api', () => ({ apiClient: { get: vi.fn(), request: vi.fn() } }));

describe('Product API client', () => {
  beforeEach(() => vi.resetAllMocks());

  it('starts and reads the same scoped onboarding session through the gateway API', async () => {
    const session = { id: 'saved-session', revision: 1, progress: { completed: 2, applicable: 2, percentage: 100, maturity: 'saved' } };
    vi.mocked(apiClient.request).mockResolvedValueOnce(session);
    vi.mocked(apiClient.get).mockResolvedValueOnce(session);
    const started = await startOnboarding('product-1', 'project-1', 1, 'browser_receipt_12345');
    const read = await getOnboarding('product-1', 'project-1', started.id);
    expect(read).toEqual(started);
    expect(apiClient.request).toHaveBeenCalledWith('/v1/products/product-1/projects/project-1/onboarding-sessions', {
      method: 'POST', headers: { 'Idempotency-Key': 'browser_receipt_12345', 'If-Profile-Revision': '1' }, body: {},
    });
    expect(apiClient.get).toHaveBeenCalledWith('/v1/products/product-1/projects/project-1/onboarding-sessions/saved-session');
  });

  it('uses canonical Project binding paths, revisions and receipts for management', async () => {
    await createScope('one', 3, 'Beta', 'create_new_project_01');
    await linkScope('one', 4, 'other', 'link_old_project_01');
    await unlinkScope('one', 5, 'other', 'unlink_old_project_01');
    await listProjects('next+=');
    await listProjectBindings('one', 'other');
    expect(apiClient.request).toHaveBeenNthCalledWith(1, '/v1/products/one/projects', {
      method: 'POST', headers: { 'Idempotency-Key': 'create_new_project_01', 'If-Profile-Revision': '3' }, body: { mode: 'create', name: 'Beta' },
    });
    expect(apiClient.request).toHaveBeenNthCalledWith(2, '/v1/products/one/projects', {
      method: 'POST', headers: { 'Idempotency-Key': 'link_old_project_01', 'If-Profile-Revision': '4' }, body: { mode: 'select', project_id: 'other' },
    });
    expect(apiClient.request).toHaveBeenNthCalledWith(3, '/v1/products/one/projects/other', {
      method: 'DELETE', headers: { 'Idempotency-Key': 'unlink_old_project_01', 'If-Profile-Revision': '5' },
    });
    expect(apiClient.get).toHaveBeenCalledWith('/v1/projects?cursor=next%2B%3D');
    expect(apiClient.get).toHaveBeenCalledWith('/v1/products/one/projects/other/project-bindings');
  });

  it('creates a default first scope with a unique idempotency receipt and no unrelated fields', async () => {
    await createProduct('Planner', 'Coordinate releases', ['Maintainers']);
    expect(apiClient.request).toHaveBeenCalledWith('/v1/products', {
      method: 'POST',
      headers: { 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{32}$/) },
      body: { name: 'Planner', purpose: 'Coordinate releases', intended_users: ['Maintainers'], starting_point: 'idea', project: { mode: 'create' } },
    });
  });

  it('updates only the selected Project name with a revision and receipt', async () => {
    await updateProject('one', 'two', 8, 'Scoped name');
    expect(apiClient.request).toHaveBeenCalledWith('/v1/products/one/projects/two/configuration', {
      method: 'PATCH',
      headers: { 'Idempotency-Key': expect.stringMatching(/^[a-f0-9]{32}$/), 'If-Profile-Revision': '8' },
      body: { name: 'Scoped name' },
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

  it('loads the authorized scope IDs from the Product page containing the selected Product', async () => {
    vi.mocked(apiClient.get).mockResolvedValueOnce({ items: [], next_cursor: 'next' })
      .mockResolvedValueOnce({ items: [{ id: 'target', project_ids: ['first', 'second'] }], next_cursor: null });
    expect(await listProductScopes('target')).toEqual(['first', 'second']);
    expect(apiClient.get).toHaveBeenNthCalledWith(2, '/v1/products?cursor=next');
  });

  it('reads a product independently and paginates only authorized results', async () => {
    await getProduct('product-1', 'project-1');
    await listProducts('cursor+=');
    expect(apiClient.get).toHaveBeenNthCalledWith(1, '/v1/products/product-1/projects/project-1');
    expect(apiClient.get).toHaveBeenNthCalledWith(2, '/v1/products?cursor=cursor%2B%3D');
  });
});
