import { beforeEach, describe, expect, it, vi } from 'vitest';
import { render, screen, waitFor } from '@testing-library/react';
import userEvent from '@testing-library/user-event';
import { QueryClient, QueryClientProvider } from '@tanstack/react-query';
import { MemoryRouter } from 'react-router-dom';
import ProductDeliveries from '@/pages/products/ProductDeliveries';
import { getInsightEvents, refreshInsightDataset } from '@/services/insightsEvents';
import { getStoryTrace } from '@/services/engineeringInsights';
import { getProduct, listSourceBindings, verifySourceBinding } from '@/services/products';

vi.mock('@/hooks/useAuth', () => ({ useAuth: () => ({ user: { id: 'owner', orgId: 'tenant' } }) }));
vi.mock('@/services/insightsEvents', () => ({ getInsightEvents: vi.fn(), refreshInsightDataset: vi.fn() }));
vi.mock('@/services/engineeringInsights', () => ({ getStoryTrace: vi.fn(), getStoryEvidence: vi.fn() }));
vi.mock('@/services/products', () => ({ getProduct: vi.fn(), listSourceBindings: vi.fn(), verifySourceBinding: vi.fn(), productPath: (product: string, project: string) => `/products/${product}/projects/${project}` }));
const source = { source_connection_id: 'connection', source_system: 'github', source_scope: '42', native_number: '7' } as const;
function mount() {
  return render(<QueryClientProvider client={new QueryClient()}><MemoryRouter><ProductDeliveries productId="product" projectId="project" /></MemoryRouter></QueryClientProvider>);
}
beforeEach(() => {
  vi.resetAllMocks();
  vi.mocked(refreshInsightDataset).mockResolvedValue({ product_id: 'product', project_id: 'project', state: 'current', dataset_version: 'a'.repeat(64), generation: 4 });
  vi.mocked(getInsightEvents).mockResolvedValue({ items: [{ id: 'issue', title: 'A readable issue title', status: 'closed', source_system: 'github', story_ref: source }], next_cursor: null } as never);
  vi.mocked(listSourceBindings).mockResolvedValue({ items: [{ id: 'binding', status: 'healthy', selection: { kind: 'repository', provider: 'github', native_id: '42', namespace: 'example', connection_ref: { id: 'connection' } } }] } as never);
  vi.mocked(getProduct).mockResolvedValue({ revision: 7 } as never);
  vi.mocked(verifySourceBinding).mockResolvedValue({ operation_id: 'verify', status: 'succeeded', coverage: 'complete' });
  vi.mocked(getStoryTrace).mockResolvedValue({ nodes: [], edges: [], gaps: [], freshness: {}, accounting_by_currency_and_basis: {}, next_cursor: null } as never);
});

describe('Project deliveries', () => {
  it('refreshes collected history before loading issues and keeps history readable when refresh is denied', async () => {
    vi.mocked(refreshInsightDataset).mockRejectedValue({ status: 403 });
    mount();
    expect(await screen.findByText(/History could not be updated/)).toBeVisible();
    expect(await screen.findByRole('button', { name: /A readable issue title/ })).toBeVisible();
    expect(refreshInsightDataset).toHaveBeenCalledWith('product', 'project');
    await userEvent.click(screen.getByRole('button', { name: 'Refresh deliveries' }));
    await waitFor(() => expect(refreshInsightDataset).toHaveBeenCalledTimes(2));
  });
  it('opens a recent issue in one click after verifying its exact repository', async () => {
    mount();
    await userEvent.click(await screen.findByRole('button', { name: /A readable issue title/ }));
    await waitFor(() => expect(getStoryTrace).toHaveBeenCalledOnce());
    expect(verifySourceBinding).toHaveBeenCalledWith('product', 'project', 'binding', 7);
    expect(vi.mocked(getStoryTrace).mock.calls[0].slice(0, 3)).toEqual(['product', 'project', source]);
    expect(await screen.findByRole('region', { name: 'Delivery timeline' })).toBeVisible();
  });
  it('does not fetch evidence when source verification fails', async () => {
    vi.mocked(verifySourceBinding).mockRejectedValue({ status: 403 });
    mount();
    await userEvent.click(await screen.findByRole('button', { name: /A readable issue title/ }));
    expect(await screen.findByRole('alert')).toHaveTextContent('Could not verify repository access');
    expect(getStoryTrace).not.toHaveBeenCalled();
  });
  it('keeps identical issue numbers from different repositories separate', async () => {
    vi.mocked(getInsightEvents).mockResolvedValue({ items: [
      { id: 'a', title: 'First repo', story_ref: source },
      { id: 'b', title: 'Second repo', story_ref: { ...source, source_scope: '43' } },
    ], next_cursor: null } as never);
    mount();
    expect(await screen.findByRole('button', { name: /First repo/ })).toBeVisible();
    expect(screen.getByRole('button', { name: /Second repo/ })).toBeVisible();
  });
});
